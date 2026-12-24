"""Tail/watch ingest (SPEC 3.5).

Polls each enabled source's files, reads only complete new lines from the last
position, and writes them through the normal pipeline. A text file's position belongs to
the file, not its name (ADR-0051, `ingest/positions.py`): a renamed file keeps it, and a
file emptied and refilled in place is read from its start with a warning.
Delivery is at-least-once: the position advances after the lake write.
"""

from dataclasses import replace
from datetime import datetime
from pathlib import Path

import structlog

from app.core.errors import ParamInvalidError, SourceRejectedError
from app.ingest.connectors import registry as api_connectors
from app.ingest.evtx_files import EvtxFiles
from app.ingest.otlp import spool_full
from app.ingest.polling import PolledSources
from app.ingest.sources import (
    SPOOL_SUFFIX,
    SourceConfig,
    display_name,
    files_for,
    path_key,
    spool_files,
)
from app.ingest.spool import SpoolFiles
from app.ingest.status import SourceStatus, is_fallback_error

log = structlog.get_logger(__name__)


class IngestService(SpoolFiles, EvtxFiles, PolledSources):
    def run_once(self) -> int:
        """One pass over every enabled source. Returns the number of events written.

        A failing source (folder removed, permissions changed) is recorded in its
        status and skipped; it never stops the other sources.
        """
        total = 0
        self._retry_stuck()  # every pass, not only when the next write comes
        self._owed_tried = False
        self._enabled = {s.source_id for s in self._sources.list() if s.enabled}
        self._handles.expire(self._clock(), self._enabled)
        self._find_holders()
        # What the path-keyed table knows and the positions do not, at each start.
        if not self._positions_copied:
            self._owed = self._take_checkpoints(start=True)
            self._positions_copied = True
            self._owed_tried = True  # just looked at every file
        before = {sid: st.events_since_start for sid, st in self.status().items()}
        missing_at_start: dict[str, bool] = {}
        for source in self._sources.list():
            if not source.enabled:
                # Turned off: no files another source reads are known now (Paused, not
                # "Read by"), so nothing stale outlives the pass that found them.
                with self._lock:
                    off = self._status.get(source.source_id)
                    if off is not None and (off.shared or off.read_by):
                        self._status[source.source_id] = replace(off, shared=(), read_by=None)
                continue
            missing_at_start[source.source_id] = self._missing_error(source) is not None
            self._maybe_missed = []
            self._skips = {}
            prev = self.status().get(source.source_id, SourceStatus())
            count, files, error = 0, 0, None
            skipped, waiting = prev.records_skipped, prev.files_waiting
            try:
                if source.kind == "loki":
                    count, behind = self._ingest_loki(source, prev)
                    now = self._clock()
                    with self._lock:
                        self._status[source.source_id] = replace(
                            prev,
                            last_pass_at=now,
                            last_event_at=now if count else prev.last_event_at,
                            events_last_pass=count,
                            events_since_start=prev.events_since_start + count,
                            error=self._missing_error(source),
                            behind_s=behind,
                        )
                    total += count
                    continue
                if source.kind in api_connectors.API_KINDS:
                    total += self._run_api(source, prev)
                    continue
                if source.kind in SPOOL_SUFFIX:
                    spool = self._sources.spool_root
                    paths = spool_files(source, spool) if spool else []
                else:
                    paths = self._listed.get(source.source_id) or files_for(
                        source, self._sources.allowed_roots
                    )
                files = len(paths)
                failed: list[str] = []
                for path in paths:
                    # One unreadable file is reported and skipped; the others are still read.
                    try:
                        try:
                            count += self._ingest_file(source, path)
                        except BaseException:
                            self._undo_unsaved()  # written, but its position was not saved
                            raise
                    except FileNotFoundError:
                        continue  # rotated or removed since it was listed
                    except OSError as exc:
                        reason = exc.strerror or type(exc).__name__
                        failed.append(f"{display_name(path.name)[:100]}: {reason}")
                    except Exception as exc:  # one file must not stop the rest
                        log.exception("ingest_file_failed", source_id=source.source_id)
                        failed.append(f"{display_name(path.name)[:100]}: {type(exc).__name__}")
                if self._is_text(source):
                    try:
                        count += self._follow_renamed(source)
                    except BaseException:
                        self._undo_unsaved()  # written, but its position was not saved
                        raise
                    self._note_missed(source.source_id)
                if failed:
                    error = f"Cannot read {len(failed)} of {files} files ({failed[0]})"
                if source.kind in SPOOL_SUFFIX:
                    paths = self._drop_read_spool(source, paths)
                listed = {(source.source_id, path_key(p)) for p in paths}
                self._prune(source.source_id, listed)
                skipped = sum(n for key, n in self._skipped.items() if key in listed)
                waiting = sum(1 for key in listed if key in self._short or key in self._gaps)
            except (SourceRejectedError, ParamInvalidError) as exc:
                error = str(exc)
                # A single file renamed or deleted with no new file yet: the path does not
                # exist, and the held file is still read to its end.
                if self._is_text(source):
                    count += self._follow_safely(source)
            except OSError as exc:
                error = f"Cannot read: {exc.strerror or type(exc).__name__}"
            except Exception as exc:  # one source must not stop the others
                log.exception("ingest_source_failed", source_id=source.source_id)
                error = f"Ingest failed: {type(exc).__name__}"
            self._undo_unsaved()  # a Loki or API write whose position was not saved
            error = error or self._missing_error(source)
            now = self._clock()
            with self._lock:
                self._status[source.source_id] = replace(
                    prev,
                    files=files,
                    last_pass_at=now,
                    last_event_at=now if count else prev.last_event_at,
                    events_last_pass=count,
                    events_since_start=prev.events_since_start + count,
                    error=error,
                    records_skipped=skipped,
                    files_waiting=waiting,
                    warnings=(
                        *self._restart_warning(source.source_id, now),
                        *self._missed_warning(source.source_id, now),
                    ),
                    **self._shared_status(source.source_id, prev, files),
                )
            total += count
        self._report_stops()
        self._report_fallbacks(before, missing_at_start)
        return total

    def _ingest_file(self, source: SourceConfig, path: Path) -> int:
        if source.kind in SPOOL_SUFFIX:
            return self._ingest_spool(source, path)
        if self._framing(source) == "evtx":
            return self._ingest_evtx(source, path)
        return self._ingest_text(source, path)

    def _report_fallbacks(self, before: dict[str, int], missing_at_start: dict[str, bool]) -> None:
        """ADR-0050 row 5: one message when a source starts storing without its parser and
        one when its template loads again, with the count stored meanwhile."""
        if self.fallbacks is None:
            return
        enabled = [s for s in self._sources.list() if s.enabled]
        status = self.status()
        for source in enabled:
            sid = source.source_id
            missing = source.template_id if self._missing_error(source) else None
            st = status.get(sid)
            stored = (st.events_since_start if st else 0) - before.get(sid, 0)
            # Counted as stored without the parser when it was missing as the pass began,
            # even if the template was approved during the pass.
            without = stored if missing_at_start.get(sid) else 0
            self.fallbacks.update(sid, missing, without, source.template_id)
        self.fallbacks.forget(s.source_id for s in enabled)

    def _report_stops(self) -> None:
        """A source that cannot read (files, spool, listener, Loki, API connector) sends one
        "Detection stopped" message once it has lasted the grace, and one "running again"
        message when it reads again. A missing template is not a stop (ADR-0050 messages)."""
        if self.stops is None:
            return
        enabled = [s.source_id for s in self._sources.list() if s.enabled]
        status = self.status()
        for sid in enabled:
            st = status.get(sid)
            where = f"health#source={sid}"
            # A missing parser is not a stop: events are still stored, and ADR-0050's own
            # start and back messages cover it (owner, 2026-11-11). Never silent either way.
            if st is not None and st.error and not is_fallback_error(st.error):
                self.stops.failing(f"source:{sid}", f"Source {sid}", st.error, where)
            else:
                self.stops.working(f"source:{sid}", where)
        self.stops.forget("source:", [f"source:{sid}" for sid in enabled])

    def seed_last_events(self, last: dict[str, datetime]) -> None:
        """At start, take each source's newest stored event time, so Health and Sources
        do not show "never" for a source that was reading before the restart (QA F8).
        A time the running ingest has already set is kept."""
        with self._lock:
            for sid, at in last.items():
                cur = self._status.get(sid) or SourceStatus()
                if cur.last_event_at is None:
                    self._status[sid] = replace(cur, last_event_at=at)

    def status(self) -> dict[str, SourceStatus]:
        with self._lock:
            out = dict(self._status)
        for sid, hours in self.skew.offsets().items():
            out[sid] = replace(out.get(sid) or SourceStatus(), time_offset_h=hours)
        # A syslog listener that cannot bind its port is this source's error (ADR-0021).
        for sid, error in (self.listener_errors() if self.listener_errors else {}).items():
            out[sid] = replace(out.get(sid) or SourceStatus(), error=error)
        # A full spool drops new messages: an error, so Health and the never-silent check
        # see it (D33 as amended).
        for sid, st in list(out.items()):
            if st.error is None and spool_full(sid):
                out[sid] = replace(st, error="Spool full: new messages are being refused")
        return out
