"""Usage ledger writer (M1.6): batched, tenant-grouped, never dropped.

Records are queued in memory and flushed in batches, one transaction per tenant so every
insert runs under that tenant's RLS context. When Postgres is unavailable, or the queue is
full, records are spilled to local JSONL files (written atomically) and replayed later with
``ON CONFLICT DO NOTHING``, so replay is idempotent. Records hold metadata only, never
prompt or response content (ADR-012).

A store failure is either transient (database unreachable, missing partition) or permanent
(the database rejects a row's data). Transient failures keep records spilled for replay. A
permanent failure retries the batch row by row and moves only the rejected rows to a
dead-letter directory, so one bad row can neither lose a tenant's batch nor block replay.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

import asyncpg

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
    classification_inputs, top_candidates, route, route_version, candidates, inputs, attempts,
    shadow
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb, $10, $11, $12::jsonb, $13::jsonb,
          $14::jsonb, $15::jsonb)
ON CONFLICT DO NOTHING
"""


UPDATE_SHADOW_COUNT = """
UPDATE nexus.shadow_policy SET decisions_recorded = decisions_recorded + $2 WHERE name = $1
"""


@dataclass(frozen=True)
class DecisionRecord:
    strategy: str
    policy_version: str
    chosen: str | None
    reason_code: str
    classification_inputs: dict[str, str]
    top_candidates: list[dict[str, str]]
    # M3a: the route used (None for a concrete alias), every considered candidate with its
    # status ("eligible" or the first violated constraint) and the content-free selection
    # inputs, so the decision can be audited and replayed offline. Defaults keep spill files
    # written before M3a readable.
    route: str | None = None
    route_version: int | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    inputs: dict[str, Any] = field(default_factory=dict)
    # M4: every upstream attempt in order ({"model", "outcome", optional "status"}); appended
    # while the request runs, so it is complete when the record is written at the end.
    attempts: list[dict[str, Any]] = field(default_factory=list)
    # M7: the shadow policy's decision for a sampled request (never served), else None.
    shadow: dict[str, Any] | None = None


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
            d.route,
            d.route_version,
            json.dumps(d.candidates, sort_keys=True),
            json.dumps(d.inputs, sort_keys=True),
            json.dumps(d.attempts, sort_keys=True),
            None if d.shadow is None else json.dumps(d.shadow, sort_keys=True),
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


class RecordRejectedError(Exception):
    """The store permanently refused the records' data; retrying them cannot succeed."""


class LedgerStore(Protocol):
    """Writes one tenant's records in one RLS-scoped transaction.

    Raises ``RecordRejectedError`` when the data itself is refused; any other exception is
    treated as transient.
    """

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
        on_dead_letter: Callable[[int], None] | None = None,
        on_lost: Callable[[int], None] | None = None,
        replay_interval: float = 30.0,
        retention_cutoff: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._spill = spill
        self._batch_size = batch_size
        self._flush_interval = flush_interval
        self._queue: asyncio.Queue[UsageRecord] = asyncio.Queue(maxsize=max_queue)
        self._on_spill = on_spill
        self._on_dead_letter = on_dead_letter
        self._on_lost = on_lost
        self._dead_letter = SpillFiles(spill.directory / "dead-letter")
        # Rows older than the retention window have no partition and must not be kept
        # retrying; they are dead-lettered (kept on disk, counted), never silently dropped.
        self._retention_cutoff = retention_cutoff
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
        try:
            if self._task is not None:
                await self._task
        finally:
            self._task = None
            await self._flush(self._drain(self._queue.qsize()))

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_replay = loop.time()
        while not self._stopping.is_set():
            try:
                if loop.time() >= next_replay:
                    next_replay = loop.time() + self._replay_interval
                    await self.replay()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stopping.wait(), self._flush_interval)
                while self._queue.qsize():
                    await self._flush(self._drain(self._batch_size))
            except Exception:  # a defect must not stop billing: log it and keep writing
                log.exception("usage ledger writer iteration failed")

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

    async def _write_or_spill(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> None:
        pending = await self._write(tenant_id, records)
        if pending:
            self._spill_records(pending)

    async def _write(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> list[UsageRecord]:
        """Write ``records``; return those still unwritten because the store is unavailable.

        Rejected rows are dead-lettered, not returned. Rows written before a transient failure
        may be returned too; replaying them is harmless (``ON CONFLICT DO NOTHING``).
        """
        if self._retention_cutoff is not None:
            cutoff = self._retention_cutoff()
            expired = [r for r in records if r.ts < cutoff]
            if expired:
                for record in expired:
                    self._dead_letter_record(record, RecordRejectedError("past_retention"))
                records = [r for r in records if r.ts >= cutoff]
                if not records:
                    return []
        try:
            await self._store.write(tenant_id, records)
        except RecordRejectedError:
            pass  # isolate the bad rows below
        except Exception as error:  # transient: keep everything for replay
            log.warning(
                "usage ledger write deferred (%s); %d records pending",
                type(error).__name__,
                len(records),
            )
            return records
        else:
            return []
        for index, record in enumerate(records):
            try:
                await self._store.write(tenant_id, [record])
            except RecordRejectedError as error:
                self._dead_letter_record(record, error)
            except Exception as error:
                log.warning("usage ledger write deferred (%s)", type(error).__name__)
                return records[index:]
        return []

    def _dead_letter_record(self, record: UsageRecord, error: RecordRejectedError) -> None:
        log.error(
            "usage record rejected by the store; dead-lettered",
            extra={"nexus": {"request_id": str(record.id), "error": str(error)}},
        )
        self._persist(self._dead_letter, [record], self._on_dead_letter)

    def _spill_records(self, records: list[UsageRecord]) -> None:
        self._persist(self._spill, records, self._on_spill)

    def _persist(
        self,
        files: SpillFiles,
        records: list[UsageRecord],
        counter: Callable[[int], None] | None,
    ) -> None:
        try:
            files.write(records)
        except (OSError, ValueError) as error:
            # Never raise into the request path or kill the writer; make the loss loud.
            log.critical(
                "usage records could not be written to %s and are lost",
                files.directory,
                extra={"nexus": {"records": len(records), "error": type(error).__name__}},
            )
            if self._on_lost is not None:
                self._on_lost(len(records))
            return
        if counter is not None:
            counter(len(records))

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
            pending = False
            for tenant_id, tenant_records in by_tenant.items():
                if await self._write(tenant_id, tenant_records):
                    pending = True
                    break
            if pending:
                continue  # keep the file; later files may still succeed (e.g. other months)
            try:
                path.unlink()
            except OSError:  # rows are written; a leftover file only replays as no-ops
                log.exception("replayed spill file %s could not be removed", path.name)
            replayed += len(records)
        return replayed


class PostgresLedgerStore:
    def __init__(
        self, transaction: Callable[[uuid.UUID], contextlib.AbstractAsyncContextManager[Any]]
    ) -> None:
        self._transaction = transaction

    async def write(self, tenant_id: uuid.UUID, records: list[UsageRecord]) -> None:
        try:
            async with self._transaction(tenant_id) as connection:
                await connection.executemany(INSERT_REQUEST, [r.request_row() for r in records])
                decisions = [row for r in records if (row := r.decision_row()) is not None]
                if decisions:
                    await connection.executemany(INSERT_DECISION, decisions)
                shadows = Counter(
                    r.decision.shadow["name"]
                    for r in records
                    if r.decision is not None and r.decision.shadow is not None
                )
                for name, count in sorted(shadows.items()):
                    # The shadow's decision cap (M7). A replayed spill batch may count twice;
                    # that only stops the shadow early. A savepoint keeps a failing counter
                    # from rejecting the batch's request and decision rows.
                    # (The tenant transaction is opened with a raw BEGIN, so the savepoint
                    # is explicit rather than asyncpg's nested transaction().)
                    await connection.execute("SAVEPOINT shadow_count")
                    try:
                        await connection.execute(UPDATE_SHADOW_COUNT, name, count)
                    except asyncpg.PostgresError:
                        await connection.execute("ROLLBACK TO SAVEPOINT shadow_count")
                        log.warning("shadow decision counter not advanced", exc_info=True)
                    else:
                        await connection.execute("RELEASE SAVEPOINT shadow_count")
        except Exception as error:
            if is_permanent(error):
                raise RecordRejectedError(type(error).__name__) from error
            raise


def is_permanent(error: BaseException) -> bool:
    """True when Postgres (or the driver) refused the data itself.

    A row with no matching partition raises a check violation without a constraint name; that
    is an operational gap (the partition job), not bad data, so it stays transient.
    """
    if isinstance(error, (asyncpg.DataError, UnicodeError)):
        return True
    if isinstance(error, asyncpg.IntegrityConstraintViolationError):
        return getattr(error, "constraint_name", None) is not None
    return False


def retention_cutoff(retention_months: int, *, now: datetime | None = None) -> datetime:
    """Start of the oldest retained month: the first day of the current UTC month minus
    ``retention_months`` months (the same rule as ``nexus.maintain_partitions``)."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    months = current.year * 12 + (current.month - 1) - retention_months
    return datetime(months // 12, months % 12 + 1, 1, tzinfo=UTC)
