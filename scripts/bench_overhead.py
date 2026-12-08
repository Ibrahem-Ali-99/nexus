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
import ctypes
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SEED = 20261207
BOOTSTRAP = 2000
MOCK_PORT = 9100  # the seeded mock deployments point at 127.0.0.1:9100
STREAM_ALIAS = "bench/stream-tpot50"
MOCK_WORKERS = 4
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


def _descendants(pid: int) -> list[int]:
    """``pid`` and all its descendants (the Windows venv launcher spawns the real interpreter,
    and uvicorn workers are further children)."""
    if sys.platform != "win32":
        return [pid]

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", ctypes.c_ulong), ("usage", ctypes.c_ulong), ("pid", ctypes.c_ulong),
            ("heap", ctypes.c_size_t), ("module", ctypes.c_ulong), ("threads", ctypes.c_ulong),
            ("parent", ctypes.c_ulong), ("priority", ctypes.c_long), ("flags", ctypes.c_ulong),
            ("exe", ctypes.c_char * 260),
        ]  # fmt: skip

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined,unused-ignore]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    parents: dict[int, int] = {}
    entry = Entry()
    entry.size = ctypes.sizeof(Entry)
    more = kernel32.Process32First(ctypes.c_void_p(snapshot), ctypes.byref(entry))
    while more:
        parents[int(entry.pid)] = int(entry.parent)
        more = kernel32.Process32Next(ctypes.c_void_p(snapshot), ctypes.byref(entry))
    kernel32.CloseHandle(ctypes.c_void_p(snapshot))
    tree, frontier = [pid], [pid]
    while frontier:
        current = frontier.pop()
        for child, parent in parents.items():
            if parent == current and child not in tree:
                tree.append(child)
                frontier.append(child)
    return tree


def _pin_tree(pid: int, mask: int) -> list[int]:
    tree = _descendants(pid)
    for member in tree:
        _pin(member, mask)
    return tree


def _stop(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":  # the whole tree: launcher, interpreter and workers
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()


def _start(args: list[str], env: dict[str, str], log: Path) -> subprocess.Popen[bytes]:
    handle = log.open("wb")
    return subprocess.Popen(
        [sys.executable, *args], env=env, stdout=handle, stderr=subprocess.STDOUT, cwd=ROOT
    )


async def _wait_http(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient() as client:
        while time.monotonic() < deadline:
            try:
                if (await client.get(url)).status_code < 500:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    msg = f"{url} did not come up"
    raise RuntimeError(msg)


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
) -> tuple[float, float, int, bool]:
    began = time.perf_counter()
    first: float | None = None
    try:
        async with client.stream("POST", url, headers=headers, json=body) as response:
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if first is None:
                    first = time.perf_counter()
                data.extend(chunk)
            end = time.perf_counter()
            ok = response.status_code == 200 and (
                data.rstrip().endswith(b"data: [DONE]") if body["stream"] else b'"choices"' in data
            )
            return (end - began) * 1000, ((first or end) - began) * 1000, response.status_code, ok
    except httpx.HTTPError:
        end = time.perf_counter()
        return (end - began) * 1000, (end - began) * 1000, 0, False


@dataclass
class Arm:
    name: str
    url: str
    headers: dict[str, str]
    model: str


async def _closed_loop(
    client: httpx.AsyncClient, arm: Arm, body: dict[str, Any], count: int, concurrency: int
) -> list[tuple[float, float, int, bool]]:
    results: list[tuple[float, float, int, bool]] = []
    remaining = count

    async def worker() -> None:
        nonlocal remaining
        while remaining > 0:
            remaining -= 1
            results.append(await _one(client, arm.url, arm.headers, body))

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return results


async def latency_runs(
    arms: list[Arm], concurrency: int, blocks: int, block_size: int, warmup: int
) -> list[Sample]:
    samples: list[Sample] = []
    limits = httpx.Limits(
        max_connections=concurrency * 2, max_keepalive_connections=concurrency * 2
    )
    async with httpx.AsyncClient(limits=limits, timeout=60) as client:
        for profile in PROFILES:
            for stream in (False, True):
                for arm in arms:
                    await _closed_loop(
                        client, arm, _body(profile, arm.model, stream=stream), warmup, concurrency
                    )
                for block in range(blocks):
                    for arm in arms:  # alternate arms in blocks to cancel drift
                        body = _body(profile, arm.model, stream=stream)
                        for latency, ttfb, status, ok in await _closed_loop(
                            client, arm, body, block_size, concurrency
                        ):
                            samples.append(
                                Sample(arm.name, profile, stream, concurrency, block, latency,
                                       ttfb, status, ok)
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
    async with httpx.AsyncClient(limits=limits, timeout=60) as client:
        stop_at = 0.0
        measuring = False

        async def worker() -> None:
            nonlocal errors
            while time.perf_counter() < stop_at:
                latency, _, _, ok = await _one(client, arm.url, arm.headers, body)
                if measuring:
                    latencies.append(latency)
                    errors += 0 if ok else 1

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
    } | ({"latencies": latencies} if keep else {})


async def throughput_multi(
    arm: Arm, out: Path, warmup_s: float, duration_s: float, mask: int
) -> dict[str, Any]:
    """Closed loop at 64 concurrent requests spread over LOAD_PROCESSES load processes."""
    per = 64 // LOAD_PROCESSES
    spec = json.dumps(
        asdict(arm) | {"concurrency": per, "warmup": warmup_s, "duration": duration_s}
    )
    workers = [
        subprocess.Popen(
            [sys.executable, __file__, "--throughput-worker", spec],
            stdout=subprocess.PIPE,
            cwd=ROOT,
        )
        for _ in range(LOAD_PROCESSES)
    ]
    for worker in workers:
        _pin_tree(worker.pid, mask)
    timeout = duration_s + warmup_s + 120
    parts = [json.loads(worker.communicate(timeout=timeout)[0]) for worker in workers]
    latencies = np.array([v for part in parts for v in part["latencies"]])
    elapsed = max(part["duration_s"] for part in parts)
    (out / f"throughput_{arm.name}.json").write_text(json.dumps(parts), encoding="utf-8")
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
    print(json.dumps(result))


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
        try:
            async with client.stream("POST", arm.url, headers=arm.headers, json=body) as response:
                if response.status_code != 200:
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
        except httpx.HTTPError:
            return False, 0.0, 0.0
        end = time.perf_counter()
        ok = done and "".join(content) == expected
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
        for arm in ("direct", "gateway"):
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
async def _ensure_stream_deployment(owner_url: str) -> None:
    """A global mock deployment with 50 ms per token for the concurrent-streams run."""
    connection = await asyncpg.connect(owner_url)
    try:
        existing = await connection.fetchval(
            "SELECT id FROM nexus.model_deployment WHERE tenant_id IS NULL AND alias = $1",
            STREAM_ALIAS,
        )
        if existing is None:
            deployment_id = uuid.uuid4()
            await connection.execute(
                "INSERT INTO nexus.model_deployment (id, alias, provider, upstream_model, "
                "endpoint, privacy_tier, region, context_window, max_output_tokens, "
                "allow_private_network) VALUES ($1, $2, 'openai_compatible', "
                "'mock-echo:tpot=50', $3, 'restricted', 'local', 32000, 4096, true)",
                deployment_id,
                STREAM_ALIAS,
                f"http://127.0.0.1:{MOCK_PORT}/v1",
            )
            await connection.execute(
                "INSERT INTO nexus.price (deployment_id, effective_from, input_per_mtok, "
                "output_per_mtok) VALUES ($1, now() - interval '1 day', 1.0, 2.0)",
                deployment_id,
            )
    finally:
        await connection.close()


async def run(args: argparse.Namespace) -> Path:  # noqa: PLR0915 (one linear protocol script)
    sha = _git("rev-parse", "HEAD")
    dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
    if dirty and not args.allow_dirty:
        msg = "refusing to run on a dirty tree (commit first, or --allow-dirty for a smoke run)"
        raise SystemExit(msg)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    kind = "smoke" if args.smoke or dirty else "m1-overhead"
    # Smoke and dirty-tree runs go to the git-ignored scratch area, never to results/.
    parent = "scratch" if kind == "smoke" else "results"
    out = ROOT / "benchmarks" / parent / f"{kind}-{stamp}-{sha[:8]}"
    out.mkdir(parents=True)

    owner_url, admin_token = os.environ["NEXUS_OWNER_DATABASE_URL"], os.environ["NEXUS_ADMIN_TOKEN"]
    await _ensure_stream_deployment(owner_url)
    cpus = os.cpu_count() or 1
    gateway_mask, other_mask = 0xF, ((1 << cpus) - 1) & ~0xF
    env = dict(os.environ)
    env |= {
        "NEXUS_GATEWAY_PORT": str(args.gateway_port),
        "NEXUS_ADMIN_PORT": str(args.admin_port),
        "NEXUS_USAGE_SPILL_DIR": str(out / "spill"),
        "PYTHONHASHSEED": "0",
    }
    mock = _start(
        ["-m", "uvicorn", "nexus.providers.mock:create_app", "--factory", "--host", "127.0.0.1",
         "--port", str(MOCK_PORT), "--workers", str(MOCK_WORKERS), "--log-level", "warning",
         "--no-access-log"],
        env,
        out / "mock.log",
    )  # fmt: skip
    gateway = _start(["-m", "nexus.serve"], env, out / "gateway.log")
    try:
        gw = f"http://127.0.0.1:{args.gateway_port}"
        admin = f"http://127.0.0.1:{args.admin_port}"
        await _wait_http(f"{gw}/readyz")
        await _wait_http(f"http://127.0.0.1:{MOCK_PORT}/v1/chat/completions")
        # Pinned once every process of each tree exists.
        pinned = {
            "gateway_pids": _pin_tree(gateway.pid, gateway_mask),
            "mock_pids": _pin_tree(mock.pid, other_mask),
            "loadgen_pid": os.getpid(),
        }
        _pin(os.getpid(), other_mask)
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{admin}/admin/v1/tenants/00000000-0000-4000-8000-000000000001/keys",
                headers={"authorization": f"Bearer {admin_token}"},
                json={},
            )
            response.raise_for_status()
            key = response.json()["key"]
        arms = [
            Arm("direct", f"http://127.0.0.1:{MOCK_PORT}/v1/chat/completions", {}, "mock-echo"),
            Arm("gateway", f"{gw}/v1/chat/completions", {"authorization": f"Bearer {key}"},
                "mock/echo"),
        ]  # fmt: skip
        blocks, size, warmup = (2, 20, 10) if args.smoke else (10, 200, 200)
        print("latency, concurrency 1", flush=True)
        samples = await latency_runs(arms, 1, blocks, size, warmup)
        print("latency, concurrency 16", flush=True)
        samples += await latency_runs(arms, 16, blocks, size, warmup)
        duration, warm = (3.0, 1.0) if args.smoke else (30.0, 5.0)
        print("throughput", flush=True)
        tput = [await throughput_multi(arm, out, warm, duration, other_mask) for arm in arms]
        print("concurrent streams", flush=True)
        stream_arm = Arm("gateway", arms[1].url, arms[1].headers, STREAM_ALIAS)
        streams = await concurrent_streams(
            stream_arm, streams=50 if args.smoke else 500, tokens=100
        )
        async with httpx.AsyncClient() as client:
            metrics = (await client.get(f"{admin}/metrics")).text
        peak_rss = max((_peak_rss(pid) or 0) for pid in _descendants(gateway.pid))
    finally:
        _stop(gateway)
        _stop(mock)

    with (out / "raw.csv").open("w", encoding="utf-8") as handle:
        handle.write(",".join(Sample.__dataclass_fields__) + "\n")
        for s in samples:
            handle.write(",".join(str(v) for v in asdict(s).values()) + "\n")
    (out / "gateway_metrics.txt").write_text(metrics, encoding="utf-8")
    latency = summarise(samples)
    summary: dict[str, Any] = {
        "protocol": "benchmarks/protocols/m1_overhead.md",
        "smoke": kind == "smoke",
        "latency": latency,
        "throughput": tput,
        "concurrent_streams": streams | {"gateway_peak_working_set_bytes": peak_rss},
    }
    small = next(
        r for r in latency if (r["concurrency"], r["profile"], r["stream"]) == (1, "small", False)
    )
    summary["verdicts"] = {
        "NF-1": small["overhead_p50"]["point_ms"] <= 5 and small["overhead_p99"]["point_ms"] <= 20,
        "NF-3_non_streaming": tput[1]["rps"] >= 300 and tput[1]["errors"] == 0,
        "NF-3_streams": streams["completed_ok"] == streams["streams"] and streams["streams"] >= 500,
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
        "mock": f"uvicorn with {MOCK_WORKERS} workers (both arms)",
        "seed": SEED,
        "bootstrap": BOOTSTRAP,
    }
    (out / "environment.json").write_text(json.dumps(environment, indent=2), encoding="utf-8")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="tiny run to check the harness")
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--gateway-port", type=int, default=18080)
    parser.add_argument("--admin-port", type=int, default=18081)
    parser.add_argument("--throughput-worker", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.throughput_worker:
        _throughput_worker(args.throughput_worker)
        return
    out = asyncio.run(run(args))
    print(json.dumps(json.loads((out / "summary.json").read_text())["verdicts"]))
    print(out)


if __name__ == "__main__":
    main()
