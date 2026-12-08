"""Minimal reproduction of the mock-server stall (benchmarks/protocols/m1h_streaming.md).

Starts the mock provider under uvicorn with N worker processes, then sends rounds of 8
concurrent short streaming requests separated by an idle gap and counts requests that get no
response within the client timeout. Usage::

    uv run python scripts/repro_mock_stall.py --workers 4 --gap 5 [--rounds 10] [--no-keepalive]
        [-- extra uvicorn args]

Writes nothing to the repository; the mock's log goes to a temporary directory.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from bench_proc import Supervisor, free_ports, kill_children_with_this_process

BODY = {
    "model": "mock-echo",
    "messages": [{"role": "user", "content": "x"}],
    "max_tokens": 4,
    "stream": True,
}
CONCURRENT = 8


async def run(args: argparse.Namespace) -> dict[str, object]:
    [port] = free_ports(1)
    out = Path(tempfile.mkdtemp(prefix="nexus-stall-"))
    command = [
        "-m", "uvicorn", "nexus.providers.mock:create_app", "--factory",
        "--host", "127.0.0.1", "--port", str(port), "--workers", str(args.workers),
        "--log-level", "warning", "--no-access-log", *args.uvicorn,
    ]  # fmt: skip
    result: dict[str, object] = {"workers": args.workers, "gap": args.gap, "rounds": args.rounds}
    counts = {"ok": 0, "stall": 0, "error": 0}
    with Supervisor(cwd=Path.cwd()) as supervisor:
        mock = supervisor.start("mock", command, dict(os.environ), out / "mock.log", ports=(port,))
        url = f"http://127.0.0.1:{port}/v1/chat/completions"
        await supervisor.wait_ready(mock, url)
        limits = httpx.Limits(max_keepalive_connections=0) if args.no_keepalive else httpx.Limits()
        async with httpx.AsyncClient(timeout=httpx.Timeout(args.timeout), limits=limits) as client:

            async def one() -> None:
                try:
                    async with client.stream("POST", url, json=BODY) as response:
                        async for _ in response.aiter_bytes():
                            pass
                    counts["ok"] += 1
                except httpx.ReadTimeout:
                    counts["stall"] += 1
                except httpx.HTTPError:
                    counts["error"] += 1

            for _ in range(args.rounds):
                await asyncio.gather(*(one() for _ in range(CONCURRENT)))
                await asyncio.sleep(args.gap)
    result |= counts
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--gap", type=float, default=5.0)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--no-keepalive", action="store_true")
    parser.add_argument("uvicorn", nargs="*", help="extra uvicorn arguments (after --)")
    args = parser.parse_args()
    kill_children_with_this_process()
    print(json.dumps(asyncio.run(run(args))))


if __name__ == "__main__":
    main()
