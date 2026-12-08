"""M6 governance, unit level: the authorisation matrix (property-based), the audit hash chain,
the invalidation bus and the redacted configuration view (ADR-023, SECURITY section 4)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from nexus.config import Settings, describe
from nexus.governance.audit import AuditRecord, canonical, clean_details, verify_chain
from nexus.governance.invalidation import Event, InvalidationBus, Kind
from nexus.governance.rbac import (
    GRANTS,
    PLATFORM_PERMISSIONS,
    Actor,
    ActorKind,
    Permission,
    Role,
    authorize,
    may_mint,
    policy_change_permission,
)
from nexus.tiers import PrivacyTier

pytestmark = pytest.mark.anyio

TENANTS = [uuid.UUID(int=i) for i in range(1, 4)]
NOW = datetime(2026, 12, 8, tzinfo=UTC)

tenant_ids = st.sampled_from([*TENANTS, None])
permissions = st.sampled_from(list(Permission))
roles = st.sampled_from(list(Role))


@st.composite
def actors(draw: st.DrawFn) -> Actor:
    role = draw(roles)
    tenant = None if role is Role.OPERATOR else draw(st.sampled_from(TENANTS))
    expiry = draw(st.one_of(st.none(), st.integers(1, 90).map(lambda d: NOW + timedelta(days=d))))
    return Actor(ActorKind.CREDENTIAL, role, tenant, uuid.uuid4(), expiry)


# Authorisation matrix ---------------------------------------------------------------------------
@given(actors(), permissions, tenant_ids)
def test_no_tenant_role_ever_reaches_another_tenant(
    actor: Actor, permission: Permission, tenant: uuid.UUID | None
) -> None:
    if actor.role is not Role.OPERATOR and authorize(actor, permission, tenant):
        assert tenant == actor.tenant_id
        assert permission not in PLATFORM_PERMISSIONS


@given(actors(), permissions, tenant_ids)
def test_authorisation_never_exceeds_the_role_grant(
    actor: Actor, permission: Permission, tenant: uuid.UUID | None
) -> None:
    if authorize(actor, permission, tenant):
        assert permission in GRANTS[actor.role]


@given(permissions, tenant_ids)
def test_grants_are_monotone_viewer_below_tenant_admin_below_operator(
    permission: Permission, tenant: uuid.UUID | None
) -> None:
    viewer = Actor(ActorKind.CREDENTIAL, Role.VIEWER, TENANTS[0])
    admin = Actor(ActorKind.CREDENTIAL, Role.TENANT_ADMIN, TENANTS[0])
    operator = Actor(ActorKind.STATIC, Role.OPERATOR, None)
    if authorize(viewer, permission, tenant):
        assert authorize(admin, permission, tenant)
    if authorize(admin, permission, tenant):
        assert authorize(operator, permission, tenant)


def test_viewers_only_read_and_tenant_admins_never_hold_the_envelope() -> None:
    assert all(p.value.endswith((".read", ".list")) for p in GRANTS[Role.VIEWER])
    envelope = {
        Permission.TENANT_LIFECYCLE,
        Permission.TENANT_ENVELOPE,
        Permission.TENANT_POLICY_RELAX,
    }
    assert not envelope & GRANTS[Role.TENANT_ADMIN]
    assert not PLATFORM_PERMISSIONS & GRANTS[Role.TENANT_ADMIN]


def test_actor_shape_is_enforced() -> None:
    with pytest.raises(ValueError, match="operators"):
        Actor(ActorKind.CREDENTIAL, Role.OPERATOR, TENANTS[0])
    with pytest.raises(ValueError, match="operators"):
        Actor(ActorKind.CREDENTIAL, Role.VIEWER, None)


@given(actors(), roles, tenant_ids, st.integers(1, 200))
def test_minting_never_escalates(
    actor: Actor, role: Role, tenant: uuid.UUID | None, days: int
) -> None:
    """Privilege escalation: no credential above the minter's role, outside its tenant, or
    outliving it."""
    expires = NOW + timedelta(days=days)
    if not may_mint(actor, role, tenant, expires):
        return
    if actor.role is Role.OPERATOR:
        assert (role is Role.OPERATOR) == (tenant is None)
        return
    assert actor.role is Role.TENANT_ADMIN
    assert role is not Role.OPERATOR
    assert tenant == actor.tenant_id
    assert actor.expires_at is None or expires <= actor.expires_at


def test_specific_escalations_are_refused() -> None:
    admin = Actor(ActorKind.CREDENTIAL, Role.TENANT_ADMIN, TENANTS[0], expires_at=NOW)
    assert not may_mint(admin, Role.OPERATOR, None, NOW)
    assert not may_mint(admin, Role.TENANT_ADMIN, TENANTS[1], NOW)
    assert not may_mint(admin, Role.VIEWER, TENANTS[0], NOW + timedelta(seconds=1))
    assert may_mint(admin, Role.VIEWER, TENANTS[0], NOW)
    viewer = Actor(ActorKind.CREDENTIAL, Role.VIEWER, TENANTS[0])
    assert not may_mint(viewer, Role.VIEWER, TENANTS[0], NOW)


tiers = st.sampled_from(list(PrivacyTier))
regions = st.lists(st.sampled_from(["eu", "us", "ap"]), unique=True, max_size=3).map(tuple)


@given(tiers, st.one_of(st.none(), tiers), regions, st.one_of(st.none(), regions))
def test_tenant_admins_can_only_tighten_privacy_and_residency(
    floor: PrivacyTier,
    new_floor: PrivacyTier | None,
    current: tuple[str, ...],
    new: tuple[str, ...] | None,
) -> None:
    permission = policy_change_permission(
        current_floor=floor, new_floor=new_floor, current_regions=current, new_regions=new
    )
    lowers_floor = new_floor is not None and list(PrivacyTier).index(new_floor) < list(
        PrivacyTier
    ).index(floor)
    widens = new is not None and bool(current) and (not new or not set(new) <= set(current))
    if lowers_floor or widens:
        assert permission is Permission.TENANT_POLICY_RELAX
    else:
        assert permission is Permission.TENANT_POLICY_TIGHTEN


# Audit chain -----------------------------------------------------------------------------------
def _chain(count: int, anchor: bytes = b"\0" * 32) -> list[AuditRecord]:
    records, previous = [], anchor
    for seq in range(1, count + 1):
        draft = AuditRecord(
            seq, 1_000_000 * seq, "credential", uuid.uuid4(), "tenant_admin", TENANTS[0],
            "key.revoke", "key", str(uuid.uuid4()), "ok", '{"a": 1}', previous, b"",
        )  # fmt: skip
        digest = hashlib.sha256(previous + canonical(draft).encode()).digest()
        records.append(replace(draft, hash=digest))
        previous = digest
    return records


def test_an_intact_chain_verifies() -> None:
    assert verify_chain(1, b"\0" * 32, _chain(20)) is None
    assert verify_chain(1, b"\0" * 32, []) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("action", "key.create"),
        ("outcome", "denied"),
        ("details_text", '{"a": 2}'),
        ("tenant_id", TENANTS[1]),
        ("actor_role", "operator"),
        ("at_micros", 1),
    ],
)
def test_editing_any_field_breaks_the_chain_at_that_record(field: str, value: Any) -> None:
    records = _chain(10)
    records[4] = replace(records[4], **{field: value})
    assert verify_chain(1, b"\0" * 32, records) == 5


def test_deletion_insertion_reordering_and_a_wrong_anchor_are_detected() -> None:
    records = _chain(10)
    assert verify_chain(1, b"\0" * 32, records[:3] + records[4:]) == 4  # deleted
    assert verify_chain(1, b"\0" * 32, [records[1], records[0], *records[2:]]) == 1
    assert verify_chain(1, b"\1" * 32, records) == 1  # truncated head without moving the anchor
    # Re-hashing an edited record does not help: the next record's prev_hash no longer matches.
    edited = replace(records[2], action="key.create")
    rehashed = replace(
        edited, hash=hashlib.sha256(edited.prev_hash + canonical(edited).encode()).digest()
    )
    assert verify_chain(1, b"\0" * 32, [*records[:2], rehashed, *records[3:]]) == 4


def test_audit_details_are_bounded_and_content_free() -> None:
    assert clean_details({"limit_usd": "1.5", "models": ["a", "b"]}) == {
        "limit_usd": "1.5",
        "models": ["a", "b"],
    }
    with pytest.raises(ValueError, match=r".+"):
        clean_details({"Bad Key": 1})
    with pytest.raises(ValueError, match=r".+"):
        clean_details({"nested": {"prompt": "x"}})
    with pytest.raises(ValueError, match=r".+"):
        clean_details({"text": "x" * 10_000})


# Invalidation bus -----------------------------------------------------------------------------
class _PubSub:
    def __init__(self, broker: _Broker) -> None:
        self._broker = broker
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def subscribe(self, *channels: str) -> None:
        if self._broker.down:
            raise ConnectionError("down")
        self._broker.subscribers.append(self)

    async def get_message(
        self, *, ignore_subscribe_messages: bool, timeout: float | None
    ) -> dict[str, Any] | None:
        if self._broker.down:
            raise ConnectionError("down")
        try:
            return await asyncio.wait_for(self.queue.get(), timeout=0.01)
        except TimeoutError:
            return None

    async def ping(self) -> None:
        if self._broker.down:
            raise ConnectionError("down")
        if not self._broker.silent:
            self.queue.put_nowait({"type": "pong", "data": b""})

    async def aclose(self) -> None:
        if self in self._broker.subscribers:
            self._broker.subscribers.remove(self)


class _Broker:
    def __init__(self) -> None:
        self.subscribers: list[_PubSub] = []
        self.down = False
        self.silent = False  # half-open: no errors, no deliveries

    async def publish(self, channel: str, message: str) -> int:
        if self.down:
            raise ConnectionError("down")
        if self.silent:
            return 0
        for subscriber in self.subscribers:
            subscriber.queue.put_nowait({"type": "message", "data": message})
        return len(self.subscribers)

    def pubsub(self) -> _PubSub:
        return _PubSub(self)


class _Recorder:
    def __init__(self) -> None:
        self.events: list[Event] = []
        self.resets = 0

    def apply(self, event: Event) -> None:
        self.events.append(event)

    def reset(self) -> None:
        self.resets += 1


async def _until(condition: Any, seconds: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


def test_event_round_trip_and_malformed_messages() -> None:
    event = Event(Kind.KEY, uuid.uuid4())
    assert Event.decode(event.encode()) == event
    assert Event.decode(Event(Kind.DEPLOYMENT).encode()) == Event(Kind.DEPLOYMENT)
    with pytest.raises(ValueError, match=r".+"):
        Event.decode('{"kind": "nope", "id": null}')


async def test_revocation_reaches_every_replica_and_outages_bypass_caches() -> None:
    broker = _Broker()
    one, two = _Recorder(), _Recorder()
    bus_one = InvalidationBus(
        broker, replicas=2, apply=one.apply, reset=one.reset, retry_seconds=0.01
    )  # type: ignore[arg-type]
    bus_two = InvalidationBus(
        broker, replicas=2, apply=two.apply, reset=two.reset, retry_seconds=0.01
    )  # type: ignore[arg-type]
    assert not bus_one.fresh  # not subscribed yet: caches must not be trusted
    bus_one.start()
    bus_two.start()
    try:
        await _until(lambda: bus_one.fresh and bus_two.fresh)
        assert (one.resets, two.resets) >= (1, 1)  # cleared on connect
        revoked = Event(Kind.KEY, uuid.uuid4())
        assert await bus_one.publish(revoked)
        await _until(lambda: revoked in two.events)
        assert revoked in one.events  # applied locally at once too
        broker.down = True
        await _until(lambda: not bus_two.fresh)  # subscription lost: bypass caches
        assert not await bus_one.publish(Event(Kind.TENANT, TENANTS[0]))
        resets = two.resets
        broker.down = False
        await _until(lambda: bus_two.fresh)
        assert two.resets > resets  # anything missed while down is flushed on reconnect
    finally:
        await bus_one.stop()
        await bus_two.stop()
    assert not bus_one.fresh


async def test_without_valkey_caches_are_trusted_only_for_a_single_replica() -> None:
    recorder = _Recorder()
    alone = InvalidationBus(None, replicas=1, apply=recorder.apply, reset=recorder.reset)
    shared = InvalidationBus(None, replicas=3, apply=recorder.apply, reset=recorder.reset)
    assert alone.fresh
    assert not shared.fresh
    assert await alone.publish(Event(Kind.TENANT, TENANTS[0]))
    assert not await shared.publish(Event(Kind.TENANT, TENANTS[0]))


async def test_a_malformed_message_clears_caches_instead_of_being_ignored() -> None:
    broker = _Broker()
    recorder = _Recorder()
    bus = InvalidationBus(broker, replicas=2, apply=recorder.apply, reset=recorder.reset)  # type: ignore[arg-type]
    bus.start()
    try:
        await _until(lambda: bus.fresh)
        before = recorder.resets
        await broker.publish("nexus:invalidate", "not json")
        await _until(lambda: recorder.resets > before)
    finally:
        await bus.stop()


# Configuration view ---------------------------------------------------------------------------
def test_configuration_view_never_reveals_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [n for n in os.environ if n.upper().startswith("NEXUS_")]:
        monkeypatch.delenv(name)
    secret = "s3cret-" + "x" * 40
    settings = Settings(
        env="test",
        admin_token=secret,
        database_url=f"postgresql://u:{secret}@h/db",
        admin_database_url=f"postgresql://a:{secret}@h/db",
    )
    view = describe(settings)
    text = repr(view)
    assert secret not in text
    assert hashlib.sha256(secret.encode()).hexdigest() not in text
    assert view["settings"]["admin_token"] == "configured"  # type: ignore[index]  # noqa: S105
    assert view["settings"]["redis_url"] is None  # type: ignore[index]
    other = describe(Settings(env="test", admin_token="t" * 40))
    assert other["fingerprint"] == view["fingerprint"]  # secrets do not move the fingerprint
    assert describe(Settings(env="test", gateway_port=9999))["fingerprint"] != view["fingerprint"]


async def test_a_silent_half_open_subscription_is_detected_and_caches_bypassed() -> None:
    broker = _Broker()
    recorder = _Recorder()
    bus = InvalidationBus(
        broker,  # type: ignore[arg-type]
        replicas=2,
        apply=recorder.apply,
        reset=recorder.reset,
        retry_seconds=0.01,
        ping_seconds=0.02,
    )
    bus.start()
    try:
        await _until(lambda: bus.fresh)
        await asyncio.sleep(0.1)
        assert bus.fresh  # pongs keep a healthy connection fresh
        broker.silent = True
        await _until(lambda: not bus.fresh)
        broker.silent = False
        await _until(lambda: bus.fresh)
    finally:
        await bus.stop()


async def test_the_control_epoch_backstop_resets_caches_once_per_move_and_survives_errors() -> None:
    recorder = _Recorder()
    values: list[object] = [5, 5, 6, RuntimeError("down"), 6, 9]

    async def epoch() -> int:
        value = values.pop(0) if values else 9
        if isinstance(value, Exception):
            raise value
        return int(value)  # type: ignore[call-overload]

    bus = InvalidationBus(
        None, replicas=2, apply=recorder.apply, reset=recorder.reset, epoch=epoch,
        epoch_seconds=0.01,
    )  # fmt: skip
    assert not await bus.check_epoch()  # first read only records
    assert not await bus.check_epoch()
    assert await bus.check_epoch()  # 5 -> 6
    assert recorder.resets == 1
    with pytest.raises(RuntimeError):
        await bus.check_epoch()
    bus.start()  # the poller logs the failure and keeps going
    try:
        await _until(lambda: recorder.resets >= 2)  # 6 -> 9
    finally:
        await bus.stop()
