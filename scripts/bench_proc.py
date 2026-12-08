"""Process lifecycle for the benchmark harness: ports, readiness, identity, cleanup, workers.

Written after Deviation 2 of ``benchmarks/protocols/m1h_streaming.md``: an aborted run left its
gateway running, the next run's gateway failed to bind the same fixed port, and the next run's
readiness probe accepted the orphan's answer. The rules here:

* every server gets a freshly allocated port, and a server is ready only when its own process
  tree owns the listening socket *and* it answers HTTP; if it exits first, the run aborts;
* every child is registered with a :class:`Supervisor` and stopped (whole tree) on any exit
  path, and on Windows also belongs to a job object that kills it if the harness dies;
* load workers return results through files and are checked for exit code, timeout and a
  parseable result, with their stderr kept for diagnostics.
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

import httpx

IS_WINDOWS = sys.platform == "win32"


class HarnessError(RuntimeError):
    """The benchmark cannot produce a valid measurement; the run must abort."""


# Ports ---------------------------------------------------------------------------------------
def free_ports(count: int) -> list[int]:
    """Distinct currently free loopback ports (sockets held open together, then released).

    A port can still be taken between release and the server's bind; the ownership check in
    :meth:`Supervisor.wait_ready` turns that race into an abort instead of a wrong measurement.
    """
    sockets = []
    try:
        for _ in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            sockets.append(s)
        return [s.getsockname()[1] for s in sockets]
    finally:
        for s in sockets:
            s.close()


def listening_pids(port: int) -> set[int]:
    """PIDs with a listening TCP socket on ``port`` (any local address)."""
    if IS_WINDOWS:
        output = "".join(
            subprocess.run(
                ["netstat", "-ano", "-p", proto], capture_output=True, text=True, check=True
            ).stdout
            for proto in ("TCP", "TCPv6")
        )
        pids = set()
        for line in output.splitlines():
            parts = line.split()
            if (
                len(parts) == 5
                and parts[3] == "LISTENING"
                and parts[1].rsplit(":", 1)[-1] == str(port)
            ):
                pids.add(int(parts[4]))
        return pids
    output = subprocess.run(
        ["ss", "-Htlnp", f"sport = :{port}"], capture_output=True, text=True, check=False
    ).stdout
    return {int(chunk.split(",")[0]) for chunk in output.split("pid=")[1:]}


# Process trees -------------------------------------------------------------------------------
def descendants(pid: int) -> list[int]:
    """``pid`` and all its live descendants."""
    parents = _parent_table()
    tree, frontier = [pid], [pid]
    while frontier:
        current = frontier.pop()
        for child, parent in parents.items():
            if parent == current and child not in tree:
                tree.append(child)
                frontier.append(child)
    return tree


def _parent_table() -> dict[int, int]:
    if not IS_WINDOWS:
        table = {}
        for proc in Path("/proc").iterdir():
            if proc.name.isdigit():
                try:
                    stat = (proc / "stat").read_text()
                except OSError:
                    continue
                table[int(proc.name)] = int(stat.rsplit(")", 1)[1].split()[1])
        return table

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
    if snapshot in (None, ctypes.c_void_p(-1).value):
        msg = "CreateToolhelp32Snapshot failed; cannot walk process trees"
        raise HarnessError(msg)
    parents: dict[int, int] = {}
    entry = Entry()
    entry.size = ctypes.sizeof(Entry)
    more = kernel32.Process32First(ctypes.c_void_p(snapshot), ctypes.byref(entry))
    while more:
        parents[int(entry.pid)] = int(entry.parent)
        more = kernel32.Process32Next(ctypes.c_void_p(snapshot), ctypes.byref(entry))
    kernel32.CloseHandle(ctypes.c_void_p(snapshot))
    return parents


def pid_alive(pid: int) -> bool:
    if IS_WINDOWS:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined,unused-ignore]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def kill_tree(pids: Sequence[int]) -> None:
    for pid in reversed(list(pids)):
        if not pid_alive(pid):
            continue
        if IS_WINDOWS:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False
            )
        else:
            try:
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except ProcessLookupError:
                continue  # exited between the liveness check and the kill


_JOB: int | None = None


def kill_children_with_this_process() -> bool:
    """Windows: put this process in a kill-on-close job object.

    Every process started afterwards inherits the job, so if the harness exits for any reason
    (including being killed without a chance to run ``finally``), Windows kills all of them.
    Returns whether the job is in place. Elsewhere children are stopped by the Supervisor only.
    """
    global _JOB  # noqa: PLW0603 (one job per process, kept open for its lifetime)
    if not IS_WINDOWS:
        return False
    if _JOB is not None:
        return True

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]  # fmt: skip

    class IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]  # fmt: skip

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined,unused-ignore]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return False
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = kernel32.SetInformationJobObject(
        ctypes.c_void_p(job), 9, ctypes.byref(limits), ctypes.sizeof(limits)
    ) and kernel32.AssignProcessToJobObject(
        ctypes.c_void_p(job), ctypes.c_void_p(kernel32.GetCurrentProcess())
    )
    if not ok:
        kernel32.CloseHandle(ctypes.c_void_p(job))
        return False
    _JOB = job  # never closed explicitly: closing it is what kills the children
    return True


def raise_on_termination_signals() -> None:
    """Turn SIGTERM/SIGBREAK into KeyboardInterrupt so ``finally`` blocks stop the children."""

    def handler(signum: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt(f"signal {signum}")

    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handler)


# Supervisor ----------------------------------------------------------------------------------
@dataclass
class Managed:
    name: str
    process: subprocess.Popen[bytes]
    log: Path
    ports: tuple[int, ...] = ()
    known_tree: set[int] = field(default_factory=set)

    def tree(self) -> set[int]:
        current = set(descendants(self.process.pid)) if self.alive() else set()
        self.known_tree |= current
        return current

    def alive(self) -> bool:
        return self.process.poll() is None

    def log_tail(self, lines: int = 15) -> str:
        try:
            text = self.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return "\n".join(text.splitlines()[-lines:])


class Supervisor:
    """Owns every child process of a run; stops them all on exit, whatever the exit path."""

    def __init__(self, *, cwd: Path, python: str = sys.executable) -> None:
        self._cwd = cwd
        self._python = python
        self.children: list[Managed] = []

    def __enter__(self) -> Supervisor:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop_all()

    def start(
        self,
        name: str,
        args: Sequence[str],
        env: dict[str, str],
        log: Path,
        *,
        ports: Sequence[int] = (),
    ) -> Managed:
        handle = log.open("wb")
        try:
            process = subprocess.Popen(
                [self._python, *args],
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                cwd=self._cwd,
                start_new_session=not IS_WINDOWS,
            )
        finally:
            handle.close()  # the child holds its own handle
        managed = Managed(name, process, log, tuple(ports))
        self.children.append(managed)
        return managed

    def stop(self, managed: Managed) -> None:
        pids = set(managed.known_tree) | managed.tree() | {managed.process.pid}
        kill_tree(sorted(pids))
        try:
            managed.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            managed.process.kill()
            managed.process.wait(timeout=5)
        leftovers = [pid for pid in pids if pid_alive(pid)]
        if leftovers:
            kill_tree(leftovers)
            deadline = time.monotonic() + 10
            while leftovers and time.monotonic() < deadline:
                time.sleep(0.1)
                leftovers = [pid for pid in leftovers if pid_alive(pid)]
            if leftovers:
                msg = f"{managed.name}: processes survived stopping: {sorted(leftovers)}"
                raise HarnessError(msg)

    def stop_all(self) -> None:
        errors = []
        for managed in reversed(self.children):
            try:
                self.stop(managed)
            except Exception as error:
                errors.append(f"{managed.name}: {error!r}")
        self.children.clear()
        if errors:
            msg = "failed to stop: " + "; ".join(errors)
            raise HarnessError(msg)

    def check_identity(self, managed: Managed) -> None:
        """Abort unless ``managed`` is alive and its own tree owns every one of its ports."""
        if not managed.alive():
            msg = (
                f"{managed.name} exited with code {managed.process.returncode}; "
                f"log tail:\n{managed.log_tail()}"
            )
            raise HarnessError(msg)
        tree = managed.tree()
        for port in managed.ports:
            owners = listening_pids(port)
            if not owners:
                msg = f"{managed.name}: nothing listens on port {port}"
                raise HarnessError(msg)
            foreign = owners - tree
            if foreign:
                msg = (
                    f"{managed.name}: port {port} is held by foreign process(es) "
                    f"{sorted(foreign)}, not by its own tree {sorted(tree)}"
                )
                raise HarnessError(msg)

    async def wait_ready(
        self, managed: Managed, url: str, *, timeout: float = 30.0, ok_below: int = 500
    ) -> None:
        """Ready = still alive, its own tree owns its ports, and ``url`` answers < ok_below."""
        deadline = time.monotonic() + timeout
        last_error = ""
        async with httpx.AsyncClient(timeout=5) as client:
            while time.monotonic() < deadline:
                if not managed.alive():
                    self.check_identity(managed)  # raises with the exit code and log tail
                try:
                    status = (await client.get(url)).status_code
                    if status < ok_below:
                        self.check_identity(managed)
                        return
                    last_error = f"HTTP {status}"
                except httpx.HTTPError as error:
                    last_error = type(error).__name__
                await _sleep(0.2)
        msg = f"{managed.name} not ready at {url} within {timeout:.0f}s ({last_error})"
        raise HarnessError(msg)

    async def check_healthy(self, managed: Managed, url: str) -> None:
        self.check_identity(managed)
        async with httpx.AsyncClient(timeout=5) as client:
            try:
                status = (await client.get(url)).status_code
            except httpx.HTTPError as error:
                msg = f"{managed.name} health check failed: {type(error).__name__}"
                raise HarnessError(msg) from error
        if status >= 500:
            msg = f"{managed.name} unhealthy: HTTP {status}"
            raise HarnessError(msg)

    def run_workers(
        self,
        name: str,
        commands: Sequence[Sequence[str]],
        result_files: Sequence[Path],
        log_dir: Path,
        *,
        timeout: float,
        env: dict[str, str] | None = None,
        on_start: Callable[[Managed], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Run worker processes to completion and return their JSON results.

        Aborts with diagnostics (exit code, stderr tail) if any worker times out, exits non-zero
        or leaves no parseable result; the remaining workers are stopped.
        """
        workers = []
        for index, (command, result) in enumerate(zip(commands, result_files, strict=True)):
            result.unlink(missing_ok=True)
            managed = self.start(
                f"{name}[{index}]",
                command,
                env or dict(os.environ),
                log_dir / f"{name}_{index}.log",
            )
            workers.append((managed, result))
            if on_start is not None:
                on_start(managed)
        deadline = time.monotonic() + timeout
        results = []
        try:
            for managed, result in workers:
                remaining = max(0.1, deadline - time.monotonic())
                try:
                    code = managed.process.wait(timeout=remaining)
                except subprocess.TimeoutExpired as error:
                    msg = f"{managed.name} did not finish within {timeout:.0f}s"
                    raise HarnessError(msg) from error
                if code != 0:
                    msg = f"{managed.name} exited with code {code}; log tail:\n{managed.log_tail()}"
                    raise HarnessError(msg)
                try:
                    results.append(json.loads(result.read_text(encoding="utf-8")))
                except (OSError, ValueError) as error:
                    msg = (
                        f"{managed.name} left no valid result ({type(error).__name__}); "
                        f"log tail:\n{managed.log_tail()}"
                    )
                    raise HarnessError(msg) from error
        finally:
            stop_errors = []
            for managed, _ in workers:
                if managed in self.children:
                    self.children.remove(managed)
                    try:
                        self.stop(managed)
                    except Exception as error:
                        stop_errors.append(f"{managed.name}: {error!r}")
            if stop_errors:
                # Raised from inside finally: a primary error, if any, stays as __context__.
                msg = "failed to stop workers: " + "; ".join(stop_errors)
                raise HarnessError(msg)
        return results


async def _sleep(seconds: float) -> None:
    import asyncio  # noqa: PLC0415 (keeps the module importable without an event loop)

    await asyncio.sleep(seconds)


# Progress ------------------------------------------------------------------------------------
class Progress:
    """Stage-level progress on the console and in ``progress.jsonl``."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._started = time.monotonic()

    def event(self, stage: str, status: str, **detail: object) -> None:
        record = {
            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "elapsed_s": round(time.monotonic() - self._started, 1),
            "stage": stage,
            "status": status,
        } | detail
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        extra = " ".join(f"{k}={v}" for k, v in detail.items())
        print(
            f"[{record['utc']} +{record['elapsed_s']}s] {stage}: {status} {extra}".rstrip(),
            flush=True,
        )
