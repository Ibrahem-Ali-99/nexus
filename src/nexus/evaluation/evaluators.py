"""Pluggable, deterministic quality evaluators (M7).

An evaluator turns ``(item, response)`` into a :class:`Score` in [0, 1]. Every evaluator here is
a pure function of its inputs and parameters: the same response always gets the same score, so
runs are reproducible and comparisons are paired exactly.

Model-graded evaluators (LLM judges) are deliberately not provided: a judge is an egress
destination for item content (ADR-013, EV-3/EV-5 are P2) and is not deterministic. The registry
accepts new evaluators with :func:`register`; each declares its parameters, which experiment
configurations validate before a run starts.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

MAX_PATTERN = 512
MAX_REGEX_INPUT = 16_384


@dataclass(frozen=True)
class Score:
    value: float  # in [0, 1]
    passed: bool
    detail: str = ""  # short, content-free (never the response text)


@dataclass(frozen=True)
class EvalItem:
    """What an evaluator may read about an item: its reference and metadata."""

    id: str
    family: str
    reference: Any = None
    metadata: Mapping[str, Any] | None = None


Evaluate = Callable[[EvalItem, str, Mapping[str, Any]], Score]


@dataclass(frozen=True)
class Evaluator:
    name: str
    parameters: frozenset[str]
    evaluate: Evaluate
    description: str

    def check(self, params: Mapping[str, Any]) -> None:
        unknown = set(params) - self.parameters
        if unknown:
            msg = f"evaluator {self.name!r}: unknown parameters {sorted(unknown)}"
            raise ValueError(msg)
        pattern = params.get("pattern")
        if pattern is not None:
            if not isinstance(pattern, str) or len(pattern) > MAX_PATTERN:
                msg = f"evaluator {self.name!r}: pattern must be a string of <= {MAX_PATTERN}"
                raise ValueError(msg)
            re.compile(pattern)


_REGISTRY: dict[str, Evaluator] = {}


def register(evaluator: Evaluator) -> Evaluator:
    if evaluator.name in _REGISTRY:
        msg = f"evaluator {evaluator.name!r} is already registered"
        raise ValueError(msg)
    _REGISTRY[evaluator.name] = evaluator
    return evaluator


def get(name: str) -> Evaluator:
    try:
        return _REGISTRY[name]
    except KeyError:
        msg = f"unknown evaluator {name!r}; known: {sorted(_REGISTRY)}"
        raise ValueError(msg) from None


def names() -> list[str]:
    return sorted(_REGISTRY)


def _binary(ok: bool, detail: str = "") -> Score:
    return Score(1.0 if ok else 0.0, ok, detail)


def _normalise(text: str, params: Mapping[str, Any]) -> str:
    if params.get("strip", True):
        text = text.strip()
    if params.get("collapse_whitespace", True):
        text = " ".join(text.split())
    if not params.get("case_sensitive", False):
        text = text.casefold()
    return text


def _references(item: EvalItem) -> list[str]:
    ref = item.reference
    if isinstance(ref, list):
        return [str(r) for r in ref]
    return [] if ref is None else [str(ref)]


def _exact(item: EvalItem, response: str, params: Mapping[str, Any]) -> Score:
    got = _normalise(response, params)
    return _binary(any(got == _normalise(r, params) for r in _references(item)))


def _contains(item: EvalItem, response: str, params: Mapping[str, Any]) -> Score:
    got = _normalise(response, params)
    refs = [_normalise(r, params) for r in _references(item)]
    if not refs:
        return _binary(False, "no reference")
    if params.get("all", False):
        hits = sum(r in got for r in refs)
        return Score(hits / len(refs), hits == len(refs))
    return _binary(any(r in got for r in refs))


def _regex(item: EvalItem, response: str, params: Mapping[str, Any]) -> Score:
    pattern = params.get("pattern")
    if pattern is None:  # the item's reference is the pattern
        pattern = str(item.reference or "")
    flags = 0 if params.get("case_sensitive", False) else re.IGNORECASE
    # Python's re has no timeout: bound the input so a pathological pattern (configs and
    # datasets are operator-authored) costs bounded, not unbounded, time per item.
    return _binary(re.search(pattern[:MAX_PATTERN], response[:MAX_REGEX_INPUT], flags) is not None)


_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")


def _numeric(item: EvalItem, response: str, params: Mapping[str, Any]) -> Score:
    """The last number in the response is compared with the reference (absolute or relative
    tolerance, default exact)."""
    found = _NUMBER.findall(response.replace(",", ""))
    if not found:
        return _binary(False, "no number")
    try:
        got, want = float(found[-1]), float(item.reference)
    except (TypeError, ValueError):
        return _binary(False, "bad reference")
    tolerance = float(params.get("abs_tol", 0.0))
    relative = float(params.get("rel_tol", 0.0))
    return _binary(math.isclose(got, want, abs_tol=tolerance, rel_tol=relative))


def _json_fields(item: EvalItem, response: str, params: Mapping[str, Any]) -> Score:
    """Valid JSON object; with ``required`` keys (param, or the reference's keys) and, when
    ``match_values`` is set, equal values for them. Partial credit: share of keys satisfied."""
    text = response.strip()
    if params.get("allow_fence", True) and text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        value = json.loads(text)
    except ValueError:
        return _binary(False, "invalid json")
    if not isinstance(value, dict):
        return _binary(False, "not an object")
    reference = item.reference if isinstance(item.reference, dict) else {}
    required = list(params.get("required") or reference.keys())
    if not required:
        return _binary(True)
    match = bool(params.get("match_values", False))
    ok = sum(1 for k in required if k in value and (not match or value[k] == reference.get(k)))
    return Score(ok / len(required), ok == len(required))


def _precomputed(item: EvalItem, response: str, params: Mapping[str, Any]) -> Score:
    """For precomputed datasets: the score recorded with the response (``metadata.score``).
    ``threshold`` (default 0.5) decides ``passed``."""
    meta = item.metadata or {}
    value = float(meta.get("score", 0.0))
    if not 0.0 <= value <= 1.0 or math.isnan(value):
        return _binary(False, "score out of range")
    return Score(value, value >= float(params.get("threshold", 0.5)))


_TEXT = frozenset({"strip", "collapse_whitespace", "case_sensitive"})
register(Evaluator("exact_match", _TEXT, _exact, "normalised response equals a reference"))
register(
    Evaluator("contains", _TEXT | {"all"}, _contains, "response contains a (or every) reference")
)
register(Evaluator("regex", frozenset({"pattern", "case_sensitive"}), _regex, "pattern found"))
register(
    Evaluator(
        "numeric", frozenset({"abs_tol", "rel_tol"}), _numeric, "last number equals reference"
    )
)
register(
    Evaluator(
        "json_fields",
        frozenset({"required", "match_values", "allow_fence"}),
        _json_fields,
        "JSON object with required (and optionally equal) fields",
    )
)
register(
    Evaluator(
        "precomputed_score",
        frozenset({"threshold"}),
        _precomputed,
        "score recorded in a precomputed dataset",
    )
)


def evaluate(name: str, params: Mapping[str, Any], item: EvalItem, response: str) -> Score:
    score = get(name).evaluate(item, response, params)
    if not (0.0 <= score.value <= 1.0) or math.isnan(score.value):
        msg = f"evaluator {name!r} returned {score.value}, outside [0, 1]"
        raise ValueError(msg)
    return score


def describe() -> list[dict[str, Any]]:
    return [
        {"name": e.name, "parameters": sorted(e.parameters), "description": e.description}
        for e in (_REGISTRY[n] for n in names())
    ]
