"""Sources ingest asks for their lines: Loki (ADR-0011) and the API connectors (SPEC 3.7).
The lake is written before the position moves."""

from dataclasses import replace
from datetime import datetime
from typing import Any

import structlog

from app.core.errors import SourceRejectedError
from app.ingest.base import IngestBase
from app.ingest.connectors import registry as api_connectors
from app.ingest.connectors.base import ConnectorError, RetryLaterError, backoff
from app.ingest.connectors.loki import POLL_EVERY, Position, from_ns
from app.ingest.connectors.loki import poll as loki_poll
from app.ingest.labels import keep_labels, labels_envelope
from app.ingest.records import MAX_LINE, Frame, decode_frame
from app.ingest.sources import SourceConfig
from app.ingest.status import SourceStatus, is_fallback_error

log = structlog.get_logger(__name__)


class PolledSources(IngestBase):
    def _ingest_loki(self, source: SourceConfig, prev: SourceStatus) -> tuple[int, float | None]:
        """Read new lines from Loki (ADR-0011) at most every POLL_EVERY. The lake is
        written before the position moves, so a crash can repeat lines, never lose them."""
        now = self._clock()
        last = self._loki_polled.get(source.source_id)
        if last is not None and now - last < POLL_EVERY:
            return 0, prev.behind_s
        self._loki_polled[source.source_id] = now
        if source.loki is None:
            raise SourceRejectedError("This Loki source has no settings")
        client = self.loki_client(source.loki, self._sources.connector_secret(source.source_id))
        result = loki_poll(client, source.loki, Position.load(self._position(source)), now)
        normalizer = self._normalizer(source)
        rows: list[dict[str, Any]] = []
        for item in result.lines:
            data = item.line.encode("utf-8", "replace")
            frame = Frame(data=data[:MAX_LINE], truncated=len(data) > MAX_LINE)
            hint = labels_envelope(item.labels, source.loki.label_map)
            row = normalizer.normalize(replace(decode_frame(frame), hint=hint))
            if row is None:
                continue
            keep_labels(row, item.labels)
            if row.get("time") is None:  # no timestamp in the line: Loki's is the next best
                row["time"] = from_ns(item.ns)
            rows.append(row)
        if rows:
            self._write(source.source_id, rows)
        self._save_position(source.source_id, result.position.dump(), now)
        return len(rows), result.behind.total_seconds()

    def _run_api(self, source: SourceConfig, prev: SourceStatus) -> int:
        """Poll an API source and record its status; errors back off (SPEC 3.7)."""
        now = self._clock()
        sid = source.source_id
        if prev.retry_at is not None and now < prev.retry_at:
            self._refresh_missing(source, prev)
            return 0
        connector = api_connectors.for_source(
            source, self._sources.connector_secret(sid), self.api_transport
        )
        last = self._api_polled.get(sid)
        if last is not None and now - last < connector.poll_every:
            self._refresh_missing(source, prev)
            return 0
        self._api_polled[sid] = now
        count, error, retry_at = 0, None, None
        behind, warnings = prev.behind_s, prev.warnings
        try:
            pull = connector.pull(self._position(source), now)
            count = self._write_api(source, pull.records)
            self._save_position(sid, pull.checkpoint, now)
            behind, warnings = pull.behind_s, tuple(w[:300] for w in pull.warnings[:10])
            recovered = self._api_failures.pop(sid, None) is not None
            # The journal tells the story (F41): starts, feed problems, recovery, and volume.
            # Messages are the connector's own text, never event content.
            for note in pull.notices[:10]:
                log.info("connector_notice", source_id=sid, kind=source.kind, notice=note[:300])
            for w in warnings:
                if w not in prev.warnings:
                    log.warning("connector_feed_failed", source_id=sid, kind=source.kind, error=w)
            if recovered or count:
                log.info(
                    "connector_pulled",
                    source_id=sid,
                    kind=source.kind,
                    events=count,
                    behind_s=round(behind) if behind is not None else None,
                    recovered=recovered,
                )
        except ConnectorError as exc:
            failures = self._api_failures.get(sid, 0) + 1
            self._api_failures[sid] = failures
            wait = exc.seconds if isinstance(exc, RetryLaterError) else None
            retry_at = now + backoff(failures, connector.poll_every, wait)
            error = str(exc)[:500]
            log.warning(
                "connector_failed",
                source_id=sid,
                kind=source.kind,
                error=error,
                failures=failures,
                retry_in_s=round((retry_at - now).total_seconds()),
            )
        with self._lock:
            self._status[sid] = replace(
                prev,
                last_pass_at=now,
                last_event_at=now if count else prev.last_event_at,
                events_last_pass=count,
                events_since_start=prev.events_since_start + count,
                error=error or self._missing_error(source),
                behind_s=behind,
                warnings=warnings,
                retry_at=retry_at,
            )
        return count

    def _write_api(self, source: SourceConfig, records: list[Any]) -> int:
        """Each record is one line for the parser, written before the checkpoint moves."""
        normalizer = self._normalizer(source)
        rows: list[dict[str, Any]] = []
        for rec in records:
            data = rec.text.encode("utf-8", "replace")
            frame = Frame(data=data[:MAX_LINE], truncated=len(data) > MAX_LINE)
            row = normalizer.normalize(replace(decode_frame(frame), connector=True))
            if row is None:
                continue
            if row.get("time") is None and rec.time is not None:
                row["time"] = rec.time
            rows.append(row)
        if rows:
            self._write(source.source_id, rows)
        return len(rows)

    def _refresh_missing(self, source: SourceConfig, prev: SourceStatus) -> None:
        """Between API polls: show or clear only the missing-template error, every pass, so
        it (and D236's clock) does not wait for the next poll. Other errors are left alone."""
        want = self._missing_error(source)
        was = prev.error if is_fallback_error(prev.error) else None
        if want == was or (prev.error is not None and was is None):
            return
        with self._lock:
            self._status[source.source_id] = replace(prev, error=want)

    def _save_position(self, source_id: str, position: str, now: datetime) -> None:
        with self._meta.connect() as con:
            con.execute(
                "INSERT INTO connector_checkpoints (source_id, position, updated_at)"
                " VALUES (?, ?, ?) ON CONFLICT (source_id) DO UPDATE SET"
                " position = excluded.position, updated_at = excluded.updated_at",
                (source_id, position, now.isoformat()),
            )
        self._unsaved = []

    def _position(self, source: SourceConfig) -> str | None:
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT position FROM connector_checkpoints WHERE source_id = ?",
                (source.source_id,),
            ).fetchone()
        return None if row is None else str(row["position"])
