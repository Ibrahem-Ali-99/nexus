"""Usage ledger writer (M1.6): batched, tenant-grouped, never dropped.

Records are queued in memory and flushed in batches, one transaction per tenant so every
insert runs under that tenant's RLS context. When Postgres is unavailable, or the queue is
full, records are spilled to local JSONL files (written atomically) and replayed later with
``ON CONFLICT DO NOTHING``, so replay is idempotent. Records hold metadata only, never
prompt or response content (ADR-012).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("nexus.metering.ledger")

INSERT_REQUEST = """
INSERT INTO nexus.request_log (
    id, ts, tenant_id, project_id, api_key_id, model_alias, deployment_id, stream, status,
    http_status, error_code, in_tokens, out_tokens, reasoning_tokens, usage_estimated, cost_usd,
    ttft_ms, latency_ms, upstream_ms, trace_id
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19,
          $20)
ON CONFLICT DO NOTHING
"""

INSERT_DECISION = """
INSERT INTO nexus.routing_decision (
    request_id, ts, tenant_id, strategy, policy_version, chosen, reason_code,
    classification_inputs, top_candidates
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb)
ON CONFLICT DO NOTHING
"""


@dataclass(frozen=True)
class DecisionRecord:
    strategy: str
    policy_version: str
    chosen: str | None
    reason_code: str
    classification_inputs: dict[str, str]
    top_candidates: list[dict[str, str]]


@dataclass(frozen=True)
class UsageRecord:
    id: uuid.UUID
    ts: datetime
    tenant_id: uuid.UUID
    project_id: uuid.UUID | None
    api_key_id: uuid.UUID
    model_alias: str
    deployment_id: uuid.UUID | None
    stream: bool
    status: str  # ok | client_error | upstream_error | cancelled | rejected
    http_status: int
    error_code: str | None
    in_tokens: int
    out_tokens: int
    reasoning_tokens: int | None
    usage_estimated: bool
    cost_usd: Decimal
    ttft_ms: float | None
    latency_ms: float
    upstream_ms: float | None
    trace_id: str | None
    decision: DecisionRecord | None = None

    def request_row(self) -> tuple[object, ...]:
        return tuple(getattr(self, f.name) for f in fields(self) if f.name != "decision")

    def decision_row(self) -> tuple[object, ...] | None:
        if self.decision is None:
            return None
        d = self.decision
        return (
            self.id,
            self.ts,
            self.tenant_id,
            d.strategy,
            d.policy_version,
            d.chosen,
            d.reason_code,
            json.dumps(d.classification_inputs, sort_keys=True),
            json.dumps(d.top_candidates, sort_keys=True),
        )


def _to_json(record: UsageRecord) -> str:
    data = asdict(record)
    for key in ("id", "tenant_id", "project_id", "api_key_id", "deployment_id"):
        data[key] = None if data[key] is None else str(data[key])
    data["ts"] = record.ts.isoformat()
    data["cost_usd"] = str(record.cost_usd)
    return json.dumps(data, sort_keys=True)


def _from_json(line: str) -> UsageRecord:
    data: dict[str, Any] = json.loads(line)
    for key in ("id", "tenant_id", "project_id", "api_key_id", "deployment_id"):
        data[key] = None if data[key] is None else uuid.UUID(data[key])
    data["ts"] = datetime.fromisoformat(data["ts"])
    data["cost_usd"] = Decimal(data["cost_usd"])
    decision = data.pop("decision")
    return UsageRecord(**data, decision=None if decision is None else DecisionRecord(**decision))


class LedgerStore(Protocol):
    """Writes one tenant's records in one RLS-scoped transaction."""

    async def write(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> None: ...


class SpillFiles:
    """Append-only spill directory; each spill is one atomically renamed JSONL file."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def write(self, records: Iterable[UsageRecord]) -> Path | None:
        lines = [_to_json(r) for r in records]
        if not lines:
            return None
        self.directory.mkdir(parents=True, exist_ok=True)
        name = f"usage-{datetime.now().strftime('%Y%m%dT%H%M%S%f')}-{uuid.uuid4().hex[:8]}"
        temporary = self.directory / f"{name}.tmp"
        final = self.directory / f"{name}.jsonl"
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(final)
        return final

    def pending(self) -> list[Path]:
        if not self.directory.exists():
            return []
        return sorted(self.directory.glob("usage-*.jsonl"))

    @staticmethod
    def read(path: Path) -> list[UsageRecord]:
        with path.open(encoding="utf-8") as handle:
            return [_from_json(line) for line in handle if line.strip()]


class LedgerWriter:
    """Background writer. ``submit`` never blocks and never drops a record."""

    def __init__(
        self,
        store: LedgerStore,
        spill: SpillFiles,
        *,
        batch_size: int,
        flush_interval: float,
        max_queue: int = 100_000,
        on_spill: Callable[[int], None] | None = None,
        replay_interval: float = 30.0,
    ) -> None:
        self._store = store
        self._spill = spill
        self._batch_size = batch_size
        self._flush_interval = flush_interval
        self._queue: asyncio.Queue[UsageRecord] = asyncio.Queue(maxsize=max_queue)
        self._on_spill = on_spill
        self._replay_interval = replay_interval
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    @property
    def queued(self) -> int:
        return self._queue.qsize()

    def submit(self, record: UsageRecord) -> None:
        try:
            self._queue.put_nowait(record)
        except asyncio.QueueFull:
            self._spill_records([record])

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="nexus-ledger-writer")

    async def stop(self) -> None:
        """Flush everything still queued; anything that cannot be written is spilled."""
        self._stopping.set()
        if self._task is not None:
            await self._task
            self._task = None
        await self._flush(self._drain(self._queue.qsize()))

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_replay = loop.time()
        while not self._stopping.is_set():
            if loop.time() >= next_replay:
                await self.replay()
                next_replay = loop.time() + self._replay_interval
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), self._flush_interval)
            while self._queue.qsize():
                await self._flush(self._drain(self._batch_size))

    def _drain(self, limit: int) -> list[UsageRecord]:
        batch: list[UsageRecord] = []
        while len(batch) < limit:
            try:
                batch.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return batch

    async def _flush(self, batch: list[UsageRecord]) -> None:
        by_tenant: dict[uuid.UUID, list[UsageRecord]] = defaultdict(list)
        for record in batch:
            by_tenant[record.tenant_id].append(record)
        for tenant_id, records in by_tenant.items():
            await self._write_or_spill(tenant_id, records)

    async def _write_or_spill(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> bool:
        try:
            await self._store.write(tenant_id, records)
        except Exception:  # any store failure: keep the records on disk, never drop them
            log.warning("usage ledger write failed; spilling %d records", len(records))
            self._spill_records(records)
            return False
        return True

    def _spill_records(self, records: list[UsageRecord]) -> None:
        self._spill.write(records)
        if self._on_spill is not None:
            self._on_spill(len(records))

    async def replay(self) -> int:
        """Re-insert spilled records; a file is removed only after all its rows are written."""
        replayed = 0
        for path in self._spill.pending():
            try:
                records = self._spill.read(path)
            except (OSError, ValueError, TypeError, KeyError):
                log.exception("unreadable spill file %s left in place", path.name)
                continue
            by_tenant: dict[uuid.UUID, list[UsageRecord]] = defaultdict(list)
            for record in records:
                by_tenant[record.tenant_id].append(record)
            try:
                for tenant_id, tenant_records in by_tenant.items():
                    await self._store.write(tenant_id, tenant_records)
            except Exception:  # store still unavailable: keep the file for the next attempt
                log.warning("usage replay deferred; store unavailable")
                return replayed
            path.unlink()
            replayed += len(records)
        return replayed


class PostgresLedgerStore:
    def __init__(
        self, transaction: Callable[[uuid.UUID], contextlib.AbstractAsyncContextManager[Any]]
    ) -> None:
        self._transaction = transaction

    async def write(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> None:
        async with self._transaction(tenant_id) as connection:
            await connection.executemany(INSERT_REQUEST, [r.request_row() for r in records])
            decisions = [row for r in records if (row := r.decision_row()) is not None]
            if decisions:
                await connection.executemany(INSERT_DECISION, decisions)
