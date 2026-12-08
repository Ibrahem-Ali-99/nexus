"""Read access to persisted routing decision records (RT-4, M3a), tenant-scoped through RLS.

Records are written asynchronously by the usage ledger, so a decision becomes readable once its
batch is flushed (typically within the ledger's flush interval).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from nexus.store.db import Database, unavailable_as_error

_COLUMNS = (
    "request_id, ts, strategy, policy_version, chosen, reason_code, classification_inputs, "
    "top_candidates, route, route_version, candidates, inputs, attempts, shadow"
)
MAX_PAGE = 200


class DecisionReader:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def get(self, tenant_id: uuid.UUID, request_id: uuid.UUID) -> dict[str, Any] | None:
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM nexus.routing_decision WHERE request_id = $1",  # noqa: S608
                request_id,
            )
        return None if row is None else _record(row)

    async def recent(
        self,
        tenant_id: uuid.UUID,
        *,
        limit: int,
        before: datetime | None,
        before_id: uuid.UUID | None = None,
    ) -> list[dict[str, Any]]:
        """Newest first. Keyset pagination on ``(ts, request_id)``: pass the last record's
        ``ts`` and ``request_id`` to continue without skipping records that share a timestamp."""
        limit = max(1, min(limit, MAX_PAGE))
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM nexus.routing_decision "  # noqa: S608
                "WHERE $1::timestamptz IS NULL "
                "OR ($3::uuid IS NULL AND ts < $1) "
                "OR ($3::uuid IS NOT NULL AND (ts, request_id) < ($1, $3)) "
                "ORDER BY ts DESC, request_id DESC LIMIT $2",
                before,
                limit,
                before_id,
            )
        return [_record(r) for r in rows]


def _record(row: Any) -> dict[str, Any]:  # noqa: ANN401 (asyncpg.Record)
    data = dict(row)
    for key in (
        "classification_inputs",
        "top_candidates",
        "candidates",
        "inputs",
        "attempts",
        "shadow",
    ):
        if isinstance(data[key], str):
            data[key] = json.loads(data[key])
    data["request_id"] = str(data["request_id"])
    data["ts"] = data["ts"].isoformat()
    return data
