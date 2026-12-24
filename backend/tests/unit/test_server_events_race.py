"""The built-in source is made once when two writers start at the same moment."""

import threading
from datetime import UTC, datetime
from pathlib import Path

from app.ingest.otlp import Spool
from app.ingest.server_events import SOURCE_ID, ServerEvents
from app.ingest.sources import SourceConfig, SourceStore
from app.meta.db import MetaDB


class LookTogether(SourceStore):
    """Holds each look until a second writer has looked too (or a second has passed)."""

    both = threading.Barrier(2)

    def list(self) -> list[SourceConfig]:
        found = super().list()
        try:
            self.both.wait(timeout=1.0)
        except threading.BrokenBarrierError:  # the fix lets only one writer look at a time
            pass
        return found


def test_two_first_writers_make_the_source_once(tmp_path: Path) -> None:
    """A refusal written at once (a request thread) and the first flush (the background
    loop) both found no source and both added it; the second add raised "already exists",
    which answered the refused request 400 in place of its 401."""
    sources = LookTogether(MetaDB(tmp_path / "meta.sqlite"), [tmp_path])
    events = ServerEvents(
        Spool(tmp_path / "spool"), sources, lambda: datetime(2026, 12, 5, tzinfo=UTC)
    )
    errors: list[Exception] = []

    def write() -> None:
        try:
            events.ensure_source()
        except Exception as exc:  # collected so the assertion names it
            errors.append(exc)

    threads = [threading.Thread(target=write) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert [s.source_id for s in SourceStore.list(sources)].count(SOURCE_ID) == 1
