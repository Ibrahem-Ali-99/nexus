"""Generate a labelled, reproducible synthetic traffic history for the demo tenant.

The live demo seed (scripts/seed_demo.py) sends real requests through the gateway, so all of its
traffic lands on one day. This script spreads a history over the previous days by resampling the
demo tenant's own recorded requests and routing decisions (real shapes produced by the router:
candidates, exclusions, attempts, fallbacks), re-stamped across days with a weekly rhythm, a
growth trend, an incident day and jitter on latency and tokens.

Safeguards are not bypassed:

* it refuses any tenant whose name is not synthetic ("demo" or "demo-..."), checked under RLS;
* it writes as the serving role (``nexus_app``) inside the tenant's RLS transaction, through the
  ledger's own INSERT statements, so isolation and grants apply exactly as for live traffic;
* spend in the current budget period goes through the real budget ledger (reserve, then settle
  at the row's cost), so the budget's spent total equals the usage report and a hard limit still
  refuses: a row the budget refuses is not written. Earlier periods had no budget, as before;
* shadow results are not copied (they would be evidence no shadow policy recorded);
* every row is labelled ``trace_id = 'synthetic-history'`` and ids are UUIDv5 from (tenant, day,
  index), so re-running inserts nothing twice (ON CONFLICT DO NOTHING, existing ids skipped).

None of this is measured data. It exists so the console's charts have days to show.

Usage: NEXUS_DATABASE_URL=... python scripts/seed_history.py --tenant <uuid> [--days 27]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sys
import uuid
import zlib
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg

from nexus.metering.budget import BudgetLedger, ReserveStatus, period_of
from nexus.metering.ledger import INSERT_DECISION, INSERT_REQUEST
from nexus.store.db import Database

LABEL = "synthetic-history"
NAMESPACE = uuid.UUID("6f1f3c52-2f4e-4f39-9a34-2a9c1d7f0b11")
WEEKDAY = (1.0, 1.08, 1.12, 1.05, 0.94, 0.52, 0.46)  # Monday first
BASE_PER_DAY = 240
INCIDENT_DAYS_AGO = 9  # an upstream incident: more errors and fallbacks, slower successes


@dataclass(frozen=True)
class Template:
    row: dict[str, Any]
    kind: str  # "ok", "fallback" or "error"
    model: str


def is_synthetic(name: str) -> bool:
    n = name.lower()
    return n == "demo" or n.startswith("demo-")


async def templates(db: Database, tenant: uuid.UUID) -> list[Template]:
    async with db.tenant_transaction(tenant) as conn:
        rows = await conn.fetch(
            "SELECT r.*, d.strategy, d.policy_version, d.chosen, d.reason_code, "
            "d.classification_inputs::text AS ci, d.top_candidates::text AS tc, d.route, "
            "d.route_version, d.candidates::text AS cand, d.inputs::text AS inp, "
            "d.attempts::text AS att, d.shadow::text AS sh "
            "FROM nexus.request_log AS r JOIN nexus.routing_decision AS d "
            "ON d.request_id = r.id AND d.tenant_id = r.tenant_id "
            "WHERE r.tenant_id = $1 AND r.trace_id IS DISTINCT FROM $2 "
            "ORDER BY r.ts LIMIT 5000",
            tenant,
            LABEL,
        )
    out = []
    for r in rows:
        attempts = json.loads(r["att"] or "[]")
        kind = "error" if r["status"] != "ok" else "fallback" if len(attempts) > 1 else "ok"
        out.append(Template(dict(r), kind, r["chosen"] or r["model_alias"]))
    return out


def day_volume(day: date, index_from_end: int, rng: random.Random) -> int:
    growth = 1 + 0.014 * (30 - index_from_end)
    return max(5, round(BASE_PER_DAY * WEEKDAY[day.weekday()] * growth * rng.uniform(0.88, 1.12)))


def pick(
    rng: random.Random, pool: dict[str, list[Template]], incident: bool, day_index: int
) -> Template:
    mix = {"ok": 0.9, "fallback": 0.04, "error": 0.06}
    if incident:
        mix = {"ok": 0.68, "fallback": 0.16, "error": 0.16}
    kinds = [k for k in mix if pool.get(k)]
    kind = rng.choices(kinds, [mix[k] for k in kinds])[0]
    candidates = pool[kind]
    # Model mix drifts slowly over the period (each model's weight follows its own cycle).
    weights = [
        1.0 + 0.6 * math.sin(day_index / 6 + (zlib.crc32(t.model.encode()) % 7)) for t in candidates
    ]
    return rng.choices(candidates, weights)[0]


def stamp(day: date, rng: random.Random) -> datetime:
    hour = min(max(rng.gauss(rng.choice((10.5, 15.0)), 2.6), 0), 23.99)
    seconds = int(hour * 3600)
    return datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(seconds=seconds)


async def backfill(db: Database, tenant: uuid.UUID, *, days: int, seed: int) -> dict[str, Any]:
    if os.environ.get("NEXUS_ENV", "").lower() == "production":
        msg = "refusing: NEXUS_ENV is production; synthetic history is for demo databases only"
        raise SystemExit(msg)
    async with db.tenant_transaction(tenant) as conn:
        name = await conn.fetchval("SELECT name FROM nexus.tenant WHERE id = $1", tenant)
    if name is None or not is_synthetic(str(name)):
        msg = f"refusing: tenant {tenant} is not a synthetic demo tenant"
        raise SystemExit(msg)
    found = await templates(db, tenant)
    if not found:
        msg = "no recorded traffic to resample: run scripts/seed_demo.py first"
        raise SystemExit(msg)
    pool: dict[str, list[Template]] = {}
    for t in found:
        pool.setdefault(t.kind, []).append(t)
    ledger = BudgetLedger(db, lease_seconds=60)
    today = datetime.now(UTC).date()
    current = period_of(datetime.now(UTC))
    written = Counter[str]()
    for back in range(days, 0, -1):
        day = today - timedelta(days=back)
        rng = random.Random(f"{seed}:{tenant}:{day.isoformat()}")  # noqa: S311 (reproducible synthetic data)
        incident = back == INCIDENT_DAYS_AGO
        for n in range(day_volume(day, back, rng)):
            t = pick(rng, pool, incident, days - back)
            request_id = uuid.uuid5(NAMESPACE, f"{tenant}:{day.isoformat()}:{n}")
            ts = stamp(day, rng)
            r = t.row
            ratio = rng.uniform(0.55, 1.6)
            slow = 1.7 if incident and t.kind == "ok" else 1.0
            latency = float(r["latency_ms"]) * math.exp(rng.gauss(0, 0.2)) * slow
            scale = latency / float(r["latency_ms"] or 1)  # ttft and upstream time move with it
            ttft = None if r["ttft_ms"] is None else float(r["ttft_ms"]) * scale
            upstream = None if r["upstream_ms"] is None else float(r["upstream_ms"]) * scale
            cost = (Decimal(r["cost_usd"]) * Decimal(str(round(ratio, 4)))).quantize(
                Decimal("1e-9")
            )
            async with db.tenant_transaction(tenant) as conn:
                if await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM nexus.request_log "
                    "WHERE id = $1 AND tenant_id = $2)",
                    request_id,
                    tenant,
                ):
                    written["existing"] += 1
                    continue
                # A reservation without its row means an earlier run stopped in between (the
                # gateway has the same window): do not charge twice, only write the row. An
                # unsettled lease is settled by the ledger's sweeper at its amount, the cost.
                charged = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM nexus.budget_reservation "
                    "WHERE tenant_id = $1 AND request_id = $2)",
                    tenant,
                    request_id,
                )
            in_period = period_of(ts) == current
            if cost > 0 and r["deployment_id"] is not None and in_period and not charged:
                reservation = await ledger.reserve(
                    tenant, request_id, 1, r["deployment_id"], cost,
                    project_id=r["project_id"], api_key_id=r["api_key_id"],
                )  # fmt: skip
                if reservation.status is ReserveStatus.EXCEEDED:
                    written["refused_by_budget"] += 1
                    continue
                await ledger.settle(reservation, cost)
            async with db.tenant_transaction(tenant) as conn:
                await conn.execute(
                    INSERT_REQUEST,
                    request_id, ts, tenant, r["project_id"], r["api_key_id"], r["model_alias"],
                    r["deployment_id"], r["stream"], r["status"], r["http_status"], r["error_code"],
                    round(r["in_tokens"] * ratio), round(r["out_tokens"] * ratio),
                    None if r["reasoning_tokens"] is None else round(r["reasoning_tokens"] * ratio),
                    r["usage_estimated"], cost,
                    ttft, latency, upstream,
                    LABEL,
                )  # fmt: skip
                await conn.execute(
                    INSERT_DECISION,
                    request_id, ts, tenant, r["strategy"], r["policy_version"], r["chosen"],
                    r["reason_code"], r["ci"], r["tc"], r["route"], r["route_version"], r["cand"],
                    r["inp"], r["att"], None,
                )  # fmt: skip
                # Shadow results are left out: copied, they would count as shadow evidence that
                # no shadow policy leased or recorded (migrations 0008 and 0009).
            written[t.kind] += 1
    return {"tenant_id": str(tenant), "days": days, "seed": seed, "label": LABEL} | dict(written)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", type=uuid.UUID, required=True)
    parser.add_argument("--days", type=int, default=27, help="days before today (1-30)")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    if not 1 <= args.days <= 30:  # request_log partitions start one month back
        print("--days must be 1-30", file=sys.stderr)
        return 2
    dsn = os.environ.get("NEXUS_DATABASE_URL")
    if not dsn:
        print("NEXUS_DATABASE_URL (the serving role) is required", file=sys.stderr)
        return 2
    db = await Database.connect(dsn, min_size=1, max_size=4)
    try:
        summary = await backfill(db, args.tenant, days=args.days, seed=args.seed)
    except asyncpg.PostgresError as error:
        print(f"history not written: {error}", file=sys.stderr)
        return 1
    finally:
        await db.close()
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
