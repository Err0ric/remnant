"""A stopped run cleans up after itself (owner, 2026-11-27). Standard library only."""

from __future__ import annotations

import signal
import sys


def exit_on_term() -> None:
    """Turn SIGTERM (a stopped task, `kill`, a closed session) into SystemExit, so `finally`
    blocks and `with` exits run: the servers a script started stop and its Chromium closes.
    Without it Python ends at once and they stay behind, holding their memory (a bench
    server was found still running ten days after its run was stopped)."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
