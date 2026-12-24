"""What ingest last saw for each source (SPEC 3.5), behind the Sources, Overview, and
Health pages; and the interfaces ingest reports stops and fallbacks through."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


@dataclass(frozen=True, slots=True)
class SourceStatus:
    """What the last pass saw for one source. In memory; resets on restart."""

    files: int = 0
    last_pass_at: datetime | None = None
    last_event_at: datetime | None = None
    events_last_pass: int = 0
    events_since_start: int = 0
    error: str | None = None
    # EVTX records that could not be read, from the latest read of each file the source
    # lists now. Replaced on each read, never added up: a missing record just past the
    # checkpoint is looked for again on the next pass and would be counted twice.
    records_skipped: int = 0
    # .evtx files shorter than their header says, still inside SHORT_EVTX_GRACE.
    files_waiting: int = 0
    # Loki and API sources: how far the read position is behind now, in seconds.
    behind_s: float | None = None
    # API sources: feeds that failed while others worked (a missing license, a scope).
    warnings: tuple[str, ...] = ()
    # API sources: the next poll after errors or a provider's request to slow down.
    retry_at: datetime | None = None
    # Event times look this many hours off (positive: early), steadily (ingest/skew.py).
    time_offset_h: float | None = None
    # Files this source lists that another source reads (one reader per file, D273), as
    # (file name, that source, whether both are equally specific), from the last pass; and
    # that source when it reads every file this one lists, so this one stores nothing: a
    # state of its own, not a problem, and no quiet alert.
    shared: tuple[tuple[str, str, bool], ...] = ()
    read_by: str | None = None


SourceState = Literal["waiting", "reading", "error", "disabled"]


def source_state(enabled: bool, st: SourceStatus | None) -> SourceState:
    """waiting, reading, error, or disabled: what the Sources and Overview pages show."""
    if not enabled:
        return "disabled"
    if st is not None and st.error:
        return "error"
    if st is None or st.last_pass_at is None:
        return "waiting"
    return "reading"


class Stops(Protocol):
    """Never silent (D33 as amended): `alerts.stops.DetectionStops`, set by the app."""

    def failing(self, key: str, title: str, reason: str, path: str = ...) -> None: ...
    def working(self, key: str, path: str = ...) -> None: ...
    def forget(self, prefix: str, keep: Iterable[str]) -> None: ...


class Fallbacks(Protocol):
    """ADR-0050 row 5 messages: `alerts.fallback.SourceFallbacks`, set by the app."""

    def update(
        self, source_id: str, missing: str | None, stored: int, current: str | None
    ) -> None: ...
    def forget(self, keep: Iterable[str]) -> None: ...


def fallback_error(source_id: str, template_id: str) -> str:
    """The words Health, Sources, and the start message use (ADR-0050 rows 4 and 6)."""
    return (
        f"Source {source_id} is storing events without its parser: template {template_id} is"
        " not available. Rules and searches that use its fields miss these events until"
        " they are reparsed."
    )


_EXACT = re.compile(
    r"Source [a-z0-9][a-z0-9_]{0,63} is storing events without its parser: template"
    r" [^\s:]+ is not available\. Rules and searches that use its fields miss these events"
    r" until they are reparsed\."
)


def is_fallback_error(text: str | None) -> bool:
    """Exactly the fallback text: an error that only contains the phrase (a file name in a
    "Cannot read" error, say) is not, so it is never shown unredacted or cleared by it."""
    return bool(text) and _EXACT.fullmatch(str(text)) is not None
