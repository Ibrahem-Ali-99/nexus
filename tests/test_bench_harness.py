"""Regression tests for the benchmark harness's process lifecycle (m1h_streaming.md, Deviation 2).

They reproduce the failure that invalidated a baseline run: a server that cannot bind its port
while another process answers on it, a worker that exits without output, and children left
running after the harness stops. Real processes and sockets, no mocks of the OS.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import bench_overhead
import bench_proc
from bench_proc import HarnessError, Progress, Supervisor

pytestmark = pytest.mark.anyio

PY = sys.executable
ENV = dict(os.environ)
SERVE = ["-m", "http.server", "--bind", "127.0.0.1"]


def _wait_listening(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    pytest.fail(f"port {port} never opened")


def _wait_dead(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not bench_proc.pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def foreign_server(tmp_path: Path) -> Iterator[int]:
    """An HTTP server the harness did not start (the orphan of Deviation 2)."""
    [port] = bench_proc.free_ports(1)
    process = subprocess.Popen([PY, *SERVE, str(port)], cwd=tmp_path, stdout=subprocess.DEVNULL,  # noqa: S603
                               stderr=subprocess.DEVNULL)  # fmt: skip
    try:
        _wait_listening(port)
        yield port
    finally:
        process.kill()
        process.wait(timeout=10)


def test_free_ports_are_distinct_and_bindable() -> None:
    ports = bench_proc.free_ports(5)
    assert len(set(ports)) == 5
    for port in ports:
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))


BIND_WITHOUT_REUSE = (
    "import socket, sys; s = socket.socket(); "
    "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(); __import__('time').sleep(60)"
)


async def test_server_that_cannot_bind_while_another_answers_aborts(
    tmp_path: Path, foreign_server: int
) -> None:
    """The exact Deviation 2 failure: our server fails to bind and exits; a foreign one keeps
    answering on the port. The run must abort on our exit, never accept the foreign answer."""
    with Supervisor(cwd=tmp_path) as supervisor:
        ours = supervisor.start("ours", ["-c", BIND_WITHOUT_REUSE, str(foreign_server)], ENV,
                                tmp_path / "ours.log", ports=(foreign_server,))  # fmt: skip
        ours.process.wait(timeout=30)  # our server is gone; only the foreign one answers
        with pytest.raises(HarnessError, match=r"exited with code 1[\s\S]*OSError"):
            await supervisor.wait_ready(ours, f"http://127.0.0.1:{foreign_server}/", timeout=10)


async def test_live_process_that_does_not_own_its_port_aborts(
    tmp_path: Path, foreign_server: int
) -> None:
    """Even if our process stays alive, an answer from a foreign listener is never accepted."""
    with Supervisor(cwd=tmp_path) as supervisor:
        idle = supervisor.start("idle", ["-c", "import time; time.sleep(60)"], ENV,
                                tmp_path / "idle.log", ports=(foreign_server,))  # fmt: skip
        with pytest.raises(HarnessError, match="foreign"):
            await supervisor.wait_ready(idle, f"http://127.0.0.1:{foreign_server}/", timeout=10)


async def test_own_server_becomes_ready(tmp_path: Path) -> None:
    [port] = bench_proc.free_ports(1)
    with Supervisor(cwd=tmp_path) as supervisor:
        server = supervisor.start("server", [*SERVE, str(port)], ENV, tmp_path / "s.log",
                                  ports=(port,))  # fmt: skip
        await supervisor.wait_ready(server, f"http://127.0.0.1:{port}/", timeout=15)
        await supervisor.check_healthy(server, f"http://127.0.0.1:{port}/")
        pid = server.process.pid
    assert _wait_dead(pid)


async def test_startup_failure_aborts_fast_with_exit_code_and_log(tmp_path: Path) -> None:
    [port] = bench_proc.free_ports(1)
    began = time.monotonic()
    with Supervisor(cwd=tmp_path) as supervisor:
        broken = supervisor.start(
            "broken", ["-c", "import sys; print('bind failed: boom'); sys.exit(3)"], ENV,
            tmp_path / "b.log", ports=(port,),
        )  # fmt: skip
        with pytest.raises(HarnessError, match=r"code 3[\s\S]*bind failed: boom"):
            await supervisor.wait_ready(broken, f"http://127.0.0.1:{port}/", timeout=30)
    assert time.monotonic() - began < 10  # aborts on exit, not at the readiness timeout


async def test_server_crash_between_stages_is_detected(tmp_path: Path) -> None:
    [port] = bench_proc.free_ports(1)
    with Supervisor(cwd=tmp_path) as supervisor:
        server = supervisor.start("server", [*SERVE, str(port)], ENV, tmp_path / "s.log",
                                  ports=(port,))  # fmt: skip
        await supervisor.wait_ready(server, f"http://127.0.0.1:{port}/", timeout=15)
        bench_proc.kill_tree(bench_proc.descendants(server.process.pid))
        server.process.wait(timeout=10)
        with pytest.raises(HarnessError, match="exited"):
            await supervisor.check_healthy(server, f"http://127.0.0.1:{port}/")


WRITE_RESULT = "import json, sys; open(sys.argv[1], 'w').write(json.dumps({'ok': 1}))"


def test_workers_return_results_and_failures_are_diagnosed(tmp_path: Path) -> None:
    results = [tmp_path / f"r{i}.json" for i in range(2)]
    with Supervisor(cwd=tmp_path) as supervisor:
        parts = supervisor.run_workers(
            "good", [["-c", WRITE_RESULT, str(r)] for r in results], results, tmp_path, timeout=30
        )
        assert parts == [{"ok": 1}, {"ok": 1}]
        # Exit 0 but no result file: the case that used to raise JSONDecodeError.
        with pytest.raises(HarnessError, match="left no valid result"):
            supervisor.run_workers("silent", [["-c", "pass"]], results[:1], tmp_path, timeout=30)
        with pytest.raises(HarnessError, match=r"exited with code 2[\s\S]*worker exploded"):
            supervisor.run_workers(
                "crash",
                [["-c", "import sys; sys.stderr.write('worker exploded'); sys.exit(2)"]],
                results[:1],
                tmp_path,
                timeout=30,
            )
        results[0].write_text("not json", encoding="utf-8")
        with pytest.raises(HarnessError, match="left no valid result"):
            supervisor.run_workers(
                "garbage",
                [["-c", "open(__import__('sys').argv[1], 'w').write('{')", str(results[0])]],
                results[:1],
                tmp_path,
                timeout=30,
            )
        assert supervisor.children == []  # finished and failed workers are not left behind


def test_hung_worker_times_out_and_is_killed(tmp_path: Path) -> None:
    started: list[int] = []
    with Supervisor(cwd=tmp_path) as supervisor:
        began = time.monotonic()
        with pytest.raises(HarnessError, match="did not finish"):
            supervisor.run_workers(
                "hung", [["-c", "import time; time.sleep(120)"]], [tmp_path / "h.json"],
                tmp_path, timeout=2, on_start=lambda m: started.append(m.process.pid),
            )  # fmt: skip
        assert time.monotonic() - began < 30
    assert _wait_dead(started[0])


SPAWN_GRANDCHILD = (
    "import subprocess, sys, time; "
    "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
    "open(sys.argv[1], 'w').write(str(c.pid)); time.sleep(120)"
)


def test_children_and_grandchildren_are_stopped_when_the_run_fails(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    started: list[bench_proc.Managed] = []

    def failing_run() -> None:
        with Supervisor(cwd=tmp_path) as supervisor:
            child = supervisor.start("parent", ["-c", SPAWN_GRANDCHILD, str(pid_file)], ENV,
                                     tmp_path / "p.log")  # fmt: skip
            started.append(child)
            deadline = time.monotonic() + 15
            while not pid_file.exists() or not pid_file.read_text():
                assert time.monotonic() < deadline
                time.sleep(0.05)
            child.tree()  # remember the tree while it is alive
            msg = "stage failed"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="stage failed"):
        failing_run()
    assert _wait_dead(started[0].process.pid)
    assert _wait_dead(int(pid_file.read_text()))


HARNESS_WITH_JOB = (
    "import subprocess, sys, time; sys.path.insert(0, sys.argv[2]); import bench_proc; "
    "assert bench_proc.kill_children_with_this_process(); "
    "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
    "open(sys.argv[1], 'w').write(str(c.pid)); time.sleep(120)"
)


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")
def test_children_die_when_the_harness_is_killed_without_cleanup(tmp_path: Path) -> None:
    """The orphan source of Deviation 2: the harness killed before its ``finally`` ran."""
    pid_file = tmp_path / "child.pid"
    scripts = str(Path(bench_proc.__file__).parent)
    harness = subprocess.Popen([PY, "-c", HARNESS_WITH_JOB, str(pid_file), scripts])  # noqa: S603
    deadline = time.monotonic() + 15
    while not pid_file.exists() or not pid_file.read_text():
        assert harness.poll() is None, "helper harness exited early"
        assert time.monotonic() < deadline
        time.sleep(0.05)
    child = int(pid_file.read_text())
    assert bench_proc.pid_alive(child)
    harness.kill()  # TerminateProcess on the harness only: no tree kill, no finally
    harness.wait(timeout=10)
    assert _wait_dead(child)


def test_progress_is_recorded_per_stage(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    progress = Progress(tmp_path / "progress.jsonl")
    progress.event("latency_c1", "start")
    progress.event("latency_c1", "done", cells=4)
    lines = [json.loads(x) for x in (tmp_path / "progress.jsonl").read_text().splitlines()]
    assert [(x["stage"], x["status"]) for x in lines] == [
        ("latency_c1", "start"),
        ("latency_c1", "done"),
    ]
    assert lines[1]["cells"] == 4
    assert "latency_c1: done cells=4" in capsys.readouterr().out


def test_aborted_run_leaves_results_and_records_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bench_overhead, "ROOT", tmp_path)
    out = tmp_path / "benchmarks" / "results" / "m1h-streaming-x"
    out.mkdir(parents=True)
    progress = Progress(out / "progress.jsonl")
    moved = bench_overhead._abort(out, progress, "throughput_gateway", HarnessError("worker died"))
    assert not out.exists()
    assert moved == tmp_path / "benchmarks" / "scratch" / "aborted-m1h-streaming-x"
    record = json.loads((moved / "aborted.json").read_text())
    assert record == {
        "stage": "throughput_gateway",
        "error": "HarnessError",
        "message": "worker died",
    }


def test_pinning_failure_aborts_instead_of_measuring_unpinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bench_overhead, "_pin", lambda pid, mask: False)
    with pytest.raises(HarnessError, match="could not set CPU affinity"):
        bench_overhead._pin_tree(os.getpid(), 0x1)
