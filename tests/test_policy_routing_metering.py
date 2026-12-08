"""Request validation (GW-1), constraint filter (RT-3a), static strategy (RT-1), cost (PV-6)
and the usage ledger (M1.6)."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import hmac
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import asyncpg
import pytest
from hypothesis import given
from hypothesis import strategies as st

from nexus.metering.cost import cost_usd, estimate_text_tokens, message_characters
from nexus.metering.ledger import (
    DecisionRecord,
    LedgerWriter,
    RecordRejectedError,
    SpillFiles,
    UsageRecord,
    is_permanent,
    retention_cutoff,
)
from nexus.pipeline.errors import GatewayError
from nexus.pipeline.request import parse_chat_request, recordable_model
from nexus.policy.classification import effective_classification
from nexus.policy.constraints import Exclusion, Requirements, exclusion, filter_candidates
from nexus.policy.registry import Deployment, Price
from nexus.routing.strategy import Candidate, RoutingRequest, RoutingStrategy, StaticStrategy
from nexus.store.migrate import scram_sha256_verifier
from nexus.tiers import PrivacyTier

MESSAGES = [{"role": "user", "content": "hi"}]


# Request validation ------------------------------------------------------------------------
def test_minimal_request() -> None:
    request = parse_chat_request({"model": "m", "messages": MESSAGES})
    assert request.model == "m"
    assert not request.stream
    assert request.capabilities == frozenset()
    assert request.upstream_body == {"model": "m", "messages": MESSAGES}


def test_capabilities_and_nexus_options() -> None:
    request = parse_chat_request(
        {
            "model": "m",
            "messages": MESSAGES,
            "tools": [{"type": "function"}],
            "seed": 1,
            "n": 2,
            "logprobs": True,
            "response_format": {"type": "json_object"},
            "max_tokens": 10,
            "stream": True,
            "stream_options": {"include_usage": True},
            "store": False,
            "nexus": {"classification": "restricted"},
        }
    )
    assert request.capabilities == {"tools", "seed", "n", "logprobs", "response_format"}
    assert request.requested_classification is PrivacyTier.RESTRICTED
    assert request.client_wants_usage
    assert request.requested_output_tokens == 10
    assert "nexus" not in request.upstream_body
    assert "store" not in request.upstream_body


def test_false_or_single_choice_options_need_no_capability() -> None:
    request = parse_chat_request(
        {"model": "m", "messages": MESSAGES, "logprobs": False, "n": 1, "tools": None}
    )
    assert request.capabilities == frozenset()


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ([], "invalid_request"),
        ({"messages": MESSAGES}, "invalid_request"),
        ({"model": "", "messages": MESSAGES}, "invalid_request"),
        ({"model": "x\u0000", "messages": MESSAGES}, "invalid_request"),
        ({"model": "x\ud800", "messages": MESSAGES}, "invalid_request"),
        ({"model": "x\n", "messages": MESSAGES}, "invalid_request"),
        ({"model": "m" * 257, "messages": MESSAGES}, "invalid_request"),
        ({"model": "m", "messages": []}, "invalid_request"),
        ({"model": "m", "messages": ["x"]}, "invalid_request"),
        ({"model": "m", "messages": MESSAGES, "stream": "yes"}, "invalid_request"),
        ({"model": "m", "messages": MESSAGES, "stream_options": {}}, "invalid_request"),
        ({"model": "m", "messages": MESSAGES, "max_tokens": 0}, "invalid_request"),
        ({"model": "m", "messages": MESSAGES, "max_tokens": True}, "invalid_request"),
        ({"model": "m", "messages": MESSAGES, "frobnicate": 1}, "unknown_parameter"),
        ({"model": "m", "messages": MESSAGES, "store": True}, "unsupported"),
        ({"model": "m", "messages": MESSAGES, "nexus": {"classification": "x"}}, "invalid_request"),
        ({"model": "m", "messages": MESSAGES, "nexus": {"quality": 1}}, "invalid_request"),
    ],
)
def test_invalid_requests_are_400(body: object, code: str) -> None:
    with pytest.raises(GatewayError) as caught:
        parse_chat_request(body)
    assert caught.value.status == 400
    assert caught.value.code == code


@given(st.sampled_from(list(PrivacyTier)), st.none() | st.sampled_from(list(PrivacyTier)))
def test_client_classification_can_only_raise(floor: PrivacyTier, requested: object) -> None:
    effective = effective_classification(floor, requested)  # type: ignore[arg-type]
    assert effective.rank >= floor.rank
    if requested is not None:
        assert isinstance(requested, PrivacyTier)
        assert effective.rank >= requested.rank


# Constraint filter -------------------------------------------------------------------------
def _deployment(alias: str = "a", **overrides: object) -> Deployment:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "alias": alias,
        "provider": "openai_compatible",
        "upstream_model": "u",
        "endpoint": "https://api.example.com/v1",
        "api_key_env": None,
        "privacy_tier": PrivacyTier.ZDR,
        "region": "eu",
        "context_window": 1000,
        "max_output_tokens": 100,
        "capabilities": frozenset({"tools"}),
        "allow_private_network": False,
        "enabled": True,
        "price": Price(Decimal(1), Decimal(2)),
    }
    values.update(overrides)
    return Deployment(**values)  # type: ignore[arg-type]


def _requirements(**overrides: object) -> Requirements:
    values: dict[str, object] = {
        "classification": PrivacyTier.PUBLIC,
        "allowed_regions": (),
        "key_allowed_models": (),
        "capabilities": frozenset(),
        "estimated_input_tokens": 10,
        "requested_output_tokens": 10,
    }
    values.update(overrides)
    return Requirements(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("deployment", "requirements", "expected"),
    [
        (_deployment(), _requirements(), None),
        (_deployment(enabled=False), _requirements(), Exclusion.DISABLED),
        (_deployment(), _requirements(key_allowed_models=("b",)), Exclusion.NOT_ALLOWED_FOR_KEY),
        (_deployment(), _requirements(classification=PrivacyTier.RESTRICTED),
         Exclusion.PRIVACY_TIER),
        (_deployment(), _requirements(allowed_regions=("us",)), Exclusion.REGION),
        (_deployment(), _requirements(capabilities=frozenset({"seed"})), Exclusion.CAPABILITY),
        (_deployment(), _requirements(estimated_input_tokens=995), Exclusion.CONTEXT_WINDOW),
        (_deployment(), _requirements(requested_output_tokens=101), Exclusion.CONTEXT_WINDOW),
        (_deployment(price=None), _requirements(), Exclusion.NO_PRICE),
    ],
)  # fmt: skip
def test_exclusions(
    deployment: Deployment, requirements: Requirements, expected: Exclusion | None
) -> None:
    assert exclusion(deployment, requirements) is expected


@given(
    tier=st.sampled_from(list(PrivacyTier)),
    classification=st.sampled_from(list(PrivacyTier)),
    region=st.sampled_from(["eu", "us"]),
    allowed=st.lists(st.sampled_from(["eu", "us"]), unique=True).map(tuple),
)
def test_filter_never_admits_a_tier_or_region_violation(
    tier: PrivacyTier, classification: PrivacyTier, region: str, allowed: tuple[str, ...]
) -> None:
    eligible, _ = filter_candidates(
        [_deployment(privacy_tier=tier, region=region)],
        _requirements(classification=classification, allowed_regions=allowed),
    )
    for deployment in eligible:
        assert deployment.privacy_tier.rank >= classification.rank
        assert not allowed or deployment.region in allowed


# Routing strategy --------------------------------------------------------------------------
def test_static_strategy_satisfies_the_protocol() -> None:
    strategy: RoutingStrategy = StaticStrategy()
    candidates = [Candidate("a", 1, 2), Candidate("b", 1, 2)]
    chosen = strategy.decide(RoutingRequest("b"), candidates)
    assert (chosen.chosen, chosen.reason_code, chosen.ranked) == ("b", "concrete_alias", ("a", "b"))
    missing = strategy.decide(RoutingRequest("c"), candidates)
    assert missing.chosen is None
    assert missing.reason_code == "no_eligible_model"


# Cost and estimates ------------------------------------------------------------------------
def test_cost() -> None:
    base = {"input_per_mtok": Decimal("1.0"), "output_per_mtok": Decimal("2.0")}
    assert cost_usd(
        input_tokens=1_000_000, output_tokens=500_000, reasoning_tokens=None,
        reasoning_per_mtok=None, **base,
    ) == Decimal("2.000000000")  # fmt: skip
    # Reasoning tokens are part of output and re-priced only with a reasoning price.
    assert cost_usd(
        input_tokens=0, output_tokens=1_000_000, reasoning_tokens=400_000,
        reasoning_per_mtok=Decimal("5.0"), **base,
    ) == Decimal("3.200000000")  # fmt: skip
    assert cost_usd(
        input_tokens=0, output_tokens=1_000_000, reasoning_tokens=400_000,
        reasoning_per_mtok=None, **base,
    ) == Decimal("2.000000000")  # fmt: skip


def test_estimates() -> None:
    assert estimate_text_tokens(0) == 0
    assert estimate_text_tokens(9) == 3
    assert (
        message_characters(
            [
                {"role": "user", "content": "abcd"},
                {"role": "user", "content": [{"type": "text", "text": "ef"}, {"type": "image"}]},
                {"role": "assistant"},
            ]
        )
        == 6
    )
    assert message_characters("nope") == 0


# Usage ledger ------------------------------------------------------------------------------
def _record(tenant: uuid.UUID, *, decision: bool = True) -> UsageRecord:
    return UsageRecord(
        id=uuid.uuid4(),
        ts=datetime.now(UTC),
        tenant_id=tenant,
        project_id=None,
        api_key_id=uuid.uuid4(),
        model_alias="mock/echo",
        deployment_id=uuid.uuid4(),
        stream=True,
        status="ok",
        http_status=200,
        error_code=None,
        in_tokens=3,
        out_tokens=4,
        reasoning_tokens=None,
        usage_estimated=False,
        cost_usd=Decimal("0.000011000"),
        ttft_ms=1.5,
        latency_ms=2.5,
        upstream_ms=1.0,
        trace_id=None,
        decision=DecisionRecord("static", "static-v1", "mock/echo", "concrete_alias", {}, [])
        if decision
        else None,
    )


class _Store:
    def __init__(self) -> None:
        self.fail = False
        self.writes: list[tuple[uuid.UUID, list[UsageRecord]]] = []

    async def write(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> None:
        if self.fail:
            msg = "database down"
            raise ConnectionError(msg)
        assert all(r.tenant_id == tenant_id for r in records)  # never mixes tenants
        self.writes.append((tenant_id, records))


def test_spill_roundtrip(tmp_path: Path) -> None:
    spill = SpillFiles(tmp_path)
    records = [_record(uuid.uuid4()), _record(uuid.uuid4(), decision=False)]
    path = spill.write(records)
    assert path is not None
    assert spill.pending() == [path]
    assert spill.read(path) == records
    assert spill.write([]) is None
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.anyio
async def test_ledger_groups_by_tenant(tmp_path: Path) -> None:
    store = _Store()
    writer = LedgerWriter(store, SpillFiles(tmp_path), batch_size=100, flush_interval=0.01)
    a, b = uuid.uuid4(), uuid.uuid4()
    writer.start()
    for tenant in (a, b, a):
        writer.submit(_record(tenant))
    await writer.stop()
    assert sorted((t, len(r)) for t, r in store.writes) == sorted([(a, 2), (b, 1)])


@pytest.mark.anyio
async def test_ledger_spills_when_store_fails_and_replays_idempotently(tmp_path: Path) -> None:
    store = _Store()
    store.fail = True
    spilled: list[int] = []
    writer = LedgerWriter(
        store, SpillFiles(tmp_path), batch_size=100, flush_interval=0.01, on_spill=spilled.append
    )
    writer.start()
    records = [_record(uuid.uuid4()) for _ in range(3)]
    for record in records:
        writer.submit(record)
    await writer.stop()
    assert sum(spilled) == 3
    assert store.writes == []
    assert await writer.replay() == 0  # still down: files kept
    assert len(SpillFiles(tmp_path).pending()) >= 1
    store.fail = False
    assert await writer.replay() == 3
    assert SpillFiles(tmp_path).pending() == []
    written = [r for _, batch in store.writes for r in batch]
    assert sorted(r.id for r in written) == sorted(r.id for r in records)


@pytest.mark.anyio
async def test_ledger_overflow_spills_instead_of_dropping(tmp_path: Path) -> None:
    store = _Store()
    writer = LedgerWriter(store, SpillFiles(tmp_path), batch_size=10, flush_interval=1, max_queue=2)
    for _ in range(5):
        writer.submit(_record(uuid.uuid4()))  # writer not started: queue fills, rest spills
    assert writer.queued == 2
    spilled = [r for p in SpillFiles(tmp_path).pending() for r in SpillFiles.read(p)]
    assert len(spilled) == 3
    await writer.stop()
    assert sum(len(r) for _, r in store.writes) == 2


def test_unreadable_spill_file_is_left_in_place(tmp_path: Path) -> None:
    (tmp_path / "usage-bad.jsonl").write_text("{not json\n", encoding="utf-8")
    writer = LedgerWriter(_Store(), SpillFiles(tmp_path), batch_size=1, flush_interval=1)
    assert asyncio.run(writer.replay()) == 0
    assert (tmp_path / "usage-bad.jsonl").exists()


def test_recordable_model_only_keeps_safe_aliases() -> None:
    assert recordable_model("openai/gpt-4o-mini") == "openai/gpt-4o-mini"
    for unsafe in ("x\u0000", "x\ud800", "", "m" * 257, 42, None):
        assert recordable_model(unsafe) == ""


class _PoisonStore(_Store):
    """Rejects any batch containing a record whose alias is ``poison`` (like a NUL byte)."""

    async def write(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> None:
        if any(r.model_alias == "poison" for r in records):
            msg = "CharacterNotInRepertoireError"
            raise RecordRejectedError(msg)
        await super().write(tenant_id, records)


def _poison(tenant: uuid.UUID) -> UsageRecord:
    return dataclasses.replace(_record(tenant), model_alias="poison")


@pytest.mark.anyio
async def test_rejected_row_is_dead_lettered_and_the_rest_of_the_batch_is_written(
    tmp_path: Path,
) -> None:
    store = _PoisonStore()
    dead: list[int] = []
    writer = LedgerWriter(
        store,
        SpillFiles(tmp_path),
        batch_size=100,
        flush_interval=0.01,
        on_dead_letter=dead.append,
    )
    tenant = uuid.uuid4()
    good = [_record(tenant), _record(tenant)]
    bad = _poison(tenant)
    writer.start()
    for record in (good[0], bad, good[1]):
        writer.submit(record)
    await writer.stop()
    written = sorted(r.id for _, batch in store.writes for r in batch)
    assert written == sorted(r.id for r in good)  # the expensive request is still billed
    assert dead == [1]
    assert SpillFiles(tmp_path).pending() == []  # nothing left blocking replay
    dead_letter = SpillFiles(tmp_path / "dead-letter")
    assert [r.id for p in dead_letter.pending() for r in dead_letter.read(p)] == [bad.id]


@pytest.mark.anyio
async def test_replay_skips_past_a_poisoned_file(tmp_path: Path) -> None:
    spill = SpillFiles(tmp_path)
    tenant = uuid.uuid4()
    spill.write([_poison(tenant), _record(tenant)])  # sorts first
    later = [_record(uuid.uuid4()), _record(uuid.uuid4())]
    spill.write(later)
    store = _PoisonStore()
    writer = LedgerWriter(store, spill, batch_size=10, flush_interval=1)
    assert await writer.replay() == 4  # 1 dead-lettered, 3 written
    assert spill.pending() == []
    written = {r.id for _, batch in store.writes for r in batch}
    assert {r.id for r in later} <= written


@pytest.mark.anyio
async def test_replay_keeps_files_it_cannot_write_and_continues(tmp_path: Path) -> None:
    class _OneTenantDown(_Store):
        def __init__(self, down: uuid.UUID) -> None:
            super().__init__()
            self.down = down

        async def write(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> None:
            if tenant_id == self.down:
                msg = "no partition"
                raise ConnectionError(msg)
            await super().write(tenant_id, records)

    spill = SpillFiles(tmp_path)
    blocked = uuid.uuid4()
    kept = spill.write([_record(blocked)])
    spill.write([_record(uuid.uuid4())])
    writer = LedgerWriter(_OneTenantDown(blocked), spill, batch_size=10, flush_interval=1)
    assert await writer.replay() == 1
    assert spill.pending() == [kept]


@pytest.mark.anyio
async def test_spill_failure_never_raises_into_the_request_path(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")  # mkdir under a file fails
    store = _Store()
    store.fail = True
    lost: list[int] = []
    writer = LedgerWriter(
        store, SpillFiles(blocker / "spill"), batch_size=10, flush_interval=0.01, max_queue=1,
        on_lost=lost.append,
    )  # fmt: skip
    writer.start()
    writer.submit(_record(uuid.uuid4()))
    writer.submit(_record(uuid.uuid4()))  # queue full and spill fails: must not raise
    await writer.stop()  # the writer task survived the failed spill
    assert sum(lost) == 2


def test_permanent_error_classification() -> None:
    assert is_permanent(asyncpg.exceptions.CharacterNotInRepertoireError("nul"))
    assert is_permanent(asyncpg.exceptions.NumericValueOutOfRangeError("int4"))
    assert is_permanent(UnicodeEncodeError("utf-8", "x", 0, 1, "surrogate"))
    named = asyncpg.exceptions.CheckViolationError("check")
    named.constraint_name = "request_log_in_tokens_check"
    assert is_permanent(named)
    assert not is_permanent(asyncpg.exceptions.CheckViolationError("no partition of relation"))
    assert not is_permanent(ConnectionError("down"))
    assert not is_permanent(asyncpg.exceptions.TooManyConnectionsError("busy"))


def test_scram_verifier_matches_rfc7677_derivation() -> None:
    # Known-answer test against an independent derivation of the same RFC 5802 keys.
    salt = bytes(range(16))
    verifier = scram_sha256_verifier("pencil", salt=salt)
    prefix, keys = verifier.split("$", 1)[1].split("$")
    iterations, b64salt = prefix.split(":")
    assert verifier.startswith("SCRAM-SHA-256$4096:")
    assert int(iterations) == 4096
    assert base64.b64decode(b64salt) == salt
    salted = hashlib.pbkdf2_hmac("sha256", b"pencil", salt, 4096)
    stored = hashlib.sha256(hmac.new(salted, b"Client Key", "sha256").digest()).digest()
    server = hmac.new(salted, b"Server Key", "sha256").digest()
    assert keys == f"{base64.b64encode(stored).decode()}:{base64.b64encode(server).decode()}"
    assert "pencil" not in verifier
    assert scram_sha256_verifier("pencil") != scram_sha256_verifier("pencil")  # random salt


@pytest.mark.parametrize(
    ("now", "months", "expected"),
    [
        (datetime(2026, 12, 8, tzinfo=UTC), 13, datetime(2025, 11, 1, tzinfo=UTC)),
        (datetime(2026, 1, 31, 23, 59, tzinfo=UTC), 1, datetime(2025, 12, 1, tzinfo=UTC)),
        (datetime(2026, 3, 1, tzinfo=UTC), 14, datetime(2025, 1, 1, tzinfo=UTC)),
    ],
)
def test_retention_cutoff_matches_the_partition_rule(
    now: datetime, months: int, expected: datetime
) -> None:
    assert retention_cutoff(months, now=now) == expected


@pytest.mark.anyio
async def test_records_past_retention_are_dead_lettered_not_retried(tmp_path: Path) -> None:
    store = _Store()
    dead: list[int] = []
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    writer = LedgerWriter(
        store, SpillFiles(tmp_path), batch_size=10, flush_interval=1,
        on_dead_letter=dead.append, retention_cutoff=lambda: cutoff,
    )  # fmt: skip
    tenant = uuid.uuid4()
    old = dataclasses.replace(_record(tenant), ts=datetime(2025, 12, 31, 23, 59, tzinfo=UTC))
    fresh = _record(tenant)
    SpillFiles(tmp_path).write([old, fresh])
    assert await writer.replay() == 2
    assert [r.id for _, batch in store.writes for r in batch] == [fresh.id]
    assert dead == [1]
    assert SpillFiles(tmp_path).pending() == []
