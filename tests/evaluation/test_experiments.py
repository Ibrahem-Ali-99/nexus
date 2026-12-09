"""M7 evaluation platform: datasets, evaluators, configurations, executors, reports (EV-1, EV-4)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nexus.evaluation import evaluators
from nexus.evaluation.experiment import (
    EndpointExecutor,
    ExperimentError,
    Outcome,
    PrecomputedExecutor,
    Price,
    parse_config,
    require_loopback,
    reservation_usd,
    run_experiment,
)
from nexus.evaluation.experiments import compare_runs, history, main, write_run
from nexus.evaluation.report import summarise
from nexus.evaluation.suite import (
    DatasetError,
    DatasetItem,
    EvalDataset,
    Precomputed,
    load_jsonl,
    write_jsonl,
)
from nexus.store.evaluation import RUN_ID

ITEM = evaluators.EvalItem("i", "f", "42")


# ----------------------------------------------------------------------------- evaluators


@pytest.mark.parametrize(
    ("name", "params", "reference", "response", "expected"),
    [
        ("exact_match", {}, "Paris", "  paris ", 1.0),
        ("exact_match", {"case_sensitive": True}, "Paris", "paris", 0.0),
        ("contains", {}, ["a", "b"], "xx b", 1.0),
        ("contains", {"all": True}, ["a", "b"], "xx b", 0.5),
        ("regex", {"pattern": r"\d{3}"}, None, "code 123", 1.0),
        ("numeric", {}, "42", "so the answer is 42.0", 1.0),
        ("numeric", {"abs_tol": 0.5}, "42", "41.6", 1.0),
        ("numeric", {}, "42", "no number", 0.0),
        ("json_fields", {"required": ["a", "b"]}, None, '{"a": 1}', 0.5),
        (
            "json_fields",
            {"required": ["a"], "allow_fence": True},
            None,
            '```json\n{"a":1}\n```',
            1.0,
        ),
    ],
)
def test_evaluators_are_deterministic_and_bounded(
    name: str, params: dict[str, Any], reference: object, response: str, expected: float
) -> None:
    item = evaluators.EvalItem("i", "f", reference)
    first = evaluators.evaluate(name, params, item, response)
    assert first.value == pytest.approx(expected)
    assert evaluators.evaluate(name, params, item, response) == first


def test_evaluator_parameters_are_validated() -> None:
    with pytest.raises(ValueError, match="unknown parameters"):
        evaluators.get("exact_match").check({"nope": 1})
    with pytest.raises(ValueError, match="pattern"):
        evaluators.get("regex").check({"pattern": "x" * 513})


@settings(max_examples=200, deadline=None)
@given(st.text(max_size=200), st.sampled_from(["exact_match", "contains", "numeric", "regex"]))
def test_every_score_is_in_unit_interval(response: str, name: str) -> None:
    params = {"pattern": "a+"} if name == "regex" else {}
    score = evaluators.evaluate(name, params, ITEM, response)
    assert 0.0 <= score.value <= 1.0
    assert len(score.detail) <= 64  # a short fixed code, never the response


# ----------------------------------------------------------------------------- datasets


def _dataset(n: int = 40, *, quality: tuple[float, ...] = (0.9, 0.6, 0.3)) -> EvalDataset:
    rng = np.random.default_rng(7)
    models = ("big", "mid", "small")
    scores = np.stack([(rng.random(n) < q).astype(float) for q in quality], axis=1)
    costs = np.tile(np.array([0.01, 0.002, 0.0005]), (n, 1))
    tokens = np.tile(rng.integers(50, 4000, size=(n, 1)).astype(float), (1, 3))
    items = tuple(DatasetItem(f"q{i:03d}", "math" if i % 2 else "code") for i in range(n))
    return EvalDataset(
        "toy",
        "v1",
        "MIT",
        "unit test",
        items,
        Precomputed(models, scores, costs, tokens, np.full((n, 3), 100.0)),
    )


def test_dataset_fingerprint_is_stable_and_content_sensitive() -> None:
    a, b = _dataset(), _dataset()
    assert a.fingerprint() == b.fingerprint()
    assert a.ref == "toy@v1"
    assert b.precomputed is not None
    b.precomputed.costs[3, 1] += 1e-9
    assert b.fingerprint() != a.fingerprint()


def test_dataset_validation_refuses_bad_shapes() -> None:
    with pytest.raises(DatasetError, match="duplicate"):
        EvalDataset("x", "v1", "MIT", "s", (DatasetItem("a", "f"), DatasetItem("a", "f")))
    with pytest.raises(DatasetError, match="name"):
        EvalDataset("Bad Name", "v1", "MIT", "s", (DatasetItem("a", "f"),))


def test_jsonl_dataset_round_trip_and_tamper_refusal(tmp_path: Path) -> None:
    manifest = write_jsonl(
        tmp_path / "ds",
        name="smoke",
        version="v1",
        licence="CC0-1.0",
        source="unit",
        items=[
            {
                "id": "1",
                "family": "f",
                "messages": [{"role": "user", "content": "hi"}],
                "reference": "tok0",
            }
        ],
    )
    dataset = load_jsonl(manifest)
    assert dataset.ref == "smoke@v1"
    assert dataset.items[0].messages[0]["content"] == "hi"
    with pytest.raises(FileExistsError):
        write_jsonl(tmp_path / "ds", name="smoke", version="v1", licence="x", source="x", items=[])
    items = tmp_path / "ds" / "items.jsonl"
    items.write_text(items.read_text(encoding="utf-8").replace("hi", "ho"), encoding="utf-8")
    with pytest.raises(DatasetError, match="items_sha256"):
        load_jsonl(manifest)


# ----------------------------------------------------------------------------- configurations


def _config(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "toy comparison",
        "dataset": "toy@v1",
        "evaluator": {"name": "precomputed_score"},
        "arms": [
            {"name": "big", "model": "big"},
            {"name": "small", "model": "small"},
            {
                "name": "by-length",
                "route": {
                    "strategy": "rule",
                    "candidates": ["big", "small"],
                    "default_model": "small",
                    "rules": [
                        {"name": "long", "targets": ["big"], "when": {"min_input_tokens": 2000}}
                    ],
                },
            },
        ],
        "baseline": "big",
        "seed": 1,
        "resamples": 500,
        "thresholds": {"max_quality_drop": 0.05},
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"surprise": 1}, "unknown experiment fields"),
        ({"baseline": "ghost"}, "baseline"),
        ({"arms": []}, "arms"),
        ({"arms": [{"name": "a", "model": "x", "route": {}}]}, "exactly one"),
        ({"arms": [{"name": "k", "route": {"strategy": "knn", "candidates": ["a"]}}]}, "strategy"),
        ({"evaluator": {"name": "llm_judge"}}, "llm_judge"),
        ({"resamples": 5}, "resamples"),
        ({"executor": "endpoint", "endpoint": "http://127.0.0.1:1"}, "max_requests"),
        (
            {
                "executor": "endpoint",
                "endpoint": "https://api.example.com",
                "budget": {"max_requests": 1},
            },
            "loopback",
        ),
        ({"budget": {"max_requests": 1}}, "only to the endpoint"),
    ],
)
def test_invalid_configurations_are_refused_before_running(
    change: dict[str, Any], message: str
) -> None:
    with pytest.raises(ExperimentError, match=message):
        parse_config(_config(**change))


@pytest.mark.parametrize(
    "url",
    ["http://localhost:8080", "http://127.0.0.1:1", "http://[::1]:9", "https://127.5.0.1/x"],
)
def test_loopback_endpoints_are_accepted(url: str) -> None:
    require_loopback(url)


@pytest.mark.parametrize(
    "url", ["http://10.0.0.1", "http://localhost.evil.com", "http://0.0.0.0", "ftp://127.0.0.1"]
)
def test_non_loopback_endpoints_are_refused(url: str) -> None:
    with pytest.raises(ExperimentError):
        require_loopback(url)


# ----------------------------------------------------------------------------- runs and reports


def _run(config: dict[str, Any], dataset: EvalDataset) -> tuple[Any, list[Any]]:
    parsed = parse_config(config)
    return parsed, asyncio.run(run_experiment(parsed, dataset, PrecomputedExecutor()))[1]


def test_precomputed_run_is_reproducible_and_route_arms_run_gateway_logic() -> None:
    dataset = _dataset()
    config, outcomes = _run(_config(), dataset)
    _, again = _run(_config(), dataset)
    assert outcomes == again
    first = summarise(config, outcomes)
    assert first == summarise(config, again)
    route = [o for o in outcomes if o.arm == "by-length"]
    tokens = dataset.precomputed.prompt_tokens[:, 0]  # type: ignore[union-attr]
    for o, t in zip(route, tokens, strict=True):
        assert o.model == ("big" if t >= 2000 else "small")
    assert first["arms"]["big"]["quality_mean"] > first["arms"]["small"]["quality_mean"]
    assert first["arms"]["small"]["cost_total_usd"] < first["arms"]["big"]["cost_total_usd"]


def test_a_clearly_worse_arm_is_a_regression_and_an_identical_one_passes() -> None:
    dataset = _dataset(n=200, quality=(0.9, 0.9, 0.2))
    config = _config(
        arms=[
            {"name": "big", "model": "big"},
            {"name": "same", "model": "big"},
            {"name": "small", "model": "small"},
        ]
    )
    parsed, outcomes = _run(config, dataset)
    report = summarise(parsed, outcomes)
    assert report["comparisons"]["same"]["verdict"] == "pass"
    assert report["comparisons"]["same"]["quality_delta"] == 0.0
    assert report["comparisons"]["small"]["verdict"] == "regression"
    assert report["regression"] is True
    low, high = report["comparisons"]["small"]["quality_delta_ci"]
    assert low <= report["comparisons"]["small"]["quality_delta"] <= high


def test_a_small_sample_with_a_small_drop_is_inconclusive_not_pass() -> None:
    dataset = _dataset(n=30, quality=(0.7, 0.66, 0.66))
    parsed, outcomes = _run(
        _config(arms=[{"name": "big", "model": "big"}, {"name": "mid", "model": "mid"}]), dataset
    )
    verdict = summarise(parsed, outcomes)["comparisons"]["mid"]["verdicts"]["quality"]
    assert verdict in {"inconclusive", "regression"}


def test_cost_gate_flags_a_more_expensive_arm() -> None:
    dataset = _dataset(n=100, quality=(0.9, 0.9, 0.9))
    parsed, outcomes = _run(
        _config(
            arms=[{"name": "small", "model": "small"}, {"name": "big", "model": "big"}],
            baseline="small",
            thresholds={"max_quality_drop": 0.05, "max_cost_increase": 0.1},
        ),
        dataset,
    )
    assert summarise(parsed, outcomes)["comparisons"]["big"]["verdicts"]["cost"] == "regression"


def test_a_pinned_fingerprint_mismatch_is_refused() -> None:
    with pytest.raises(ExperimentError, match="fingerprint"):
        _run(_config(dataset_fingerprint="0" * 64), _dataset())
    with pytest.raises(ExperimentError, match="names"):
        _run(_config(dataset="other@v1"), _dataset())


def test_artefacts_compare_and_history(tmp_path: Path) -> None:
    dataset = _dataset(n=60)
    parsed, outcomes = _run(_config(), dataset)
    provenance = {
        "run_id": "eval-a",
        "git_sha": "0" * 40,
        "dataset_fingerprint": dataset.fingerprint(),
    }
    report = write_run(tmp_path / "eval-a", config=parsed, outcomes=outcomes, provenance=provenance)
    write_run(
        tmp_path / "eval-b",
        config=parsed,
        outcomes=outcomes,
        provenance=provenance | {"run_id": "eval-b"},
    )
    md = (tmp_path / "eval-a" / "report.md").read_text(encoding="utf-8")
    assert "MEASURED" in md
    assert "not a production routing result" in md
    assert json.loads((tmp_path / "eval-a" / "report.json").read_text())["items"] == 60
    same = compare_runs(tmp_path / "eval-a", tmp_path / "eval-b", "by-length")
    assert same["comparisons"]["candidate"]["verdict"] == "pass"
    runs = history(tmp_path)
    assert [r["run_id"] for r in runs] == ["eval-a", "eval-b"]
    assert runs[0]["regression"] == report["regression"]
    with pytest.raises(FileExistsError):
        write_run(tmp_path / "eval-a", config=parsed, outcomes=outcomes, provenance=provenance)
    assert main(["compare", str(tmp_path / "eval-a"), str(tmp_path / "eval-b"), "--arm", "x"]) == 2


# ----------------------------------------------------------------------------- endpoint executor


def _jsonl(tmp_path: Path, n: int) -> EvalDataset:
    items = [
        {
            "id": str(i),
            "family": "f",
            "messages": [{"role": "user", "content": f"q{i}"}],
            "reference": "tok0",
        }
        for i in range(n)
    ]
    return load_jsonl(
        write_jsonl(
            tmp_path / "ds",
            name="smoke",
            version="v1",
            licence="CC0-1.0",
            source="unit",
            items=items,
        )
    )


def _endpoint_config(**budget: Any) -> dict[str, Any]:
    return {
        "name": "endpoint",
        "dataset": "smoke@v1",
        "executor": "endpoint",
        "endpoint": "http://127.0.0.1:8080",
        "evaluator": {"name": "contains"},
        "arms": [{"name": "echo", "model": "mock-echo"}],
        "resamples": 100,
        "prices": {"mock-echo": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}},
        "budget": {"max_requests": 10, "max_cost_usd": 1.0} | budget,
    }


def test_endpoint_executor_scores_without_keeping_content(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        n = int(json.loads(request.content)["messages"][0]["content"][1:])
        if n == 3:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "model": "mock-echo",
                "choices": [{"message": {"content": "tok0 tok1"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    config = parse_config(_endpoint_config())
    _, outcomes = asyncio.run(
        run_experiment(
            config, _jsonl(tmp_path, 5), EndpointExecutor("k", httpx.MockTransport(handler))
        )
    )
    assert len(seen) == 5
    assert seen[0].headers["authorization"] == "Bearer k"
    failed = [o for o in outcomes if o.error]
    assert [o.error for o in failed] == ["http_503"]
    ok = [o for o in outcomes if not o.error]
    assert all(o.score == 1.0 and o.cost_usd == pytest.approx(0.00002) for o in ok)
    assert json.loads(seen[0].content)["max_tokens"] == 256
    assert all(o.latency_ms is not None for o in outcomes)
    assert not any("tok1" in json.dumps(o.__dict__) for o in outcomes)


def test_endpoint_executor_refuses_a_run_over_its_request_budget(tmp_path: Path) -> None:
    config = parse_config(_endpoint_config(max_requests=3))
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    with pytest.raises(ExperimentError, match="max_requests"):
        asyncio.run(
            run_experiment(
                config, _jsonl(tmp_path, 5), EndpointExecutor("k", httpx.MockTransport(handler))
            )
        )
    assert calls == 0


def test_endpoint_executor_never_overshoots_its_cost_budget_under_concurrency(
    tmp_path: Path,
) -> None:
    """Reserve-then-settle: with 8 concurrent workers the realised spend stays within
    max_cost_usd, and the stopped run produces no report."""
    dataset = _jsonl(tmp_path, 40)
    hold = reservation_usd(dataset.items[0].messages, 256, {"m": Price(1.0, 2.0)})
    cap = hold * 1.5  # room for one request in flight at a time
    config = parse_config(_endpoint_config(max_cost_usd=cap, concurrency=8, max_requests=40))
    billed: list[float] = []
    in_flight = peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.001)
        in_flight -= 1
        billed.append((10 * 1.0 + 5 * 2.0) / 1e6)
        return httpx.Response(
            200,
            json={
                "model": "mock-echo",
                "choices": [{"message": {"content": "tok0"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    with pytest.raises(ExperimentError, match="stopped early"):
        asyncio.run(
            run_experiment(config, dataset, EndpointExecutor("k", httpx.MockTransport(handler)))
        )
    assert peak == 1
    assert 0 < len(billed) < 40
    assert sum(billed) <= cap


def test_usage_beyond_the_reservation_stops_the_run(tmp_path: Path) -> None:
    config = parse_config(_endpoint_config(concurrency=1))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "mock-echo",
                "choices": [{"message": {"content": "x"}}],
                "usage": {"prompt_tokens": 10_000, "completion_tokens": 5},
            },
        )

    with pytest.raises(ExperimentError, match="usage_exceeded_reservation"):
        asyncio.run(
            run_experiment(
                config, _jsonl(tmp_path, 3), EndpointExecutor("k", httpx.MockTransport(handler))
            )
        )


def test_an_unpriced_served_model_stops_the_run(tmp_path: Path) -> None:
    config = parse_config(_endpoint_config(concurrency=1))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"model": "paid-model", "choices": [{"message": {"content": "x"}}]}
        )

    with pytest.raises(ExperimentError, match="served_model_mismatch"):
        asyncio.run(
            run_experiment(
                config, _jsonl(tmp_path, 3), EndpointExecutor("k", httpx.MockTransport(handler))
            )
        )


def test_endpoint_configs_need_a_cost_budget_and_priced_arms() -> None:
    no_cost = _endpoint_config()
    del no_cost["budget"]["max_cost_usd"]
    with pytest.raises(ExperimentError, match="max_cost_usd"):
        parse_config(no_cost)
    with pytest.raises(ExperimentError, match="prices"):
        parse_config(_endpoint_config() | {"prices": {}})


def test_cost_gate_with_a_free_baseline_and_generated_run_ids_are_registrable() -> None:
    dataset = _dataset(n=50)
    assert dataset.precomputed is not None
    dataset.precomputed.costs[:, 2] = 0.0
    parsed, outcomes = _run(
        _config(
            arms=[{"name": "free", "model": "small"}, {"name": "big", "model": "big"}],
            baseline="free",
            thresholds={"max_quality_drop": None, "max_cost_increase": 0.1},
        ),
        dataset,
    )
    assert summarise(parsed, outcomes)["comparisons"]["big"]["verdicts"]["cost"] == "regression"
    assert RUN_ID.fullmatch("eval-e1-x-20261208T101010Z-abcd1234".lower())


def test_latency_gate_uses_an_interval_and_comparisons_are_bonferroni_adjusted(
    tmp_path: Path,
) -> None:
    config = parse_config(
        _config(
            arms=[
                {"name": "a", "model": "big"},
                {"name": "b", "model": "big"},
                {"name": "c", "model": "big"},
            ],
            baseline="a",
            thresholds={"max_quality_drop": None, "max_p95_latency_ms": 50.0},
        )
    )
    outcomes = [
        Outcome(arm, f"q{i}", "f", "big", 1.0, True, 0.0, lat, None)
        for arm, lat in (("a", 10.0), ("b", 10.0), ("c", 100.0))
        for i in range(40)
    ]
    report = summarise(config, outcomes)
    assert report["comparison_level"] == pytest.approx(1 - 0.05 / 2)
    assert report["comparisons"]["b"]["verdicts"]["p95_latency"] == "pass"
    assert report["comparisons"]["c"]["verdicts"]["p95_latency"] == "regression"


def test_endpoint_executor_needs_a_key() -> None:
    with pytest.raises(ExperimentError, match="API key"):
        EndpointExecutor("")


def test_endpoint_executor_sends_route_arms_to_the_routes_decision(tmp_path: Path) -> None:
    """A route arm is decided per item by the production decide_route and the request goes to
    the chosen model; an unpriced route candidate is refused before any request."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        sent.append(model)
        return httpx.Response(
            200,
            headers={"x-nexus-model": model},  # the gateway's served alias
            json={
                "model": "upstream-name",
                "choices": [{"message": {"content": "tok0"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 1},
            },
        )

    raw = _endpoint_config() | {
        "arms": [
            {"name": "echo", "model": "mock-echo"},
            {
                "name": "cheap",
                "route": {"strategy": "cheapest", "candidates": ["mock-echo", "mock-cheap"]},
            },
        ],
        "prices": {
            "mock-echo": {"input_per_mtok": 1.0, "output_per_mtok": 2.0},
            "mock-cheap": {"input_per_mtok": 0.1, "output_per_mtok": 0.2},
        },
    }
    _, outcomes = asyncio.run(
        run_experiment(
            parse_config(raw),
            _jsonl(tmp_path, 3),
            EndpointExecutor("k", httpx.MockTransport(handler)),
        )
    )
    route = [o for o in outcomes if o.arm == "cheap"]
    assert {o.model for o in route} == {"mock-cheap"}
    assert sent.count("mock-cheap") == 3
    unpriced = raw | {"prices": {"mock-echo": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}}}
    with pytest.raises(ExperimentError, match="cheap"):
        parse_config(unpriced)


@pytest.mark.parametrize(
    ("usage", "model", "error"),
    [
        ({"prompt_tokens": 4, "completion_tokens": -1_000_000}, "mock-echo", "malformed_response"),
        ({"prompt_tokens": 4.5, "completion_tokens": 1}, "mock-echo", "malformed_response"),
        ({"prompt_tokens": 4, "completion_tokens": 1}, "mock-other", "served_model_mismatch"),
    ],
)
def test_endpoint_executor_distrusts_usage_and_served_model(
    tmp_path: Path, usage: dict[str, Any], model: str, error: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"model": model, "choices": [{"message": {"content": "tok0"}}], "usage": usage},
        )

    raw = _endpoint_config()
    raw["prices"] |= {"mock-other": {"input_per_mtok": 0.01, "output_per_mtok": 0.01}}
    run = run_experiment(
        parse_config(raw), _jsonl(tmp_path, 1), EndpointExecutor("k", httpx.MockTransport(handler))
    )
    if error == "served_model_mismatch":  # stops the run: no verdicts on misattributed results
        with pytest.raises(ExperimentError, match=error):
            asyncio.run(run)
        return
    _, outcomes = asyncio.run(run)
    assert [o.error for o in outcomes] == [error]
    assert all(o.cost_usd is None or o.cost_usd >= 0 for o in outcomes)
