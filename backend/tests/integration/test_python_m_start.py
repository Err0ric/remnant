"""`python -m app.main` starts the whole server. The `__main__` block sat above the last
function of the module, so the server ran without it and every Microsoft 365 rollup pass
failed with a NameError."""

import ast
import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

import app.main


def test_nothing_in_the_module_comes_after_the_main_block() -> None:
    last = ast.parse(Path(app.main.__file__).read_text(encoding="utf-8")).body[-1]
    assert isinstance(last, ast.If) and "__main__" in ast.unparse(last.test)


def test_python_m_app_main_binds_and_its_first_jobs_run(tmp_path: Path) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(app.main.__file__).parents[1]),
        "PYTHONUNBUFFERED": "1",
        "APP__PATHS__DATA_DIR": str(tmp_path / "data"),
        "APP__SERVER__PORT": str(port),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.main"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    watchdog = threading.Timer(120, proc.kill)  # a start that hangs fails, not the run
    watchdog.start()
    try:
        lines: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:  # ends when the server does
            lines.append(line)
            if "ingest.positions_taken" in line:  # logged once the start-up jobs have run
                proc.send_signal(signal.SIGTERM)
    finally:
        watchdog.cancel()
        proc.kill()
        proc.wait()
    out = "".join(lines)
    assert f"listening on http://127.0.0.1:{port}\n" in out, out
    assert "ingest.positions_taken" in out, out
    assert "NameError" not in out and "m365_rollup.failed" not in out, out
