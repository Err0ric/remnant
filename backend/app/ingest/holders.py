"""One reader per file (D273): which source reads a file that two or more list."""

import os
from pathlib import Path
from typing import Any

import structlog

from app.ingest.base import IngestBase
from app.ingest.handles import elsewhere
from app.ingest.sources import display_name, files_for, path_key
from app.ingest.status import SourceStatus

log = structlog.get_logger(__name__)


class FileHolders(IngestBase):
    def _find_holders(self) -> None:
        """The holder of each file listed by two or more turned-on sources (D273), from
        their configuration only, so a rotation, a restart, a truncation, or a device change
        cannot move it: the most specific source that lists it (its path names the file,
        then a folder with a pattern, then a recursive pattern), then the source added
        first, then the lower id. One exception, ADR-0051 row 3: a file renamed away from its
        name is read to its end by the source this rule named for it before the rename,
        through the file it holds open. A source holding a file it is no longer the holder
        of (a more specific source was added) closes it."""
        created = self._sources.created()
        self._holders, self._listed, self._ranks, self._by_name = {}, {}, {}, {}
        files = [s for s in self._sources.list() if s.enabled and s.kind == "file"]
        files = [s for s in files if self._is_text(s)]  # .evtx: not covered yet (D273)
        for source in files:
            try:
                paths = files_for(source, self._sources.allowed_roots)
            except Exception:  # noqa: S112  # any failure: said by the source's own pass below
                continue  # left out of the holders; one source never stops another
            self._listed[source.source_id] = paths
            rank = 0 if os.path.isfile(source.path) else 2 if "**" in source.glob else 1
            self._ranks[source.source_id] = rank
            key = (rank, created.get(source.source_id, ""), source.source_id)
            for path in paths:
                self._by_name.setdefault(path_key(path), []).append(key)
                try:
                    st = path.stat()
                except OSError:
                    continue
                here = (st.st_dev, st.st_ino)
                if here not in self._holders or key < self._holders[here][0]:
                    self._holders[here] = (key, source.source_id)
        named = {here: found[1] for here, found in self._holders.items()}
        for source in files:  # also while the source's own path is missing (mid-rotation)
            sid = source.source_id
            for file, held in self._handles.items(sid):
                here = file[1:]
                renamed = elsewhere(file, held)
                if renamed and self._named.get(here) == sid:
                    self._holders[here] = ((-1, "", sid), sid)
                    named[here] = sid  # still its file until the handle is closed
                elif (renamed or named.get(here, sid) != sid) and self._handles.get(file):
                    self._handles.drop(file)  # a former reader: no longer the holder
        self._named = named

    def _read_by_other(self, sid: str, here: tuple[int, int], path: Path, key: str | None) -> bool:
        """Does another source read this file (D273)? Decided when `sid` is about to read
        it, by the rule over the sources that list it: under this name (a file rotated in
        during the pass goes where the name goes) or under any name found for it this pass
        (a link). Then `sid` skips it, and a listed one (`key`) is noted for its status. A
        file no source lists goes to the first that reads it. Two files with the same lines
        are two files."""
        named = [(k, k[2]) for k in self._by_name.get(path_key(path), [])]
        known = self._holders.get(here)
        if known is None and not named:
            self._holders[here] = ((-2, "", sid), sid)
            return False
        found = min([*named, *([known] if known else [])])
        if found[1] == sid:
            return False
        if key is not None:
            tie = self._ranks.get(sid) == found[0][0]
            self._skips[key] = (display_name(path.name)[:100], found[1], tie)
        return True

    def _shared_status(self, sid: str, prev: SourceStatus, files: int) -> dict[str, Any]:
        """The source's files another source reads, from this pass, and that source when it
        reads every file this one lists."""
        shared = tuple(self._skips[k] for k in sorted(self._skips))  # by path: one per file
        readers = {reader for _, reader, _ in self._skips.values()}
        read_by = min(readers) if files and len(self._skips) >= files else None
        if shared != prev.shared and shared:
            log.warning("ingest.file_read_by_other_source", source_id=sid, others=sorted(readers))
        return {"shared": shared, "read_by": read_by}
