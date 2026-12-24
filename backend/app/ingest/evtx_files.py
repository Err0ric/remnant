"""Windows .evtx files as a source: read by record id, identified by content (SPEC 3.5)."""

import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import structlog

from app.ingest.base import IngestBase
from app.ingest.evtx import file_signature
from app.ingest.records import decode_frame
from app.ingest.sources import SourceConfig, open_regular, path_key

log = structlog.get_logger(__name__)

# An .evtx shorter than its header says is usually a copy still being written. If its size
# has not changed for this long it is read as it is (a truncated transfer would otherwise
# never be ingested), and the chunks it lacks are simply not there.
SHORT_EVTX_GRACE = timedelta(minutes=10)


class EvtxFiles(IngestBase):
    def _ingest_evtx(self, source: SourceConfig, path: Path) -> int:
        """Records after the checkpoint's record id, in id order, one bounded batch per pass.

        `offset` holds the last record id written and `content_digest` that record's digest.
        The file is identified by content, not inode: copy tools replace files (new inode,
        same log), and an in-place copy can bring a different log (same inode). A file whose
        signature (size, file header, chunk id ranges) matches the one saved after a complete
        read is skipped unparsed. A file shorter than its header says is a copy in progress
        and is left for a later pass.
        The checkpoint is dropped, and the file read from the start, when the record at the
        checkpoint id has different content or every id is below the checkpoint.
        """
        with open_regular(path, self._sources.read_roots()) as fh:
            stat = os.fstat(fh.fileno())
            signature = file_signature(fh)
            checkpoint = self._checkpoint(source.source_id, path_key(path))
            after, digest = 0, None
            if checkpoint is not None:
                if checkpoint["file_signature"] == signature:
                    return 0
                after, digest = checkpoint["offset"], checkpoint["content_digest"]
            batch = self._evtx.read(fh, after)
            key = (source.source_id, path_key(path))
            if batch.short and not self._settled(self._short, key, stat.st_size):
                return 0  # a copy still in progress: read it once it is whole
            if self._short.pop(key, None) is not None and batch.short:
                log.warning("evtx_short_file_read", source_id=source.source_id)
            different = digest is not None and batch.after_digest not in (None, digest)
            if after and (different or batch.highest_id < after):
                log.info("evtx_checkpoint_reset", source_id=source.source_id)
                after = 0
                batch = self._evtx.read(fh, after)
        frames, digests, complete, unreadable = (
            batch.frames,
            batch.digests,
            batch.complete,
            batch.unreadable,
        )
        if batch.gap is None:
            self._gaps.pop(key, None)
        elif not self._settled(self._gaps, key, batch.gap):
            # Ids no chunk header lists yet, between two chunks: usually a chunk Windows was
            # still writing when the file was copied. Moving the checkpoint past them would
            # lose them for good, so it stops just before the gap until they appear.
            kept = sum(1 for i, _ in frames if i < batch.gap[0])
            frames, digests, complete = frames[:kept], digests[:kept], False
        else:
            self._gaps.pop(key, None)
            unreadable += batch.gap[1] - batch.gap[0] + 1
            log.warning("evtx_gap_passed", source_id=source.source_id, ids=batch.gap)
        normalizer = self._normalizer(source)
        rows: list[dict[str, Any]] = []
        for _, frame in frames:
            row = normalizer.normalize(decode_frame(frame))
            if row is not None:
                rows.append(row)
        if rows:
            self._write(source.source_id, rows)
        self._skipped[key] = unreadable
        if unreadable:
            log.warning("evtx_records_skipped", source_id=source.source_id, count=unreadable)
        if frames:
            after, digest = frames[-1][0], digests[-1]
        self._save_checkpoint(
            source.source_id,
            path_key(path),
            stat.st_ino,
            after,
            None,
            False,
            file_signature=signature if complete else None,
            content_digest=digest,
        )
        return len(rows)

    def _settled[T](
        self, table: dict[tuple[str, str], tuple[T, datetime]], key: tuple[str, str], value: T
    ) -> bool:
        """True once a short .evtx has kept the same size (`_short`), or the same id gap has
        stayed (`_gaps`: records lost, not late), for SHORT_EVTX_GRACE."""
        now = self._clock()
        seen = table.get(key)
        if seen is None or seen[0] != value:
            table[key] = (value, now)
            return False
        return now - seen[1] >= SHORT_EVTX_GRACE

    def _prune(self, source_id: str, listed: set[tuple[str, str]]) -> None:
        """Forget per-file state for files this source no longer lists (rotated away)."""
        for table in (self._skipped, self._short, self._gaps):
            for key in [k for k in table if k[0] == source_id and k not in listed]:
                del table[key]
