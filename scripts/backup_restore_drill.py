"""Backup and restore drill for the local Compose Postgres (OP-2, M6 follow-up).

Usage::

    uv run --env-file <env> python scripts/backup_restore_drill.py [--container nexus-m1-postgres-1]

Steps, each timed:

1. ``pg_dump -Fc`` of the NEXUS database inside the Postgres container (owner credentials
   from ``NEXUS_OWNER_DATABASE_URL``); SHA-256 of the dump.
2. ``pg_restore`` into a fresh scratch database in the same cluster (roles are cluster-wide,
   so grants and policies resolve to the same roles).
3. Verification against the source: row counts of every table in schema ``nexus``, the
   migration ledger, forced RLS on every table, the number of policies, and the admin audit
   hash chain recomputed independently on the restored copy.
4. The scratch database and the dump file are removed; only the evidence is kept.

Evidence (no data, no secrets) goes to ``benchmarks/results/backup-restore-drill-<stamp>/``
(or the git-ignored scratch area with ``--allow-dirty``). The drill is local: it does not
cover off-host storage, PITR/WAL archiving, encryption of backups or a cross-host restore.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import asyncpg

from nexus.governance import audit

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "benchmarks" / "results"
SCRATCH = ROOT / "benchmarks" / "scratch"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _docker(container: str, password: str, *command: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["docker", "exec", "-e", f"PGPASSWORD={password}", container, *command],
        capture_output=True,
        check=True,
    )


async def _snapshot(dsn: str) -> dict[str, Any]:
    """What must survive a restore, read as the schema owner (RLS does not hide rows)."""
    conn = await asyncpg.connect(dsn)
    try:
        tables = [
            r["relname"]
            for r in await conn.fetch(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'nexus' AND c.relkind IN ('r', 'p') "
                "AND NOT c.relispartition ORDER BY 1"
            )
        ]
        counts = {
            t: int(await conn.fetchval(f'SELECT count(*) FROM nexus."{t}"'))  # noqa: S608 (catalog names)
            for t in tables
        }
        rls = {
            r["relname"]: (r["relrowsecurity"], r["relforcerowsecurity"])
            for r in await conn.fetch(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'nexus' "
                "AND c.relkind IN ('r', 'p') AND NOT c.relispartition"
            )
        }
        policies = int(
            await conn.fetchval("SELECT count(*) FROM pg_policies WHERE schemaname = 'nexus'")
        )
        migrations = [
            (r["name"], r["sha256"])
            for r in await conn.fetch(
                "SELECT name, sha256 FROM public.nexus_schema_migrations ORDER BY name"
            )
        ]
        anchor = await conn.fetchrow("SELECT first_seq, prev_hash FROM nexus.audit_anchor")
        rows = await conn.fetch(audit.SELECT_RECORDS + " ORDER BY seq")
        records = [audit.record_of(r) for r in rows]
        broken = (
            audit.verify_chain(anchor["first_seq"], bytes(anchor["prev_hash"]), records)
            if anchor is not None
            else -1
        )
        head = records[-1].hash.hex() if records else None
    finally:
        await conn.close()
    return {
        "row_counts": counts,
        "rls": {t: {"enabled": e, "forced": f} for t, (e, f) in sorted(rls.items())},
        "policies": policies,
        "migrations": migrations,
        "audit": {"records": len(records), "first_broken_seq": broken, "head_hash": head},
    }


def _dsn_for(dsn: str, database: str) -> str:
    parts = urlsplit(dsn)
    return parts._replace(path=f"/{database}").geturl()


async def _drill(args: argparse.Namespace, out: Path, sha: str, dirty: bool) -> int:
    dsn = os.environ.get("NEXUS_OWNER_DATABASE_URL")
    if not dsn:
        print("set NEXUS_OWNER_DATABASE_URL", file=sys.stderr)
        return 2
    url = urlsplit(dsn)
    user, password = unquote(url.username or ""), unquote(url.password or "")
    source_db = url.path.lstrip("/")
    scratch_db = f"nexus_restore_drill_{uuid.uuid4().hex[:12]}"
    dump_path = f"/tmp/{scratch_db}.dump"  # noqa: S108 (inside the container, removed below)
    timings: dict[str, float] = {}
    evidence: dict[str, Any] = {
        "kind": "backup-restore-drill",
        "git_sha": sha,
        "dirty_tree": dirty,
        "started_at": datetime.now(UTC).isoformat(),
        "host": {"os": platform.platform(), "python": platform.python_version()},
        "container": args.container,
        "method": "pg_dump -Fc / pg_restore into a scratch database (same cluster)",
    }
    owner = await asyncpg.connect(dsn)
    try:
        evidence["postgres_version"] = await owner.fetchval("SHOW server_version")
        began = time.perf_counter()
        source = await _snapshot(dsn)
        timings["snapshot_source_s"] = time.perf_counter() - began

        began = time.perf_counter()
        _docker(args.container, password, "pg_dump", "-U", user, "-d", source_db, "-Fc",
                "-f", dump_path)  # fmt: skip
        timings["dump_s"] = time.perf_counter() - began
        digest = _docker(args.container, password, "sha256sum", dump_path).stdout.split()[0]
        size = _docker(args.container, password, "stat", "-c", "%s", dump_path).stdout.strip()
        evidence["dump"] = {"sha256": digest.decode(), "bytes": int(size)}

        await owner.execute(f'CREATE DATABASE "{scratch_db}"')
        began = time.perf_counter()
        _docker(args.container, password, "pg_restore", "-U", user, "-d", scratch_db,
                "--exit-on-error", dump_path)  # fmt: skip
        timings["restore_s"] = time.perf_counter() - began

        began = time.perf_counter()
        restored = await _snapshot(_dsn_for(dsn, scratch_db))
        timings["verify_s"] = time.perf_counter() - began
    finally:
        try:
            _docker(args.container, password, "rm", "-f", dump_path)
        finally:
            await owner.execute(f'DROP DATABASE IF EXISTS "{scratch_db}" WITH (FORCE)')
            await owner.close()

    checks = {
        "row_counts_equal": source["row_counts"] == restored["row_counts"],
        "migrations_equal": source["migrations"] == restored["migrations"],
        "rls_equal": source["rls"] == restored["rls"],
        "rls_forced_everywhere": all(v["forced"] for v in restored["rls"].values()),
        "policies_equal": source["policies"] == restored["policies"],
        "audit_chain_verifies": restored["audit"]["first_broken_seq"] is None,
        "audit_head_equal": source["audit"]["head_hash"] == restored["audit"]["head_hash"],
    }
    evidence |= {
        "timings_seconds": {k: round(v, 3) for k, v in timings.items()},
        "source": {
            "tables": len(source["row_counts"]),
            "rows": sum(source["row_counts"].values()),
            "policies": source["policies"],
            "migrations": [m[0] for m in source["migrations"]],
            "audit_records": source["audit"]["records"],
        },
        "row_counts": source["row_counts"],
        "checks": checks,
        "passed": all(checks.values()),
        "finished_at": datetime.now(UTC).isoformat(),
    }
    out.mkdir(parents=True, exist_ok=False)
    (out / "drill.json").write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"out": str(out.relative_to(ROOT)), "checks": checks}, indent=2))
    return 0 if evidence["passed"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", default="nexus-m1-postgres-1")
    parser.add_argument("--allow-dirty", action="store_true", help="write to the scratch area")
    args = parser.parse_args(argv)
    sha = _git("rev-parse", "HEAD")
    dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
    if dirty and not args.allow_dirty:
        print("refusing to run on a dirty tree (commit first, or --allow-dirty)", file=sys.stderr)
        return 2
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = SCRATCH if dirty else RESULTS
    out = base / f"backup-restore-drill-{stamp}-{sha[:8]}"
    return asyncio.run(_drill(args, out, sha, dirty))


if __name__ == "__main__":
    sys.exit(main())
