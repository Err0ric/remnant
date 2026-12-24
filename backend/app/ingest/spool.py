"""Spool files, the records the server received and wrote itself (OpenTelemetry, the
browser extension, the syslog listener): one reader, one checkpoint rule, and the removal
of a file once it is read."""

import errno
import json
import os
from pathlib import Path
from typing import Any, BinaryIO

import structlog

from app.ingest.base import READ_LIMIT
from app.ingest.listener import MAX_MESSAGE  # it never spools a longer message
from app.ingest.positions import NOT_DRAINED, FilePosition, content_hashes, file_name
from app.ingest.records import Frame, decode_frame
from app.ingest.sources import SourceConfig, open_regular, path_key, spool_name
from app.ingest.text_files import TextFiles

log = structlog.get_logger(__name__)

SPOOL_HEADER_MAX = 256  # bytes: a syslog spool record header is far shorter


class SpoolFiles(TextFiles):
    def _ingest_spool(self, source: SourceConfig, path: Path) -> int:
        """New whole records of one spool file: JSON lines (OpenTelemetry, the browser
        extension) or syslog records.

        A spool file is the server's own, so its checkpoint belongs to the source and the
        file name, and is used only when the bytes before its offset are the ones it was
        saved with (`content_hashes`): never by inode number or folder, which change when
        the data folder is copied, restored, or moved. A row an earlier version wrote has
        no content check yet and is matched by inode once more."""
        with open_regular(path, self._sources.read_roots()) as fh:
            return self._read_spool(source, path, fh)

    def _read_spool(self, source: SourceConfig, path: Path, fh: BinaryIO) -> int:
        sid, key = source.source_id, path_key(path)
        info = os.fstat(fh.fileno())
        known = self._spool_checkpoint(sid, path.name)
        offset, header, skipping, check = 0, None, False, None
        if known is not None and known["offset"] <= info.st_size:
            check = known["content_digest"]
            same = known["inode"] == info.st_ino if check is None else check == _check(fh, known)
            if same:
                offset, header = known["offset"], known["csv_header"]
                skipping = bool(known["skip_to_newline"])
        if offset >= info.st_size:
            if offset and check is None:  # from before: give it its content check now
                self._save_spool(sid, key, known, info, offset, header, skipping, fh)
            return 0
        fh.seek(offset)
        damaged = False
        if source.kind == "syslog":
            rows, used, damaged = self._syslog_records(
                source, fh.read(READ_LIMIT + SPOOL_HEADER_MAX)
            )
        else:
            rows, used, header, skipping = self._lines(
                source, fh.read(READ_LIMIT), header, skipping
            )
        if rows:
            self._write(sid, rows)
        self._save_spool(sid, key, known, info, offset + used, header, skipping, fh)
        if damaged:
            # Never resync inside message bodies: senders control those bytes and could
            # plant a header there. Set the rest of the file aside and say so. The listener
            # starts a new file under the name, read from its start.
            path.rename(path.with_name(path.name + ".damaged"))
            self._save_spool(sid, key, None, info, 0, None, False, fh)
            log.warning("syslog_spool_damaged", source_id=sid)
            raise OSError(errno.EIO, "spool file damaged after a crash or full disk; set aside")
        return len(rows)

    def _syslog_records(
        self, source: SourceConfig, data: bytes
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Records the syslog listener spooled (ADR-0021 row 2): a JSON header line with the
        message length, sender, and truncation flag, then the message bytes and a newline.
        Only whole records are read: the rows, the bytes they used, and whether the next
        record is damaged."""
        normalizer = self._normalizer(source)
        rows: list[dict[str, Any]] = []
        pos = 0
        damaged = False
        while pos < len(data):
            nl = data.find(b"\n", pos, pos + SPOOL_HEADER_MAX)
            if nl < 0:
                damaged = len(data) - pos >= SPOOL_HEADER_MAX  # no header where one must be
                break
            try:
                head = json.loads(data[pos:nl])
                n, sender, cut = int(head["n"]), head.get("ip"), bool(head.get("t"))
            except (ValueError, KeyError, TypeError):
                damaged = True
                break
            if not 0 <= n <= MAX_MESSAGE or not (
                sender is None or (isinstance(sender, str) and len(sender) <= 45)
            ):
                damaged = True
                break
            end = nl + 1 + n
            if end + 1 > len(data):
                break  # the rest of this record is not written or read yet
            if data[end : end + 1] != b"\n":
                damaged = True
                break
            line = decode_frame(Frame(data=data[nl + 1 : end], truncated=cut))
            pos = end + 1
            row = normalizer.normalize(line)
            if row is None:
                continue
            if row.get("device_ip") is None and isinstance(sender, str):
                row["device_ip"] = sender  # what the network saw (ADR-0021 row 5)
            rows.append(row)
        return rows, pos, damaged

    def _spool_checkpoint(self, source_id: str, name: str) -> Any:
        """The source's checkpoint for the spool file of this name, wherever the data
        folder was when it was saved."""
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT path, inode, offset, csv_header, skip_to_newline, content_digest"
                " FROM checkpoints WHERE source_id = ? ORDER BY updated_at DESC",
                (source_id,),
            ).fetchall()
        return next((r for r in rows if file_name(r["path"]) == name), None)

    def _save_spool(
        self,
        sid: str,
        key: str,
        known: Any,
        info: os.stat_result,
        offset: int,
        header: str | None,
        skipping: bool,
        fh: BinaryIO,
    ) -> None:
        """The checkpoint with its content check. The file's `file_positions` record is
        written with it and never read here: a version before this one reads an
        OpenTelemetry or browser spool file from it, so going back reads on."""
        head, tail = content_hashes(fh, offset)
        self._positions.drop_path(sid, key)  # one record per file, whatever its numbers were
        position = FilePosition(
            sid, info.st_dev, info.st_ino, key, offset, NOT_DRAINED, 0, head, tail, header, skipping
        )
        self._save_checkpoint(
            sid, key, info.st_ino, offset, header, skipping,
            content_digest=f"{head} {tail}", position=position,
        )  # fmt: skip
        if known is not None and known["path"] != key:
            self._forget(sid, known["path"])  # the rows of the folder it came from

    def _forget(self, sid: str, key: str) -> None:
        self._drop_checkpoint(sid, key)
        self._positions.drop_path(sid, key)

    def _drop_read_spool(self, source: SourceConfig, paths: list[Path]) -> list[Path]:
        """Delete spool files that are fully read and no longer written (an older hour),
        so the spool holds only what ingest has not reached yet. Returns what is left."""
        keep: list[Path] = []
        current = spool_name(self._clock(), source.kind)
        for path in paths:
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            cp = self._spool_checkpoint(source.source_id, path.name)
            if path.name < current and cp is not None and cp["offset"] >= size:
                path.unlink(missing_ok=True)
                self._forget(source.source_id, path_key(path))
                self._forget(source.source_id, cp["path"])
                continue
            keep.append(path)
        return keep


def _check(fh: BinaryIO, known: Any) -> str:
    return " ".join(content_hashes(fh, known["offset"]))
