"""Partition maintenance and retention (run as the schema owner, e.g. daily from cron).

Usage: ``uv run python -m nexus.store.maintain [--months-ahead 12] [--retention-months 13]``

Also applies per-tenant usage retention, purges tenants deleted past their grace period and
admin audit records past retention (migration 0006, ADR-023).

Creates the monthly partitions of ``request_log`` and ``routing_decision`` ahead of time and drops
whole partitions older than the retention window (``nexus.maintain_partitions``, migration 0002).
Defaults come from ``NEXUS_PARTITION_MONTHS_AHEAD`` and ``NEXUS_USAGE_RETENTION_MONTHS``. The
13-month usage retention is a TARGET default pending the owner's decision (U-18).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import asyncpg

from nexus.config import Settings

log = logging.getLogger("nexus.store.maintain")


async def maintain(
    owner_dsn: str,
    *,
    months_ahead: int,
    retention_months: int,
    reservation_retention_days: int = 90,
    tenant_purge_grace_days: int = 30,
    audit_retention_days: int = 400,
) -> list[tuple[str, str]]:
    connection = await asyncpg.connect(owner_dsn)
    try:
        rows = await connection.fetch(
            "SELECT action, partition_name FROM nexus.maintain_partitions($1, $2)",
            months_ahead,
            retention_months,
        )
        actions = [(row["action"], row["partition_name"]) for row in rows]
        # Settled budget reservations past retention, in batches (migration 0005).
        while removed := await connection.fetchval(
            "SELECT nexus.purge_settled_reservations($1, 10000)", reservation_retention_days
        ):
            actions.append(("purged_reservations", str(removed)))
        # Per-tenant usage retention shorter than the partition window (migration 0006).
        while removed := await connection.fetchval("SELECT nexus.apply_tenant_retention(10000)"):
            actions.append(("tenant_retention_rows", str(removed)))
        # Tenants deleted more than the grace period ago lose their data (tombstone stays).
        for row in await connection.fetch(
            "SELECT tenant_id FROM nexus.purge_deleted_tenants($1)", tenant_purge_grace_days
        ):
            actions.append(("purged_tenant", str(row["tenant_id"])))
        # Audit records past retention; the chain anchor moves with them (minimum 365 days).
        if removed := await connection.fetchval(
            "SELECT nexus.purge_audit($1)", audit_retention_days
        ):
            actions.append(("purged_audit_records", str(removed)))
    finally:
        await connection.close()
    return actions


def main(argv: list[str] | None = None) -> int:
    settings = Settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--months-ahead", type=int, default=settings.partition_months_ahead)
    parser.add_argument("--retention-months", type=int, default=settings.usage_retention_months)
    parser.add_argument(
        "--reservation-retention-days",
        type=int,
        default=settings.reservation_retention_days,
        help="keep settled budget reservations this many days after their period (min 35)",
    )
    parser.add_argument(
        "--tenant-purge-grace-days",
        type=int,
        default=settings.tenant_purge_grace_days,
        help="purge a deleted tenant's data this many days after deletion (min 1)",
    )
    parser.add_argument(
        "--audit-retention-days",
        type=int,
        default=settings.audit_retention_days,
        help="keep admin audit records this many days (min 365)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if settings.owner_database_url is None:
        print("set NEXUS_OWNER_DATABASE_URL", file=sys.stderr)
        return 2
    actions = asyncio.run(
        maintain(
            settings.owner_database_url.get_secret_value(),
            months_ahead=args.months_ahead,
            retention_months=args.retention_months,
            reservation_retention_days=args.reservation_retention_days,
            tenant_purge_grace_days=args.tenant_purge_grace_days,
            audit_retention_days=args.audit_retention_days,
        )
    )
    for action, name in actions:
        log.info("%s %s", action, name)
    print(f"partition maintenance: {len(actions)} change(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
