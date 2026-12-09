"""Evaluation experiments: configuration, executors and the runner (M7, EV-1, EV-2, EV-4).

An experiment runs a set of *arms* over one versioned dataset and scores every response with one
deterministic evaluator. Arms are:

* ``model``: always the named model;
* ``route``: a route policy, decided per item by the production :func:`decide_route` over the
  same candidate set the gateway would see, so offline policy comparisons run gateway code.

Executors produce one :class:`Outcome` per (arm, item):

* :class:`PrecomputedExecutor` reads recorded scores, costs and tokens. It makes no calls.
* :class:`EndpointExecutor` calls an OpenAI-compatible endpoint (normally the NEXUS gateway in
  front of the mock provider). It refuses non-loopback URLs and needs a request budget, so an
  experiment cannot become an unplanned egress path or spend (ADR-013; no paid calls).

Learned strategies are not representable (``decide_route`` has none): G1 failed. Results are
offline measurements of the given data, never production routing improvements.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
import numpy as np

from nexus.evaluation import evaluators
from nexus.evaluation.suite import DatasetError, DatasetItem, EvalDataset
from nexus.routing.routes import PolicyError, RouteFeatures, RoutePolicy, decide_route, parse_policy
from nexus.routing.strategy import Candidate
from nexus.tiers import PrivacyTier

MAX_ARMS = 16
MAX_RESAMPLES = 20_000


class ExperimentError(ValueError):
    """The configuration is invalid or the run cannot be performed safely."""


@dataclass(frozen=True)
class Price:
    input_per_mtok: float
    output_per_mtok: float


@dataclass(frozen=True)
class Arm:
    name: str
    model: str | None = None  # a model arm
    policy: RoutePolicy | None = None  # a route arm

    @property
    def kind(self) -> str:
        return "model" if self.model is not None else "route"


@dataclass(frozen=True)
class Thresholds:
    """Regression gates for a candidate arm against the baseline arm.

    ``max_quality_drop`` is absolute on the [0, 1] score scale; ``max_cost_increase`` is a
    ratio (0.1 = +10 %); ``max_error_rate`` is absolute; ``max_p95_latency_ms`` is absolute.
    ``None`` disables a gate.
    """

    max_quality_drop: float | None = 0.02
    max_cost_increase: float | None = None
    max_error_rate: float | None = None
    max_p95_latency_ms: float | None = None


@dataclass(frozen=True)
class Budget:
    max_requests: int
    max_cost_usd: float
    concurrency: int = 4
    timeout_seconds: float = 30.0
    max_output_tokens: int = 256  # sent as max_tokens; part of every request's reservation


@dataclass(frozen=True)
class ExperimentConfig:
    name: str
    dataset: str  # name@version, informational; the runner checks it against the dataset
    dataset_fingerprint: str | None
    evaluator: str
    evaluator_params: Mapping[str, Any]
    arms: tuple[Arm, ...]
    baseline: str
    executor: str  # precomputed | endpoint
    seed: int = 0
    resamples: int = 2000
    level: float = 0.95
    thresholds: Thresholds = field(default_factory=Thresholds)
    prices: Mapping[str, Price] = field(default_factory=dict)
    endpoint: str | None = None
    budget: Budget | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)  # the source document, for artefacts


@dataclass(frozen=True)
class Outcome:
    arm: str
    item: str
    family: str
    model: str | None  # what the arm chose; None when nothing was eligible
    score: float | None  # None when the attempt failed
    passed: bool
    cost_usd: float
    latency_ms: float | None
    error: str | None  # a coarse code, never content
    reason: str = ""


def _number(value: object, what: str, *, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        msg = f"{what} must be a finite number"
        raise ExperimentError(msg)
    if value < minimum:
        msg = f"{what} must be >= {minimum}"
        raise ExperimentError(msg)
    return float(value)


def _optional(value: object, what: str) -> float | None:
    return None if value is None else _number(value, what)


def parse_config(document: Mapping[str, Any]) -> ExperimentConfig:  # noqa: PLR0912, PLR0915
    """Validate an experiment document (JSON) completely before anything runs."""
    known = {
        "name",
        "dataset",
        "dataset_fingerprint",
        "evaluator",
        "arms",
        "baseline",
        "executor",
        "seed",
        "resamples",
        "level",
        "thresholds",
        "prices",
        "endpoint",
        "budget",
    }
    unknown = set(document) - known
    if unknown:
        msg = f"unknown experiment fields: {sorted(unknown)}"
        raise ExperimentError(msg)
    name = document.get("name")
    if not isinstance(name, str) or not name or len(name) > 128:
        raise ExperimentError("name must be a non-empty string of <= 128 characters")
    dataset = document.get("dataset")
    if not isinstance(dataset, str) or "@" not in dataset:
        raise ExperimentError("dataset must be 'name@version'")
    fingerprint = document.get("dataset_fingerprint")
    if fingerprint is not None and (not isinstance(fingerprint, str) or len(fingerprint) != 64):
        raise ExperimentError("dataset_fingerprint must be a sha256 hex digest")

    spec = document.get("evaluator")
    if not isinstance(spec, Mapping) or not isinstance(spec.get("name"), str):
        raise ExperimentError("evaluator must be {name, params}")
    params = spec.get("params") or {}
    if not isinstance(params, Mapping):
        raise ExperimentError("evaluator params must be an object")
    try:
        evaluators.get(spec["name"]).check(params)
    except (KeyError, ValueError) as error:
        raise ExperimentError(str(error)) from error

    raw_arms = document.get("arms")
    if not isinstance(raw_arms, list) or not 1 <= len(raw_arms) <= MAX_ARMS:
        msg = f"arms must be a list of 1..{MAX_ARMS}"
        raise ExperimentError(msg)
    arms: list[Arm] = []
    for raw in raw_arms:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("name"), str):
            raise ExperimentError("every arm needs a name")
        if set(raw) - {"name", "model", "route"}:
            extra = sorted(set(raw) - {"name", "model", "route"})
            msg = f"arm {raw['name']!r}: unknown fields {extra}"
            raise ExperimentError(msg)
        if ("model" in raw) == ("route" in raw):
            msg = f"arm {raw['name']!r}: give exactly one of model or route"
            raise ExperimentError(msg)
        if "model" in raw:
            if not isinstance(raw["model"], str) or not raw["model"]:
                msg = f"arm {raw['name']!r}: model must be a string"
                raise ExperimentError(msg)
            arms.append(Arm(raw["name"], model=raw["model"]))
            continue
        route = raw["route"]
        if not isinstance(route, Mapping):
            msg = f"arm {raw['name']!r}: route must be a route definition"
            raise ExperimentError(msg)
        try:
            policy = parse_policy(f"eval/{raw['name']}", 1, route)
        except PolicyError as error:
            msg = f"arm {raw['name']!r}: {error}"
            raise ExperimentError(msg) from error
        arms.append(Arm(raw["name"], policy=policy))
    if len({a.name for a in arms}) != len(arms):
        raise ExperimentError("arm names must be unique")
    baseline = document.get("baseline", arms[0].name)
    if baseline not in {a.name for a in arms}:
        raise ExperimentError("baseline must name an arm")

    executor = document.get("executor", "precomputed")
    if executor not in {"precomputed", "endpoint"}:
        raise ExperimentError("executor must be 'precomputed' or 'endpoint'")
    seed = document.get("seed", 0)
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ExperimentError("seed must be a non-negative integer")
    resamples = document.get("resamples", 2000)
    if not isinstance(resamples, int) or not 100 <= resamples <= MAX_RESAMPLES:
        msg = f"resamples must be an integer in 100..{MAX_RESAMPLES}"
        raise ExperimentError(msg)
    level = _number(document.get("level", 0.95), "level")
    if not 0.5 <= level < 1.0:
        raise ExperimentError("level must be in [0.5, 1)")

    gates = document.get("thresholds") or {}
    if not isinstance(gates, Mapping) or set(gates) - set(Thresholds.__dataclass_fields__):
        raise ExperimentError(f"thresholds accepts {sorted(Thresholds.__dataclass_fields__)}")
    thresholds = Thresholds(**{k: _optional(v, f"thresholds.{k}") for k, v in gates.items()})

    prices: dict[str, Price] = {}
    raw_prices = document.get("prices") or {}
    if not isinstance(raw_prices, Mapping):
        raise ExperimentError("prices must map model -> {input_per_mtok, output_per_mtok}")
    for model, price in raw_prices.items():
        if not isinstance(price, Mapping):
            msg = f"prices.{model} must be an object"
            raise ExperimentError(msg)
        prices[str(model)] = Price(
            _number(price.get("input_per_mtok"), f"prices.{model}.input_per_mtok"),
            _number(price.get("output_per_mtok"), f"prices.{model}.output_per_mtok"),
        )

    endpoint = document.get("endpoint")
    budget = None
    if executor == "endpoint":
        if not isinstance(endpoint, str):
            raise ExperimentError("the endpoint executor needs an endpoint URL")
        require_loopback(endpoint)
        raw_budget = document.get("budget")
        if not isinstance(raw_budget, Mapping) or "max_requests" not in raw_budget:
            raise ExperimentError("the endpoint executor needs budget.max_requests")
        max_requests = raw_budget["max_requests"]
        if not isinstance(max_requests, int) or not 1 <= max_requests <= 100_000:
            raise ExperimentError("budget.max_requests must be an integer in 1..100000")
        concurrency = raw_budget.get("concurrency", 4)
        if not isinstance(concurrency, int) or not 1 <= concurrency <= 32:
            raise ExperimentError("budget.concurrency must be an integer in 1..32")
        budget = Budget(
            max_requests=max_requests,
            max_cost_usd=_number(raw_budget.get("max_cost_usd"), "budget.max_cost_usd"),
            concurrency=concurrency,
            timeout_seconds=_number(raw_budget.get("timeout_seconds", 30.0), "budget.timeout"),
            max_output_tokens=_bounded_int(
                raw_budget.get("max_output_tokens", 256), "budget.max_output_tokens", 1, 32_768
            ),
        )
        # A loopback endpoint may still be a gateway in front of paid providers: every arm must
        # be priced so the mandatory cost budget is meaningful (an unpriced reply stops the run).
        # A route arm is decided per item, as the gateway would, so every candidate it may pick
        # must be priced too.
        unpriced = [
            a.name
            for a in arms
            if any(m not in prices for m in ([a.model] if a.model else a.policy.candidates))  # type: ignore[union-attr]
        ]
        if unpriced:
            msg = (
                f"the endpoint executor needs prices for every arm's models; missing for {unpriced}"
            )
            raise ExperimentError(msg)
    elif endpoint is not None or document.get("budget") is not None:
        raise ExperimentError("endpoint and budget apply only to the endpoint executor")

    return ExperimentConfig(
        name=name,
        dataset=dataset,
        dataset_fingerprint=fingerprint,
        evaluator=spec["name"],
        evaluator_params=dict(params),
        arms=tuple(arms),
        baseline=baseline,
        executor=executor,
        seed=seed,
        resamples=resamples,
        level=level,
        thresholds=thresholds,
        prices=prices,
        endpoint=endpoint,
        budget=budget,
        raw=dict(document),
    )


def _bounded_int(value: object, what: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        msg = f"{what} must be an integer in {low}..{high}"
        raise ExperimentError(msg)
    return value


PER_MESSAGE_OVERHEAD_TOKENS = 16  # chat-template tokens around each message


def reservation_usd(
    messages: Sequence[Mapping[str, Any]], max_output_tokens: int, prices: Mapping[str, Price]
) -> float:
    """The most one request can cost: every UTF-8 byte of the messages counted as a token (a
    byte-level tokenizer never emits more tokens than bytes), template overhead per message,
    the full ``max_tokens``, all at the dearest configured price (the endpoint may serve any
    priced model)."""
    prompt_bound = len(json.dumps(list(messages), ensure_ascii=False).encode()) + (
        PER_MESSAGE_OVERHEAD_TOKENS * len(messages)
    )
    top_in = max(p.input_per_mtok for p in prices.values())
    top_out = max(p.output_per_mtok for p in prices.values())
    return (prompt_bound * top_in + max_output_tokens * top_out) / 1e6


def require_loopback(url: str) -> None:
    """Refuse any endpoint that is not on this host: experiments never reach providers."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ExperimentError("endpoint must be an http(s) URL")
    host = parts.hostname
    if host == "localhost":
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    msg = "endpoint must be a loopback address (experiments never call remote providers)"
    raise ExperimentError(msg)


def check_dataset(config: ExperimentConfig, dataset: EvalDataset) -> str:
    """The dataset must be the one the configuration names; returns its fingerprint."""
    if dataset.ref != config.dataset:
        msg = f"configuration names {config.dataset}, dataset is {dataset.ref}"
        raise ExperimentError(msg)
    fingerprint = dataset.fingerprint()
    if config.dataset_fingerprint is not None and fingerprint != config.dataset_fingerprint:
        msg = f"{dataset.ref} fingerprint {fingerprint[:12]} does not match the pinned one"
        raise ExperimentError(msg)
    return fingerprint


# --------------------------------------------------------------------------- route decisions


def candidates_for(policy: RoutePolicy, prices: Mapping[str, Price]) -> list[Candidate]:
    """The route's candidates as the gateway's constraint filter would pass them on."""
    out = []
    for name in policy.candidates:
        price = prices.get(name)
        if price is None:
            msg = f"route {policy.name}: no price for candidate {name!r}"
            raise ExperimentError(msg)
        out.append(Candidate(name, price.input_per_mtok, price.output_per_mtok))
    return out


def route_choice(
    policy: RoutePolicy,
    prices: Mapping[str, Price],
    input_tokens: int,
    output_tokens: int = 0,
    classification: PrivacyTier = PrivacyTier.PUBLIC,
) -> tuple[str | None, str]:
    features = RouteFeatures(input_tokens, output_tokens, frozenset(), classification)
    decision = decide_route(policy, features, candidates_for(policy, prices))
    return decision.chosen, decision.reason_code


def implied_prices(dataset: EvalDataset) -> dict[str, Price]:
    """Per-model blended USD/Mtok implied by the recorded costs and tokens (labelled as such).

    Used only when a configuration gives no prices: a route's cost ordering then follows what
    the models actually cost on this dataset.
    """
    p = dataset.precomputed
    if p is None:
        return {}
    out = {}
    for j, model in enumerate(p.models):
        tokens = float(np.sum(p.prompt_tokens[:, j]) + np.sum(p.completion_tokens[:, j]))
        rate = float(np.sum(p.costs[:, j])) / tokens * 1e6 if tokens > 0 else 0.0
        out[model] = Price(rate, rate)
    return out


# --------------------------------------------------------------------------- executors


class Executor(Protocol):
    async def run(self, config: ExperimentConfig, dataset: EvalDataset) -> list[Outcome]: ...


class PrecomputedExecutor:
    """Reads recorded outcomes. Latency is not recorded in these datasets (``None``)."""

    async def run(self, config: ExperimentConfig, dataset: EvalDataset) -> list[Outcome]:
        p = dataset.precomputed
        if p is None:
            raise ExperimentError(f"{dataset.ref} has no precomputed outcomes")
        prices = dict(config.prices) or implied_prices(dataset)
        outcomes: list[Outcome] = []
        for arm in config.arms:
            for row, item in enumerate(dataset.items):
                chosen: str | None
                if arm.model is not None:
                    chosen, reason = arm.model, "model"
                else:
                    assert arm.policy is not None  # noqa: S101 (parse_config guarantees one)
                    tokens = int(np.median(p.prompt_tokens[row]))
                    chosen, reason = route_choice(arm.policy, prices, tokens)
                if chosen is None:
                    outcomes.append(
                        Outcome(
                            arm.name,
                            item.id,
                            item.family,
                            None,
                            None,
                            False,
                            0.0,
                            None,
                            "no_eligible_model",
                            reason,
                        )
                    )
                    continue
                try:
                    col = p.column(chosen)
                except DatasetError as error:
                    raise ExperimentError(f"arm {arm.name!r}: {error}") from error
                score = evaluators.evaluate(
                    config.evaluator,
                    config.evaluator_params,
                    evaluators.EvalItem(
                        item.id, item.family, item.reference, {"score": float(p.scores[row, col])}
                    ),
                    "",
                )
                outcomes.append(
                    Outcome(
                        arm.name,
                        item.id,
                        item.family,
                        chosen,
                        score.value,
                        score.passed,
                        float(p.costs[row, col]),
                        None,
                        None,
                        reason,
                    )
                )
        return outcomes


class EndpointExecutor:
    """Calls a loopback OpenAI-compatible endpoint (non-streaming), within a request budget.

    Responses are scored in memory and discarded; only scores, cost, latency and a coarse
    error code are kept. Cost uses the configured prices and the returned usage.
    """

    def __init__(self, api_key: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not api_key:
            raise ExperimentError("the endpoint executor needs an API key (NEXUS_EVAL_API_KEY)")
        self._api_key = api_key
        self._transport = transport

    async def run(self, config: ExperimentConfig, dataset: EvalDataset) -> list[Outcome]:
        if config.endpoint is None or config.budget is None:
            raise ExperimentError("the endpoint executor needs an endpoint and a budget")
        require_loopback(config.endpoint)
        budget = config.budget
        planned = len(config.arms) * len(dataset.items)
        if planned > budget.max_requests:
            msg = f"the run needs {planned} requests; budget.max_requests is {budget.max_requests}"
            raise ExperimentError(msg)
        if any(not item.messages for item in dataset.items):
            raise ExperimentError(f"{dataset.ref} has items without messages")
        spend = _Spend(budget.max_cost_usd)
        gate = asyncio.Semaphore(budget.concurrency)
        async with httpx.AsyncClient(
            base_url=config.endpoint.rstrip("/"),
            timeout=budget.timeout_seconds,
            headers={"Authorization": f"Bearer {self._api_key}"},
            transport=self._transport,
            follow_redirects=False,  # a redirect could leave loopback
            trust_env=False,  # never through a proxy
        ) as client:

            async def one(arm: Arm, index: int) -> Outcome:
                item = dataset.items[index]
                target, reason = _endpoint_target(arm, item, config.prices)
                if target is None:
                    return _failed(arm, item, None, "no_eligible_model")
                hold = reservation_usd(item.messages, budget.max_output_tokens, config.prices)
                async with gate:
                    if not await spend.reserve(hold):
                        return _failed(arm, item, None, "budget_exhausted")
                    started = time.perf_counter()
                    try:
                        response = await client.post(
                            "/v1/chat/completions",
                            json={
                                "model": target,
                                "messages": list(item.messages),
                                "max_tokens": budget.max_output_tokens,
                            },
                        )
                    except httpx.HTTPError as error:
                        await spend.settle(hold, hold)  # it may have been served: keep it spent
                        return _failed(arm, item, None, f"transport:{type(error).__name__}")
                    latency = (time.perf_counter() - started) * 1000.0
                return await self._score(config, arm, item, response, latency, hold, spend, reason)

            tasks = [one(arm, i) for arm in config.arms for i in range(len(dataset.items))]
            return list(await asyncio.gather(*tasks))

    @staticmethod
    async def _score(  # noqa: PLR0917 (one request's settlement)
        config: ExperimentConfig,
        arm: Arm,
        item: DatasetItem,
        response: httpx.Response,
        latency: float,
        hold: float,
        spend: _Spend,
        reason: str = "served",
    ) -> Outcome:
        if response.status_code != httpx.codes.OK:
            await spend.settle(hold, 0.0)  # an error reply is not billed by the gateway
            return _failed(arm, item, latency, f"http_{response.status_code}")
        try:
            body = response.json()
            text = str(body["choices"][0]["message"]["content"] or "")
            # Through a NEXUS gateway the served alias is in x-nexus-model; the body carries
            # the upstream's own model name, which is not what the prices are keyed by.
            chosen = str(response.headers.get("x-nexus-model") or body.get("model") or arm.model)
            usage = body.get("usage") or {}
            prompt = usage.get("prompt_tokens", 0)
            completion = usage.get("completion_tokens", 0)
            # Negative or non-integer counts would lower the recorded spend and lift the cap.
            if not all(type(n) is int and n >= 0 for n in (prompt, completion)):
                raise ValueError("usage counts must be non-negative integers")
        except (ValueError, KeyError, IndexError, TypeError):
            await spend.settle(hold, hold)  # unknown usage: keep the worst case as spent
            return _failed(arm, item, latency, "malformed_response")
        # The reply must come from a model this arm may use; otherwise it would be credited to
        # the wrong model (and priced at its rate). Keep the worst case as spent and stop.
        allowed = {arm.model} if arm.model is not None else set(arm.policy.candidates)  # type: ignore[union-attr]
        if chosen not in allowed:
            await spend.settle(hold, hold, stop=True)
            return _failed(arm, item, latency, "served_model_mismatch", chosen)
        price = config.prices.get(chosen)
        if price is None:  # served by something unpriced: stop spending
            await spend.settle(hold, hold, stop=True)
            return _failed(arm, item, latency, "unpriced_model", chosen)
        cost = (prompt * price.input_per_mtok + completion * price.output_per_mtok) / 1e6
        if cost > hold:  # the endpoint broke the bound: spend is no longer provably capped
            await spend.settle(hold, cost, stop=True)
            return _failed(arm, item, latency, "usage_exceeded_reservation", chosen, cost)
        await spend.settle(hold, cost)
        score = evaluators.evaluate(
            config.evaluator,
            config.evaluator_params,
            evaluators.EvalItem(item.id, item.family, item.reference, item.metadata),
            text,
        )
        return Outcome(
            arm.name, item.id, item.family, chosen, score.value, score.passed, cost, latency,
            None, reason,
        )  # fmt: skip


def _endpoint_target(
    arm: Arm, item: DatasetItem, prices: Mapping[str, Price]
) -> tuple[str | None, str]:
    """The model a request is sent to: the arm's model, or the route's decision for this item
    (production ``decide_route``; input tokens estimated as UTF-8 bytes / 4)."""
    if arm.model is not None:
        return arm.model, "served"
    assert arm.policy is not None  # noqa: S101 (parse_config guarantees one)
    text = json.dumps(list(item.messages), ensure_ascii=False).encode()
    return route_choice(arm.policy, prices, len(text) // 4)


class _Spend:
    """Reserve-then-settle (as the gateway's budgets do): a request is sent only when its
    worst-case cost fits beside everything spent and everything in flight, so concurrency
    cannot overshoot the cap. The first refusal stops the run."""

    def __init__(self, cap: float) -> None:
        self._cap = cap
        self.spent = 0.0
        self._reserved = 0.0
        self._stopped = False
        self._lock = asyncio.Lock()

    async def reserve(self, hold: float) -> bool:
        async with self._lock:
            if not self._stopped and self.spent + self._reserved + hold > self._cap:
                self._stopped = True
            if self._stopped:
                return False
            self._reserved += hold
            return True

    async def settle(self, hold: float, actual: float, *, stop: bool = False) -> None:
        async with self._lock:
            self._reserved -= hold
            self.spent += actual
            self._stopped = self._stopped or stop


def _failed(  # noqa: PLR0917
    arm: Arm,
    item: DatasetItem,
    latency: float | None,
    error: str,
    chosen: str | None = None,
    cost: float = 0.0,
) -> Outcome:
    return Outcome(arm.name, item.id, item.family, chosen, None, False, cost, latency, error)


async def run_experiment(
    config: ExperimentConfig, dataset: EvalDataset, executor: Executor
) -> tuple[str, list[Outcome]]:
    fingerprint = check_dataset(config, dataset)
    outcomes = await executor.run(config, dataset)
    expected = len(config.arms) * len(dataset.items)
    if len(outcomes) != expected:  # an executor bug, never a partial report
        msg = f"executor returned {len(outcomes)} outcomes, expected {expected}"
        raise ExperimentError(msg)
    stopped = {o.error or "" for o in outcomes} & {
        "budget_exhausted",
        "unpriced_model",
        "usage_exceeded_reservation",
        "served_model_mismatch",
    }
    if stopped:  # later arms would look worse only because the run stopped: no verdicts
        msg = f"the run stopped early ({', '.join(sorted(stopped))}); no report is produced"
        raise ExperimentError(msg)
    return fingerprint, outcomes


def outcome_rows(outcomes: Sequence[Outcome]) -> list[dict[str, Any]]:
    """Content-free per-item rows for artefacts."""
    return [
        {
            "arm": o.arm,
            "item": o.item,
            "family": o.family,
            "model": o.model or "",
            "score": "" if o.score is None else round(o.score, 6),
            "passed": int(o.passed),
            "cost_usd": round(o.cost_usd, 10),
            "latency_ms": "" if o.latency_ms is None else round(o.latency_ms, 3),
            "error": o.error or "",
            "reason": o.reason,
        }
        for o in outcomes
    ]
