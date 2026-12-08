"""M1 overhead and throughput benchmark (EV-7, NF-1, NF-3).

Implements the pre-registered protocol in benchmarks/protocols/m1_overhead.md:
direct (load generator → mock) versus gateway (load generator → gateway → the same mock).

Prerequisites: the local Compose Postgres + PgBouncer stack, migrated and seeded, and the
environment variables NEXUS_DATABASE_URL, NEXUS_OWNER_DATABASE_URL, NEXUS_KEY_PEPPERS and
NEXUS_ADMIN_TOKEN. Refuses a dirty git tree unless --allow-dirty (smoke runs only; such runs
are never reported as MEASURED).

    uv run --env-file <env> python scripts/bench_overhead.py
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import numpy as np

from bench_proc import (
    HarnessError,
    Progress,
    Supervisor,
    descendants,
    free_ports,
    kill_children_with_this_process,
    pid_alive,
    raise_on_termination_signals,
)

ROOT = Path(__file__).resolve().parent.parent
SEED = 20261207
BOOTSTRAP = 2000
SEEDED_ALIAS = "mock/echo"  # the gateway arm copies this deployment (Deviation 2)
LOCK_KEY = 73_020_261_208  # pg advisory lock: one benchmark run at a time on this database
STAGE_TIMEOUT_S = 3600.0  # no stage of the full suite comes close; a hang aborts the run
MOCK_WORKERS = 4
M4_MOCK_WORKERS = 1  # m4_overhead.md §4: one worker avoids the multi-worker stall
SEEDED_TENANT = "00000000-0000-4000-8000-000000000001"
GOVERNED_BUDGET_USD = "1000000"
GOVERNED_LIMITS = {"requests_per_minute": 10_000_000, "tokens_per_minute": 2_000_000_000,
                   "max_concurrency": 100_000}  # fmt: skip
LOAD_PROCESSES = 4  # throughput load: 4 processes x 16 = 64 concurrent requests
PROFILES = {"small": (200, 16), "medium": (8_000, 128), "large": (64_000, 256)}


@dataclass
class Sample:
    arm: str
    profile: str
    stream: bool
    concurrency: int
    block: int
    latency_ms: float
    ttfb_ms: float
    status: int
    ok: bool
    error: str = ""  # exception class (and phase) for failed requests


@dataclass(frozen=True)
class Outcome:
    latency_ms: float
    ttfb_ms: float
    status: int
    ok: bool
    error: str = ""
    detail: dict[str, Any] | None = None


def _failure(error: BaseException, phase: str, elapsed_ms: float) -> tuple[str, dict[str, Any]]:
    root = error
    while root.__cause__ is not None or root.__context__ is not None:
        root = root.__cause__ or root.__context__  # type: ignore[assignment]
    kind = f"{type(error).__module__}.{type(error).__name__}"
    return f"{type(error).__name__}@{phase}", {
        "phase": phase,
        "exception": kind,
        "root_cause": f"{type(root).__module__}.{type(root).__name__}",
        "message": str(error)[:200],
        "elapsed_ms": round(elapsed_ms, 3),
    }


# Process management --------------------------------------------------------------------------
def _pin(pid: int, mask: int) -> bool:
    """Restrict a process to the CPUs in ``mask`` (Windows processor affinity)."""
    if sys.platform != "win32":
        os.sched_setaffinity(pid, {i for i in range(64) if mask >> i & 1})  # type: ignore[attr-defined,unused-ignore]
        return True
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined,unused-ignore]
    handle = kernel32.OpenProcess(0x0200 | 0x0400, False, pid)  # SET_INFORMATION | QUERY
    if not handle:
        return False
    try:
        return bool(kernel32.SetProcessAffinityMask(handle, ctypes.c_size_t(mask)))
    finally:
        kernel32.CloseHandle(handle)


def _pin_tree(pid: int, mask: int) -> list[int]:
    """Pin ``pid`` and its descendants; abort unless every live member was pinned."""
    tree = descendants(pid)
    failed = [member for member in tree if not _pin(member, mask) and pid_alive(member)]
    if failed:
        msg = f"could not set CPU affinity of {failed} (tree of {pid})"
        raise HarnessError(msg)
    return tree


# Load generation -----------------------------------------------------------------------------
def _body(profile: str, model: str, *, stream: bool) -> dict[str, Any]:
    characters, max_tokens = PROFILES[profile]
    text = ("lorem ipsum dolor sit amet " * (characters // 27 + 1))[:characters]
    return {
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": max_tokens,
        "stream": stream,
    }


async def _one(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], body: dict[str, Any]
) -> Outcome:
    began = time.perf_counter()
    first: float | None = None
    phase = "connect"
    try:
        async with client.stream("POST", url, headers=headers, json=body) as response:
            phase = "body"
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if first is None:
                    first = time.perf_counter()
                data.extend(chunk)
            end = time.perf_counter()
            ok = response.status_code == 200 and (
                data.rstrip().endswith(b"data: [DONE]") if body["stream"] else b'"choices"' in data
            )
            error, detail = "", None
            if not ok:
                error = f"bad_response@{response.status_code}"
                detail = {
                    "phase": "body",
                    "exception": None,
                    "status": response.status_code,
                    "bytes": len(data),
                    "elapsed_ms": round((end - began) * 1000, 3),
                }
            return Outcome(
                (end - began) * 1000, ((first or end) - began) * 1000, response.status_code, ok,
                error, detail,
            )  # fmt: skip
    except httpx.HTTPError as exc:
        end = time.perf_counter()
        if phase == "connect" and not isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
            phase = "headers"  # connected (or reused a connection) but no response head yet
        error, detail = _failure(exc, phase, (end - began) * 1000)
        return Outcome((end - began) * 1000, (end - began) * 1000, 0, False, error, detail)


@dataclass
class Arm:
    name: str
    url: str
    headers: dict[str, str]
    model: str


async def _closed_loop(
    client: httpx.AsyncClient, arm: Arm, body: dict[str, Any], count: int, concurrency: int
) -> list[Outcome]:
    results: list[Outcome] = []
    remaining = count

    async def worker() -> None:
        nonlocal remaining
        while remaining > 0:
            remaining -= 1
            results.append(await _one(client, arm.url, arm.headers, body))

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return results


FAILURES: list[dict[str, Any]] = []


async def latency_runs(
    arms: list[Arm],
    concurrency: int,
    blocks: int,
    block_size: int,
    warmup: int,
    *,
    cells: set[tuple[str, bool]] | None = None,
) -> list[Sample]:
    samples: list[Sample] = []
    limits = httpx.Limits(
        max_connections=concurrency * 2, max_keepalive_connections=concurrency * 2
    )
    async with httpx.AsyncClient(limits=limits, timeout=60) as client:
        for profile in PROFILES:
            for stream in (False, True):
                if cells is not None and (profile, stream) not in cells:
                    continue
                for arm in arms:
                    await _closed_loop(
                        client, arm, _body(profile, arm.model, stream=stream), warmup, concurrency
                    )
                for block in range(blocks):
                    for arm in arms:  # alternate arms in blocks to cancel drift
                        body = _body(profile, arm.model, stream=stream)
                        for o in await _closed_loop(client, arm, body, block_size, concurrency):
                            samples.append(
                                Sample(arm.name, profile, stream, concurrency, block,
                                       o.latency_ms, o.ttfb_ms, o.status, o.ok, o.error)
                            )  # fmt: skip
                            if o.detail is not None:
                                FAILURES.append(
                                    {"test": "latency", "arm": arm.name, "profile": profile,
                                     "stream": stream, "concurrency": concurrency,
                                     "block": block, "error": o.error} | o.detail
                                )  # fmt: skip
                print(f"  c={concurrency} {profile} stream={stream} done", flush=True)
    return samples


async def throughput(
    arm: Arm, *, concurrency: int, warmup_s: float, duration_s: float, keep: bool = False
) -> dict[str, Any]:
    limits = httpx.Limits(
        max_connections=concurrency * 2, max_keepalive_connections=concurrency * 2
    )
    body = _body("small", arm.model, stream=False)
    latencies: list[float] = []
    errors = 0
    failures: list[dict[str, Any]] = []
    async with httpx.AsyncClient(limits=limits, timeout=60) as client:
        stop_at = 0.0
        measuring = False

        async def worker() -> None:
            nonlocal errors
            while time.perf_counter() < stop_at:
                outcome = await _one(client, arm.url, arm.headers, body)
                if measuring:
                    latencies.append(outcome.latency_ms)
                    if not outcome.ok:
                        errors += 1
                        failures.append({"error": outcome.error} | (outcome.detail or {}))

        stop_at = time.perf_counter() + warmup_s
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        measuring = True
        began = time.perf_counter()
        stop_at = began + duration_s
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        elapsed = time.perf_counter() - began
    values = np.array(latencies)
    return {
        "arm": arm.name,
        "concurrency": concurrency,
        "duration_s": elapsed,
        "completed": len(latencies),
        "errors": errors,
        "rps": len(latencies) / elapsed,
        "p50_ms": float(np.percentile(values, 50)) if len(values) else None,
        "p99_ms": float(np.percentile(values, 99)) if len(values) else None,
        "failures": failures,
    } | ({"latencies": latencies} if keep else {})


def throughput_multi(
    supervisor: Supervisor, arm: Arm, *, out: Path, warmup_s: float, duration_s: float, mask: int
) -> dict[str, Any]:
    """Closed loop at 64 concurrent requests spread over LOAD_PROCESSES load processes."""
    per = 64 // LOAD_PROCESSES
    results = [out / "workers" / f"throughput_{arm.name}_{i}.json" for i in range(LOAD_PROCESSES)]
    results[0].parent.mkdir(exist_ok=True)
    commands = [
        [
            __file__,
            "--throughput-worker",
            json.dumps(
                asdict(arm)
                | {
                    "concurrency": per,
                    "warmup": warmup_s,
                    "duration": duration_s,
                    "result": str(r),
                    "mask": mask,
                }
            ),
        ]
        for r in results
    ]

    parts = supervisor.run_workers(
        f"throughput_{arm.name}",
        commands,
        results,
        out / "workers",
        timeout=duration_s + warmup_s + 120,
    )
    for index, part in enumerate(parts):
        for key in ("latencies", "duration_s", "errors", "failures"):
            if key not in part:
                msg = f"throughput worker {arm.name}[{index}] result lacks {key!r}"
                raise HarnessError(msg)
    latencies = np.array([v for part in parts for v in part["latencies"]])
    elapsed = max(part["duration_s"] for part in parts)
    (out / f"throughput_{arm.name}.json").write_text(json.dumps(parts), encoding="utf-8")
    for part in parts:
        FAILURES.extend({"test": "throughput", "arm": arm.name} | f for f in part["failures"])
    if latencies.size == 0:
        msg = f"throughput {arm.name}: no request completed"
        raise HarnessError(msg)
    return {
        "arm": arm.name,
        "concurrency": per * LOAD_PROCESSES,
        "load_processes": LOAD_PROCESSES,
        "duration_s": elapsed,
        "completed": int(latencies.size),
        "errors": sum(part["errors"] for part in parts),
        "rps": latencies.size / elapsed,
        "p50_ms": float(np.percentile(latencies, 50)) if latencies.size else None,
        "p99_ms": float(np.percentile(latencies, 99)) if latencies.size else None,
    }


def _throughput_worker(spec_text: str) -> None:
    spec = json.loads(spec_text)
    # The worker pins itself: on Windows the venv launcher starts the real interpreter as a
    # child, so pinning from the parent right after Popen could miss it.
    if not _pin(os.getpid(), spec["mask"]):
        msg = "load worker could not set its CPU affinity"
        raise SystemExit(msg)
    arm = Arm(spec["name"], spec["url"], spec["headers"], spec["model"])
    result = asyncio.run(
        throughput(
            arm,
            concurrency=spec["concurrency"],
            warmup_s=spec["warmup"],
            duration_s=spec["duration"],
            keep=True,
        )
    )
    target = Path(spec["result"])
    partial = target.with_suffix(".tmp")
    partial.write_text(json.dumps(result), encoding="utf-8")
    partial.replace(target)  # the parent sees either no file or a complete one


async def concurrent_streams(arm: Arm, *, streams: int, tokens: int) -> dict[str, Any]:
    body = {
        "model": arm.model,
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": tokens,
        "stream": True,
    }
    limits = httpx.Limits(max_connections=streams + 10, max_keepalive_connections=streams + 10)
    expected = " ".join(f"tok{i}" for i in range(tokens))

    async def one(client: httpx.AsyncClient) -> tuple[bool, float, float]:
        began = time.perf_counter()
        first: float | None = None
        content: list[str] = []
        done = False
        phase = "connect"
        try:
            async with client.stream("POST", arm.url, headers=arm.headers, json=body) as response:
                phase = "body"
                if response.status_code != 200:
                    FAILURES.append({"test": "streams", "error": f"status@{response.status_code}"})
                    return False, 0.0, 0.0
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    if first is None:
                        first = time.perf_counter()
                    payload = line[6:]
                    if payload == "[DONE]":
                        done = True
                        break
                    choices = json.loads(payload).get("choices") or []
                    if choices:
                        content.append(choices[0].get("delta", {}).get("content") or "")
        except httpx.HTTPError as exc:
            error, detail = _failure(exc, phase, (time.perf_counter() - began) * 1000)
            FAILURES.append({"test": "streams", "error": error} | detail)
            return False, 0.0, 0.0
        end = time.perf_counter()
        ok = done and "".join(content) == expected
        if not ok:
            FAILURES.append({"test": "streams", "error": "incomplete_stream", "done": done})
        return ok, ((first or end) - began) * 1000, (end - began) * 1000

    async with httpx.AsyncClient(limits=limits, timeout=120) as client:
        results = await asyncio.gather(*(one(client) for _ in range(streams)))
    ttfb = np.array([r[1] for r in results if r[0]])
    total = np.array([r[2] for r in results if r[0]])
    completed = sum(1 for r in results if r[0])
    return {
        "arm": arm.name,
        "streams": streams,
        "completed_ok": completed,
        "errors": streams - completed,
        "ttfb_p50_ms": float(np.percentile(ttfb, 50)) if completed else None,
        "ttfb_p99_ms": float(np.percentile(ttfb, 99)) if completed else None,
        "duration_p50_ms": float(np.percentile(total, 50)) if completed else None,
        "duration_max_ms": float(total.max()) if completed else None,
    }


# Analysis ------------------------------------------------------------------------------------
def _percentile_diff(
    gateway: np.ndarray, direct: np.ndarray, q: float, rng: np.random.Generator
) -> dict[str, float]:
    point = float(np.percentile(gateway, q) - np.percentile(direct, q))
    draws = np.empty(BOOTSTRAP)
    for i in range(BOOTSTRAP):
        g = rng.choice(gateway, size=gateway.size, replace=True)
        d = rng.choice(direct, size=direct.size, replace=True)
        draws[i] = np.percentile(g, q) - np.percentile(d, q)
    return {
        "point_ms": point,
        "ci95_low_ms": float(np.percentile(draws, 2.5)),
        "ci95_high_ms": float(np.percentile(draws, 97.5)),
    }


def summarise(samples: list[Sample]) -> list[dict[str, Any]]:
    rng = np.random.default_rng(SEED)
    rows: list[dict[str, Any]] = []
    keys = sorted({(s.concurrency, s.profile, s.stream) for s in samples})
    for concurrency, profile, stream in keys:
        group = [
            s
            for s in samples
            if (s.concurrency, s.profile, s.stream) == (concurrency, profile, stream)
        ]
        row: dict[str, Any] = {"concurrency": concurrency, "profile": profile, "stream": stream}
        arms = [a for a in ("direct", "gateway", "governed") if any(s.arm == a for s in group)]
        for arm in arms:
            arm_samples = [s for s in group if s.arm == arm]
            values = np.array([s.latency_ms for s in arm_samples if s.ok])
            row[f"{arm}_n"] = len(arm_samples)
            row[f"{arm}_errors"] = sum(1 for s in arm_samples if not s.ok)
            row[f"{arm}_p50_ms"] = float(np.percentile(values, 50))
            row[f"{arm}_p99_ms"] = float(np.percentile(values, 99))
        gateway = np.array([s.latency_ms for s in group if s.arm == "gateway" and s.ok])
        direct = np.array([s.latency_ms for s in group if s.arm == "direct" and s.ok])
        row["overhead_p50"] = _percentile_diff(gateway, direct, 50, rng)
        row["overhead_p99"] = _percentile_diff(gateway, direct, 99, rng)
        if stream:
            g_ttfb = np.array([s.ttfb_ms for s in group if s.arm == "gateway" and s.ok])
            d_ttfb = np.array([s.ttfb_ms for s in group if s.arm == "direct" and s.ok])
            row["ttfb_overhead_p50"] = _percentile_diff(g_ttfb, d_ttfb, 50, rng)
            row["ttfb_overhead_p99"] = _percentile_diff(g_ttfb, d_ttfb, 99, rng)
        if "governed" in arms:  # m4_overhead.md: governed - direct, and governed - gateway
            governed = np.array([s.latency_ms for s in group if s.arm == "governed" and s.ok])
            row["governed_overhead_p50"] = _percentile_diff(governed, direct, 50, rng)
            row["governed_overhead_p99"] = _percentile_diff(governed, direct, 99, rng)
            row["governance_cost_p50"] = _percentile_diff(governed, gateway, 50, rng)
            row["governance_cost_p99"] = _percentile_diff(governed, gateway, 99, rng)
        rows.append(row)
    return rows


# Environment ---------------------------------------------------------------------------------
def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


def _memory_bytes() -> int | None:
    if sys.platform != "win32":
        return None

    class Status(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
            ("total", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong),
            ("total_page", ctypes.c_ulonglong), ("avail_page", ctypes.c_ulonglong),
            ("total_virtual", ctypes.c_ulonglong), ("avail_virtual", ctypes.c_ulonglong),
            ("avail_ext", ctypes.c_ulonglong),
        ]  # fmt: skip

    status = Status()
    status.length = ctypes.sizeof(Status)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))  # type: ignore[attr-defined,unused-ignore]
    return int(status.total)


def _cpu_name() -> str:
    if sys.platform == "win32":
        try:
            import winreg  # noqa: PLC0415

            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            )
            return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    return platform.processor()


def _peak_rss(pid: int) -> int | None:
    if sys.platform != "win32":
        return None

    class Counters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong), ("page_faults", ctypes.c_ulong),
            ("peak_working_set", ctypes.c_size_t), ("working_set", ctypes.c_size_t),
            ("a", ctypes.c_size_t), ("b", ctypes.c_size_t), ("c", ctypes.c_size_t),
            ("d", ctypes.c_size_t), ("pagefile", ctypes.c_size_t),
            ("peak_pagefile", ctypes.c_size_t),
        ]  # fmt: skip

    counters = Counters()
    counters.cb = ctypes.sizeof(Counters)
    handle = ctypes.windll.kernel32.OpenProcess(0x0400 | 0x0010, False, pid)  # type: ignore[attr-defined,unused-ignore]
    try:
        ok = ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)  # type: ignore[attr-defined,unused-ignore]
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined,unused-ignore]
    return int(counters.peak_working_set) if ok else None


# Main ----------------------------------------------------------------------------------------
async def _lock_and_create_deployments(
    owner_url: str, run_id: str, mock_port: int
) -> tuple[asyncpg.Connection, dict[str, str]]:
    """Take the run lock and create this run's registry rows; returns the lock connection.

    The gateway-arm alias copies the seeded ``mock/echo`` deployment (upstream model, tier,
    region, limits, capabilities and current price); the stream alias additionally sets 50 ms
    per token. Only their endpoint differs: this run's mock port. Rows of earlier runs that
    crashed before cleanup are removed under the lock (no other run can be using them).
    """
    connection = await asyncpg.connect(owner_url)
    try:
        if not await connection.fetchval("SELECT pg_try_advisory_lock($1)", LOCK_KEY):
            msg = "another benchmark run holds the lock on this database"
            raise HarnessError(msg)
        await _delete_run_deployments(connection, "bench/run-%")
        aliases = {
            "echo": f"bench/run-{run_id}/echo",
            "stream": f"bench/run-{run_id}/stream-tpot50",
        }
        endpoint = f"http://127.0.0.1:{mock_port}/v1"
        for key, alias in aliases.items():
            deployment_id = uuid.uuid4()
            inserted = await connection.execute(
                "INSERT INTO nexus.model_deployment (id, tenant_id, alias, provider, "
                "upstream_model, endpoint, api_key_env, privacy_tier, tier_attested_by, region, "
                "context_window, max_output_tokens, capabilities, allow_private_network, enabled) "
                "SELECT $1, NULL, $2, provider, "
                "CASE WHEN $4 THEN upstream_model || ':tpot=50' ELSE upstream_model END, $3, "
                "api_key_env, privacy_tier, tier_attested_by, region, context_window, "
                "max_output_tokens, capabilities, allow_private_network, enabled "
                "FROM nexus.model_deployment WHERE tenant_id IS NULL AND alias = $5",
                deployment_id,
                alias,
                endpoint,
                key == "stream",
                SEEDED_ALIAS,
            )
            if inserted != "INSERT 0 1":
                msg = f"seeded deployment {SEEDED_ALIAS!r} not found (run nexus.store.migrate)"
                raise HarnessError(msg)
            await connection.execute(
                "INSERT INTO nexus.price (deployment_id, effective_from, input_per_mtok, "
                "output_per_mtok, reasoning_per_mtok) "
                "SELECT $1, now() - interval '1 day', input_per_mtok, output_per_mtok, "
                "reasoning_per_mtok FROM nexus.price AS p JOIN nexus.model_deployment AS d "
                "ON d.id = p.deployment_id WHERE d.tenant_id IS NULL AND d.alias = $2 "
                "AND p.effective_from <= now() ORDER BY p.effective_from DESC LIMIT 1",
                deployment_id,
                SEEDED_ALIAS,
            )
    except BaseException:
        await connection.close()  # closing the session releases the advisory lock
        raise
    return connection, aliases


async def _delete_run_deployments(connection: asyncpg.Connection, pattern: str) -> None:
    """Delete harness-owned rows. The ``bench/run-`` alias prefix is reserved for the harness."""
    async with connection.transaction():
        await _delete_rows(connection, pattern)


@contextlib.asynccontextmanager
async def _skip() -> Any:  # noqa: ANN401
    yield


GOVERNED_PREFIX = "bench-run-"  # tenant names with this prefix are owned by the harness


async def _delete_tenant(connection: asyncpg.Connection, tenant_id: uuid.UUID) -> None:
    """Remove a harness-owned tenant and every row that references it (owner connection)."""
    for table in ("budget_reservation", "budget", "rate_limit", "routing_decision",
                  "request_log", "api_key", "route_active", "route", "project"):  # fmt: skip
        await connection.execute(f"DELETE FROM nexus.{table} WHERE tenant_id = $1", tenant_id)  # noqa: S608 (fixed table names)
    await connection.execute("DELETE FROM nexus.tenant WHERE id = $1", tenant_id)


async def _create_governed_tenant(connection: asyncpg.Connection, run_id: str) -> uuid.UUID:
    """m4_overhead.md §2: check the seeded tenant is ungoverned, then create the run's tenant.
    Tenants left by crashed runs are removed first (under the run lock)."""
    seeded = uuid.UUID(SEEDED_TENANT)
    governed = await connection.fetchval(
        "SELECT (SELECT count(*) FROM nexus.budget WHERE tenant_id = $1)"
        " + (SELECT count(*) FROM nexus.rate_limit WHERE tenant_id = $1)",
        seeded,
    )
    if governed:
        msg = "the seeded tenant has budget or limit rows; the gateway arm would not be ungoverned"
        raise HarnessError(msg)
    async with connection.transaction():
        for row in await connection.fetch(
            "SELECT id FROM nexus.tenant WHERE name LIKE $1", GOVERNED_PREFIX + "%"
        ):
            await _delete_tenant(connection, row["id"])
        tenant_id = uuid.uuid4()
        await connection.execute(
            "INSERT INTO nexus.tenant (id, name) VALUES ($1, $2)", tenant_id,
            GOVERNED_PREFIX + run_id,
        )  # fmt: skip
    return tenant_id


async def _govern(client: httpx.AsyncClient, admin: str, token: str, tenant_id: uuid.UUID) -> str:
    """Key, hard budget and tenant + key limits for the governed arm, via the admin API."""
    headers = {"authorization": f"Bearer {token}"}
    base = f"{admin}/admin/v1/tenants/{tenant_id}"
    created = await client.post(f"{base}/keys", headers=headers, json={})
    created.raise_for_status()
    key_id = created.json()["id"]
    for path, body in (
        ("budget", {"limit_usd": GOVERNED_BUDGET_USD, "mode": "hard"}),
        ("limits", GOVERNED_LIMITS),
        (f"keys/{key_id}/limits", GOVERNED_LIMITS),
    ):
        (await client.put(f"{base}/{path}", headers=headers, json=body)).raise_for_status()
    return str(created.json()["key"])


async def _delete_rows(connection: asyncpg.Connection, pattern: str) -> None:
    await connection.execute(
        "DELETE FROM nexus.price WHERE deployment_id IN (SELECT id FROM nexus.model_deployment "
        "WHERE tenant_id IS NULL AND alias LIKE $1)",
        pattern,
    )
    await connection.execute(
        "DELETE FROM nexus.model_deployment WHERE tenant_id IS NULL AND alias LIKE $1", pattern
    )


def _abort(out: Path, progress: Progress, stage: str, error: BaseException) -> Path:
    """Record why the run aborted and move it out of results/ (it is not a valid run)."""
    progress.event(stage, "aborted", error=type(error).__name__)
    (out / "aborted.json").write_text(
        json.dumps(
            {"stage": stage, "error": type(error).__name__, "message": str(error)[:4000]},
            indent=2,
        ),
        encoding="utf-8",
    )
    if out.parent.name == "results":
        target = ROOT / "benchmarks" / "scratch" / f"aborted-{out.name}"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(out), str(target))
        return target
    return out


async def run(args: argparse.Namespace) -> Path:
    sha = _git("rev-parse", "HEAD")
    dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
    if dirty and not args.allow_dirty:
        msg = "refusing to run on a dirty tree (commit first, or --allow-dirty for a smoke run)"
        raise SystemExit(msg)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    kind = (
        "smoke"
        if args.smoke or dirty
        else {"streaming": "m1h-streaming", "m4": "m4-overhead"}.get(args.suite, "m1-overhead")
    )
    # Smoke and dirty-tree runs go to the git-ignored scratch area, never to results/.
    parent = "scratch" if kind == "smoke" else "results"
    out = ROOT / "benchmarks" / parent / f"{kind}-{stamp}-{sha[:8]}"
    out.mkdir(parents=True)
    progress = Progress(out / "progress.jsonl")
    try:
        return await _run(
            args, out=out, progress=progress, sha=sha, dirty=dirty, stamp=stamp, kind=kind
        )
    except SystemExit:
        raise
    except BaseException as error:  # every failure, including Ctrl+C and timeouts, aborts
        stage = _CURRENT_STAGE[0]
        moved = _abort(out, progress, stage, error)
        msg = f"benchmark aborted at stage {stage!r}: {error}\n(diagnostics in {moved})"
        raise SystemExit(msg) from error


_CURRENT_STAGE = ["setup"]


@contextlib.asynccontextmanager
async def _stage(progress: Progress, name: str, health: Any) -> Any:  # noqa: ANN401
    """A bounded stage: health-checked before it starts, timed out if it hangs."""
    _CURRENT_STAGE[0] = name
    if health is not None:
        await health()
    progress.event(name, "start")
    async with asyncio.timeout(STAGE_TIMEOUT_S):
        yield
    if health is not None:
        await health()
    progress.event(name, "done")


async def _run(  # noqa: PLR0912, PLR0915 (one linear protocol script)
    args: argparse.Namespace,
    *,
    out: Path,
    progress: Progress,
    sha: str,
    dirty: bool,
    stamp: str,
    kind: str,
) -> Path:
    owner_url, admin_token = os.environ["NEXUS_OWNER_DATABASE_URL"], os.environ["NEXUS_ADMIN_TOKEN"]
    run_id = f"{stamp}-{uuid.uuid4().hex[:6]}"
    _CURRENT_STAGE[0] = "setup"
    cpus = os.cpu_count() or 1
    gateway_mask, other_mask = 0xF, ((1 << cpus) - 1) & ~0xF
    env = dict(os.environ)
    env |= {"NEXUS_USAGE_SPILL_DIR": str(out / "spill"), "PYTHONHASHSEED": "0"}
    gateway_env = dict(env)
    expected_src = ROOT / "src"
    gateway_source: dict[str, str] = {"src": str(expected_src), "git_sha": sha}
    if args.gateway_src is not None:
        # A baseline gateway from another checkout (same venv and lockfile): its src directory
        # goes first on sys.path, ahead of the editable install of this checkout.
        expected_src = Path(args.gateway_src).resolve()
        gateway_env["PYTHONPATH"] = str(expected_src)
        checkout = subprocess.run(
            ["git", "-C", str(expected_src), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()  # fmt: skip
        gateway_source = {"src": str(expected_src), "git_sha": checkout}
    resolved = subprocess.run(
        [sys.executable, "-c", "import nexus, sys; sys.stdout.write(nexus.__file__)"],
        env=gateway_env, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    if Path(resolved).resolve().parent.parent != expected_src:
        msg = f"gateway would import nexus from {resolved}, expected {expected_src}"
        raise HarnessError(msg)
    gateway_source["nexus_imported_from"] = resolved
    pinned: dict[str, Any] = {}
    # Ports are allocated as late as possible; a port taken in between makes the readiness
    # ownership check abort the run rather than measure another process.
    gateway_port, admin_port, mock_port = free_ports(3)
    ports = {"NEXUS_GATEWAY_PORT": str(gateway_port), "NEXUS_ADMIN_PORT": str(admin_port)}
    env |= ports
    gateway_env |= ports
    progress.event("setup", "start", gateway_port=gateway_port, admin_port=admin_port,
                   mock_port=mock_port, run_id=run_id)  # fmt: skip
    # Closes its connection itself if it fails; from here on, the finally below releases the
    # lock and deletes this run's rows on every exit path.
    m4 = args.suite == "m4"
    mock_workers = M4_MOCK_WORKERS if m4 else MOCK_WORKERS
    if m4 and not os.environ.get("NEXUS_REDIS_URL"):
        msg = "--suite m4 needs NEXUS_REDIS_URL (Compose Valkey); see m4_overhead.md"
        raise HarnessError(msg)
    lock, aliases = await _lock_and_create_deployments(owner_url, run_id, mock_port)
    governed_tenant: uuid.UUID | None = None
    try:
        if m4:
            governed_tenant = await _create_governed_tenant(lock, run_id)
        with Supervisor(cwd=ROOT) as supervisor:
            mock = supervisor.start(
                "mock",
                ["-m", "uvicorn", "nexus.providers.mock:create_app", "--factory", "--host",
                 "127.0.0.1", "--port", str(mock_port), "--workers", str(mock_workers),
                 "--log-level", "warning", "--no-access-log"],
                env,
                out / "mock.log",
                ports=(mock_port,),
            )  # fmt: skip
            gateway = supervisor.start(
                "gateway", ["-m", "nexus.serve"], gateway_env, out / "gateway.log",
                ports=(gateway_port, admin_port),
            )  # fmt: skip
            gw = f"http://127.0.0.1:{gateway_port}"
            admin = f"http://127.0.0.1:{admin_port}"
            mock_url = f"http://127.0.0.1:{mock_port}/v1/chat/completions"
            await supervisor.wait_ready(gateway, f"{gw}/readyz", ok_below=300)
            await supervisor.wait_ready(mock, mock_url)
            await supervisor.wait_ready(gateway, f"{admin}/readyz", ok_below=300)

            async def health() -> None:
                await supervisor.check_healthy(gateway, f"{gw}/readyz")
                await supervisor.check_healthy(mock, mock_url)

            # Pinned once every process of each tree exists.
            pinned = {
                "gateway_pids": _pin_tree(gateway.process.pid, gateway_mask),
                "mock_pids": _pin_tree(mock.process.pid, other_mask),
                "loadgen_pid": os.getpid(),
            }
            _pin(os.getpid(), other_mask)
            progress.event("setup", "done", gateway_pids=pinned["gateway_pids"])
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{admin}/admin/v1/tenants/00000000-0000-4000-8000-000000000001/keys",
                    headers={"authorization": f"Bearer {admin_token}"},
                    json={},
                )
                response.raise_for_status()
                key = response.json()["key"]
                if governed_tenant is not None:
                    governed_key = await _govern(client, admin, admin_token, governed_tenant)
            arms = [
                Arm("direct", mock_url, {}, "mock-echo"),
                Arm("gateway", f"{gw}/v1/chat/completions", {"authorization": f"Bearer {key}"},
                    aliases["echo"]),
            ]  # fmt: skip
            if m4:
                governed_headers = {"authorization": f"Bearer {governed_key}"}
                arms.append(Arm("governed", arms[1].url, governed_headers, aliases["echo"]))
            blocks, size, warmup = (2, 20, 10) if args.smoke else (10, 200, 200)
            # m1h_streaming.md: every streaming cell, plus the NF-1 cell as a regression guard.
            c1_cells = (
                {(p, True) for p in PROFILES} | {("small", False)}
                if args.suite == "streaming"
                else None
            )
            c16_cells = {(p, True) for p in PROFILES} if args.suite == "streaming" else None
            if m4:
                c1_cells = c16_cells = {("small", False), ("small", True), ("medium", False)}
            async with _stage(progress, "latency_c1", health):
                samples = await latency_runs(arms, 1, blocks, size, warmup, cells=c1_cells)
            async with _stage(progress, "latency_c16", health):
                samples += await latency_runs(arms, 16, blocks, size, warmup, cells=c16_cells)
            duration, warm = (3.0, 1.0) if args.smoke else (30.0, 5.0)
            tput: list[dict[str, Any]] = []
            streams: dict[str, Any] = {}
            for arm in arms if not m4 else []:  # m4_overhead.md §3: latency only
                async with _stage(progress, f"throughput_{arm.name}", health):
                    tput.append(
                        await asyncio.to_thread(
                            throughput_multi,
                            supervisor,
                            arm,
                            out=out,
                            warmup_s=warm,
                            duration_s=duration,
                            mask=other_mask,
                        )
                    )
            async with _stage(progress, "concurrent_streams", health) if not m4 else _skip():
                stream_arm = Arm("gateway", arms[1].url, arms[1].headers, aliases["stream"])
                if not m4:
                    streams = await concurrent_streams(
                        stream_arm, streams=50 if args.smoke else 500, tokens=100
                    )
            async with httpx.AsyncClient() as client:
                metrics = (await client.get(f"{admin}/metrics")).text
            peak_rss = max((_peak_rss(pid) or 0) for pid in descendants(gateway.process.pid))
            _CURRENT_STAGE[0] = "cleanup"
        progress.event("cleanup", "done", children_stopped=True)
    finally:
        try:
            if governed_tenant is not None:
                async with lock.transaction():
                    await _delete_tenant(lock, governed_tenant)
            await _delete_run_deployments(lock, f"bench/run-{run_id}/%")
        except Exception as error:
            progress.event("cleanup", "warning", deployments_not_removed=type(error).__name__)
        await lock.close()

    with (out / "raw.csv").open("w", encoding="utf-8") as handle:
        handle.write(",".join(Sample.__dataclass_fields__) + "\n")
        for s in samples:
            handle.write(",".join(str(v) for v in asdict(s).values()) + "\n")
    (out / "gateway_metrics.txt").write_text(metrics, encoding="utf-8")
    latency = summarise(samples)
    with (out / "failures.jsonl").open("w", encoding="utf-8") as handle:
        for failure in FAILURES:
            handle.write(json.dumps(failure, sort_keys=True) + "\n")
    summary: dict[str, Any] = {
        "protocol": {
            "streaming": "benchmarks/protocols/m1h_streaming.md",
            "m4": "benchmarks/protocols/m4_overhead.md",
        }.get(args.suite, "benchmarks/protocols/m1_overhead.md"),
        "suite": args.suite,
        "failures_by_type": dict(
            sorted(Counter(f"{f.get('test')}:{f['error']}" for f in FAILURES).items())
        ),
        "smoke": kind == "smoke",
        "latency": latency,
        "throughput": tput,
        "concurrent_streams": streams | {"gateway_peak_working_set_bytes": peak_rss},
    }
    small = next(
        r for r in latency if (r["concurrency"], r["profile"], r["stream"]) == (1, "small", False)
    )
    if m4:
        summary["verdicts"] = {
            "NF-1_governed": small["governed_overhead_p50"]["point_ms"] <= 5
            and small["governed_overhead_p99"]["point_ms"] <= 20,
            "NF-1_gateway": small["overhead_p50"]["point_ms"] <= 5
            and small["overhead_p99"]["point_ms"] <= 20,
        }
    else:
        summary["verdicts"] = {
            "NF-1": small["overhead_p50"]["point_ms"] <= 5
            and small["overhead_p99"]["point_ms"] <= 20,
            "NF-3_non_streaming": tput[1]["rps"] >= 300 and tput[1]["errors"] == 0,
            "NF-3_streams": streams["completed_ok"] == streams["streams"]
            and streams["streams"] >= 500,
        }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    environment = {
        "git_sha": sha,
        "dirty_tree": dirty,
        "command": " ".join(sys.argv),
        "started_utc": stamp,
        "cpu": _cpu_name(),
        "logical_cpus": cpus,
        "memory_bytes": _memory_bytes(),
        "os": platform.platform(),
        "python": sys.version,
        "packages": {
            name: importlib.metadata.version(name)
            for name in ("fastapi", "starlette", "uvicorn", "httpx", "httpcore", "asyncpg", "anyio")
        },
        "affinity": {
            "gateway_mask": hex(gateway_mask),
            "others_mask": hex(other_mask),
            "applied": pinned,
        },
        "gateway": "1 uvicorn worker, asyncio loop (no uvloop on Windows), default settings",
        "mock": f"uvicorn with {mock_workers} workers (all arms)",
        "seed": SEED,
        "bootstrap": BOOTSTRAP,
        "gateway_source": gateway_source,
    }
    (out / "environment.json").write_text(json.dumps(environment, indent=2), encoding="utf-8")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="tiny run to check the harness")
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--throughput-worker", help=argparse.SUPPRESS)
    parser.add_argument(
        "--suite", choices=("full", "streaming", "m4"), default="full",
        help="full = m1_overhead.md; streaming = m1h_streaming.md before/after suite; "
        "m4 = m4_overhead.md (governance cost)",
    )  # fmt: skip
    parser.add_argument(
        "--gateway-src", help="serve the gateway from this src directory (baseline checkout)"
    )
    args = parser.parse_args()
    if args.throughput_worker:
        _throughput_worker(args.throughput_worker)
        return
    # Children die with the harness however it exits (Deviation 2), and SIGTERM/SIGBREAK run the
    # same cleanup as Ctrl+C.
    if not kill_children_with_this_process() and sys.platform == "win32":
        msg = "could not create the kill-on-close job object; refusing to run"
        raise SystemExit(msg)
    raise_on_termination_signals()
    out = asyncio.run(run(args))
    print(json.dumps(json.loads((out / "summary.json").read_text())["verdicts"]))
    print(out)


if __name__ == "__main__":
    main()
