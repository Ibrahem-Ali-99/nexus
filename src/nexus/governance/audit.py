"""Content-free, hash-chained admin audit trail (SECURITY section 8, ADR-023).

Rows are appended only by the ``nexus.audit_append`` database function, inside the same
transaction as the change they describe (so a change and its record commit together). Each row
stores ``hash = SHA-256(prev_hash || canonical text)``; :func:`verify_chain` recomputes the
chain independently of the database functions. ``details`` holds identifiers, field names and
non-secret settings only: :func:`clean_details` refuses anything else, so content, keys and
tokens cannot reach the log by accident.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from nexus.governance.rbac import Actor

_KEY = re.compile(r"^[a-z_]{1,40}$")
_MAX_TEXT = 200
_MAX_LIST = 64
SEPARATOR = "\x1f"

Scalar = str | int | bool | None


class AuditDetailsError(ValueError):
    """Details that could carry content or secrets: a programming error, never user input."""


def clean_details(details: Mapping[str, Any]) -> dict[str, Any]:
    """Allow-list: short snake_case keys; values are bounded strings, integers, booleans, null,
    or short lists of those. Floats and nested objects are refused."""
    cleaned: dict[str, Any] = {}
    for key, value in details.items():
        if not _KEY.fullmatch(key):
            raise AuditDetailsError(key)
        if isinstance(value, list):
            if len(value) > _MAX_LIST:
                raise AuditDetailsError(key)
            cleaned[key] = [_scalar(key, v) for v in value]
        else:
            cleaned[key] = _scalar(key, value)
    return cleaned


def _scalar(key: str, value: object) -> Scalar:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str) and len(value) <= _MAX_TEXT:
        return value
    raise AuditDetailsError(key)


@dataclass(frozen=True)
class AuditRecord:
    seq: int
    at_micros: int
    actor_kind: str
    actor_id: uuid.UUID | None
    actor_role: str | None
    tenant_id: uuid.UUID | None
    action: str
    target_type: str | None
    target_id: str | None
    outcome: str
    details_text: str  # the database's own rendering of the jsonb value
    prev_hash: bytes
    hash: bytes


def canonical(record: AuditRecord) -> str:
    """Must match ``nexus.audit_canonical`` (migration 0006)."""
    return SEPARATOR.join(
        [
            str(record.seq),
            str(record.at_micros),
            record.actor_kind,
            "" if record.actor_id is None else str(record.actor_id),
            record.actor_role or "",
            "" if record.tenant_id is None else str(record.tenant_id),
            record.action,
            record.target_type or "",
            record.target_id or "",
            record.outcome,
            record.details_text,
        ]
    )


def verify_chain(first_seq: int, anchor_hash: bytes, records: Iterable[AuditRecord]) -> int | None:
    """Returns the sequence number of the first record that breaks the chain (edited, deleted,
    reordered or inserted), or None if the whole chain verifies."""
    expected_seq, previous = first_seq, anchor_hash
    for record in records:
        if record.seq != expected_seq:  # a row was deleted, inserted or reordered
            return expected_seq
        if record.prev_hash != previous:
            return record.seq
        digest = hashlib.sha256(previous + canonical(record).encode("utf-8")).digest()
        if digest != record.hash:
            return record.seq
        expected_seq, previous = expected_seq + 1, record.hash
    return None


class Connection(Protocol):
    async def fetchval(self, query: str, *args: object) -> Any: ...  # noqa: ANN401

    async def fetch(self, query: str, *args: object) -> Sequence[Any]: ...


async def append(
    connection: Connection,
    actor: Actor | None,
    *,
    action: str,
    tenant_id: uuid.UUID | None,
    outcome: str = "ok",
    target_type: str | None = None,
    target_id: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> int:
    """Append one record in the caller's transaction; returns its sequence number."""
    payload = json.dumps(clean_details(details or {}), sort_keys=True)
    seq: int = await connection.fetchval(
        "SELECT nexus.audit_append($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)",
        actor.kind.value if actor is not None else "anonymous",
        actor.credential_id if actor is not None else None,
        actor.role.value if actor is not None else None,
        tenant_id,
        action,
        target_type,
        target_id,
        outcome,
        payload,
    )
    return seq


SELECT_RECORDS = (
    "SELECT seq, (extract(epoch FROM at) * 1000000)::bigint AS at_micros, actor_kind, "
    "actor_id, actor_role, tenant_id, action, target_type, target_id, outcome, "
    "details::text AS details_text, prev_hash, hash FROM nexus.audit_log"
)


def record_of(row: Any) -> AuditRecord:  # noqa: ANN401 (an asyncpg.Record or a mapping)
    return AuditRecord(
        seq=row["seq"],
        at_micros=row["at_micros"],
        actor_kind=row["actor_kind"],
        actor_id=row["actor_id"],
        actor_role=row["actor_role"],
        tenant_id=row["tenant_id"],
        action=row["action"],
        target_type=row["target_type"],
        target_id=row["target_id"],
        outcome=row["outcome"],
        details_text=row["details_text"],
        prev_hash=bytes(row["prev_hash"]),
        hash=bytes(row["hash"]),
    )


def as_view(record: AuditRecord) -> dict[str, Any]:
    """The admin API's view of a record (hashes as hex so clients can verify too)."""
    return {
        "seq": record.seq,
        "at": datetime.fromtimestamp(record.at_micros / 1_000_000, tz=UTC).isoformat(),
        "actor_kind": record.actor_kind,
        "actor_id": None if record.actor_id is None else str(record.actor_id),
        "actor_role": record.actor_role,
        "tenant_id": None if record.tenant_id is None else str(record.tenant_id),
        "action": record.action,
        "target_type": record.target_type,
        "target_id": record.target_id,
        "outcome": record.outcome,
        "details": json.loads(record.details_text),
        "prev_hash": record.prev_hash.hex(),
        "hash": record.hash.hex(),
    }
