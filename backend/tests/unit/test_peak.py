"""scripts/dev/peak.py: a command's peak memory with its child processes (owner, 2026-11-27)."""

import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

PEAK = Path(__file__).resolve().parents[3] / "scripts" / "dev" / "peak.py"
# The development scripts are not in the published tree (.gitattributes), where this file is.
pytestmark = pytest.mark.skipif(not PEAK.is_file(), reason="scripts/dev is not published")
# A parent that starts a child holding about 150 MB for five seconds (a sample can take one),
# then exits with 3.
HOLD = "x = bytearray(150 * 1024 * 1024)\nfor i in range(0, len(x), 4096): x[i] = 1\nimport time; time.sleep(5)"
PARENT = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {HOLD!r}]); sys.exit(3)"


def test_it_reports_the_child_processes_memory_and_passes_the_exit_code(tmp_path: Path) -> None:
    out = tmp_path / "peaks.jsonl"
    res = subprocess.run(
        [sys.executable, str(PEAK), "--every", "0.3", "--out", str(out), "--", sys.executable, "-c", PARENT],
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert res.returncode == 3
    assert res.stderr.startswith("peak memory: 0."), res.stderr
    seen = json.loads(out.read_text())
    assert 140_000 < seen["kb"] < 600_000  # the child's 150 MB, with two interpreters
    assert seen["processes"] >= 2 and seen["took_s"] >= 5


def test_sizes_as_top_prints_them() -> None:
    spec = importlib.util.spec_from_file_location("peak", PEAK)
    assert spec is not None and spec.loader is not None
    peak = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(peak)
    assert [peak.top_kb(x) for x in ("1903M", "12K+", "2G-", "512B", "N/A")] == [
        1903 * 1024, 12, 2 * 1024 * 1024, 0, 0
    ]  # fmt: skip


def test_a_stop_ends_the_command_it_measures(tmp_path: Path) -> None:
    """Stopped alone, it left its command running, unmeasured and (under heavy.sh) after
    the heavy lock was gone (review of #757)."""
    pidfile = tmp_path / "pid"
    job = f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    run = subprocess.Popen(
        [sys.executable, str(PEAK), "--", sys.executable, "-c", job], stderr=subprocess.DEVNULL
    )
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.1)
    pid = int(pidfile.read_text())
    run.send_signal(signal.SIGTERM)
    assert run.wait(20) == 143
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        raise AssertionError("the measured command was left running")


def test_a_command_ended_by_a_signal_gives_the_shells_code_for_it() -> None:
    res = subprocess.run(
        [sys.executable, str(PEAK), "--", sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"],
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert res.returncode == 143
