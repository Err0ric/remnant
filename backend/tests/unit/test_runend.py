"""A stopped script run still cleans up (owner, 2026-11-27): SIGTERM reaches `finally`,
and the speed check, the smoke test, and the README screenshots stop what they started."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"

CHILD = """
import sys, time
sys.path.insert(0, sys.argv[1])
import runend
if sys.argv[3] == "on":
    runend.exit_on_term()
try:
    print("up", flush=True)
    time.sleep(30)
finally:
    open(sys.argv[2], "w").write("cleaned")
"""


def _stopped(tmp_path: Path, mode: str) -> tuple[int, bool]:
    done = tmp_path / f"done-{mode}"
    kid = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(SCRIPTS), str(done), mode],
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    assert kid.stdout is not None and kid.stdout.readline() == "up\n"
    time.sleep(0.1)  # inside the sleep
    kid.send_signal(signal.SIGTERM)
    return kid.wait(10), done.exists()


def test_sigterm_runs_the_cleanup_and_exits_143(tmp_path: Path) -> None:
    assert _stopped(tmp_path, "on") == (143, True)


def test_without_it_python_ends_at_once(tmp_path: Path) -> None:
    assert _stopped(tmp_path, "off") == (-signal.SIGTERM, False)


SERVE = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import bench_compare as bc, runend
runend.exit_on_term()
tmp = Path(sys.argv[2])
# A server that never answers: it writes its pid and sleeps, so serve() is still waiting.
bc.BOOT = "import os, time; open(os.environ['PIDFILE'], 'w').write(str(os.getpid())); time.sleep(60)"
bc.serve(tmp, tmp, tmp, bc.free_port(), tmp / "server.log", sys.executable,
         extra={"PIDFILE": str(tmp / "pid")})
"""


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_stop_while_a_bench_server_is_still_starting_stops_that_server(tmp_path: Path) -> None:
    """The window the cleanup did not cover (review of #757): until serve() returns, its
    caller holds no server to stop, so a stop in that time left the server running."""
    (tmp_path / "backend").mkdir()
    run = subprocess.Popen([sys.executable, "-c", SERVE, str(SCRIPTS), str(tmp_path)])
    pidfile = tmp_path / "pid"
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.1)
    server = int(pidfile.read_text())
    assert _running(server)
    run.send_signal(signal.SIGTERM)
    assert run.wait(40) == 143
    for _ in range(50):
        if not _running(server):
            break
        time.sleep(0.1)
    assert not _running(server)


def test_smoke_ends_its_browser_children_when_it_is_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sys.path.insert(0, str(SCRIPTS))
    import smoke

    kids: list[subprocess.Popen[bytes]] = []
    real = subprocess.Popen

    class Stopped(real):  # type: ignore[type-arg]  # a child whose wait is cut short by the stop
        def communicate(self, *a: object, **k: object) -> tuple[bytes, bytes]:
            raise SystemExit(143)

    def child(*a: object, **k: object) -> subprocess.Popen[bytes]:
        kids.append(Stopped(["sleep", "60"]))
        return kids[-1]

    monkeypatch.setattr(smoke.subprocess, "Popen", child)
    with pytest.raises(SystemExit):
        smoke.parallel("http://127.0.0.1:9", [])
    monkeypatch.undo()
    assert len(kids) == len(smoke.ROLES)
    assert [k.wait(5) for k in kids] == [-signal.SIGTERM] * len(kids)


@pytest.mark.parametrize(
    ("script", "argv"),
    [
        ("smoke.py", ["--lake", "/nonexistent"]),  # ends at once: no lake there
        ("screenshots/capture.py", ["--url", "http://127.0.0.1:9"]),  # ends at once: no server
    ],
)
def test_the_browser_scripts_turn_a_stop_into_their_cleanup(script: str, argv: list[str]) -> None:
    """Each script's main() runs far enough to end by itself; by then a stop must already
    mean SystemExit, or its server and stand-in model would be left running."""
    probe = (
        "import runpy, signal, sys\n"
        "sys.argv = [sys.argv[1], *sys.argv[2:]]\n"
        "try:\n"
        "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
        "except SystemExit:\n"
        "    pass\n"
        "print('handler', signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, None))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe, str(SCRIPTS / script), *argv],
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert out.stdout.strip().endswith("handler True"), out.stdout + out.stderr
