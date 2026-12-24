"""What every reader of the ingest service shares (SPEC 3.5): its state, the parser a
source's lines go through, the lake write that is taken back when the position cannot be
saved, and the path-keyed checkpoints."""

import errno
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import structlog

from app.core.ids import AUTO_PARSER
from app.ingest.connectors.loki import LokiClient, LokiSettings
from app.ingest.evtx import EvtxReader
from app.ingest.handles import HeldHandles
from app.ingest.integrity import LakeEvents
from app.ingest.normalizer import Normalizer, TemplateMissingNormalizer
from app.ingest.positions import FilePosition, FilePositions
from app.ingest.skew import SkewTracker
from app.ingest.sources import SourceConfig, SourceStore
from app.ingest.status import Fallbacks, SourceStatus, Stops, fallback_error
from app.ingest.writer import LakeWriter
from app.meta.db import MetaDB
from app.templates.registry import TemplateRegistry
from app.templates.router import AutoNormalizer
from app.templates.runtime import TemplateNormalizer
from app.templates.tables import LookupTable
from app.templates.validator import Template

log = structlog.get_logger(__name__)

READ_LIMIT = 8 << 20  # bytes per file per pass, so one huge file cannot starve the rest
UNDO_REASON = "ingest: the position was not saved, so the lines are read again"


def template_normalizer(
    source: SourceConfig,
    template: Template,
    tables: Mapping[str, LookupTable] | None,
    clock: Callable[[], datetime],
) -> TemplateNormalizer:
    """How ingest parses a source's lines with its template (also used by a reparse,
    ADR-0050 row 7): the source's time zone wins over the template's."""
    envelope = template.envelope.syslog.model_copy(update={"timezone": source.timezone})
    return TemplateNormalizer(
        template,
        source.source_id,
        source.classification,
        envelope=envelope,
        clock=clock,
        tables=tables,
    )


class IngestBase:
    def __init__(
        self,
        sources: SourceStore,
        meta: MetaDB,
        lake_dir: Path,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        templates: TemplateRegistry | None = None,
        events: LakeEvents | None = None,
    ) -> None:
        self._sources = sources
        self._templates = templates
        self._meta = meta
        self._writer = LakeWriter(lake_dir, events)
        # Files written whose position is not saved yet, and files an undo could not
        # remove yet (the ledger could not be written): see `_write`.
        self._unsaved: list[Path] = []
        self._stuck: list[Path] = []
        # Event times a whole number of hours off: a time zone to check (trial finding).
        self.skew = SkewTracker()
        self._evtx = EvtxReader()
        self._clock = clock
        self._status: dict[str, SourceStatus] = {}
        self._skipped: dict[tuple[str, str], int] = {}  # (source, path key) -> latest read
        # (source, path key) -> (size, first seen at that size) for short .evtx files
        self._short: dict[tuple[str, str], tuple[int, datetime]] = {}
        # (source, path key) -> (gap, first seen) for .evtx files held before an id gap
        self._gaps: dict[tuple[str, str], tuple[tuple[int, int], datetime]] = {}
        # Text files: one position per file (ADR-0051), and the files that were emptied and
        # refilled in place, by source: (file name, when), shown as a warning for a day.
        self._positions = FilePositions(meta, clock)
        self._positions_copied = False
        # Files whose position from before the update could not be taken yet (missing or
        # unreadable then): settled before such a file is first read.
        self._owed: set[tuple[str, str]] = set()
        self._owed_tried = False  # in this pass
        # Text files read from lately, kept open to follow a rename (ADR-0051 row 3).
        self._handles = HeldHandles()
        # Names given to a new file while the server was down (ADR-0051 row 4), by source:
        # (file name, old file last read, noticed), shown as a warning for a day.
        self._maybe_missed: list[tuple[str, FilePosition]] = []
        # Inode numbers of the files each source listed since this process started.
        self._seen_inodes: dict[str, set[int]] = {}
        self._missed: dict[str, tuple[list[str], str, datetime]] = {}
        self._restarted: dict[str, tuple[str, datetime, bool]] = {}
        # This source's files that another source reads, in this pass: path -> (name,
        # reader, whether the two are equally specific).
        self._skips: dict[str, tuple[str, str, bool]] = {}
        self._enabled: set[str] = set()  # turned-on sources, as of this pass
        # One reader per file (D273), from configuration each pass: (device, inode) -> the
        # most specific turned-on source that lists it, with its rank; and what each file
        # source listed for it.
        self._holders: dict[tuple[int, int], tuple[tuple[int, str, str], str]] = {}
        self._listed: dict[str, list[Path]] = {}
        self._ranks: dict[str, int] = {}
        # Each listed name -> the rank keys of the sources that list it, so a file that
        # appears under a name during the pass (a rotation) goes to the same holder.
        self._by_name: dict[str, list[tuple[int, str, str]]] = {}
        # The holder the rule named for each file in the last pass (before a rename).
        self._named: dict[tuple[int, int], str] = {}
        self._lock = threading.Lock()
        # Set by the app: source id -> why its syslog listener is not listening.
        self.listener_errors: Callable[[], dict[str, str]] | None = None
        # Set by the app: a source that stops reading is never silent (D33 as amended).
        self.stops: Stops | None = None
        self.fallbacks: Fallbacks | None = None  # ADR-0050 row 5 messages
        self._loki_polled: dict[str, datetime] = {}  # source id -> last poll
        # Tests swap this for a client with a fake transport.
        self.loki_client: Callable[[LokiSettings, str | None], LokiClient] = LokiClient
        # API sources (m365, anthropic): last poll, failures in a row. Tests set a transport.
        self._api_polled: dict[str, datetime] = {}
        self._api_failures: dict[str, int] = {}
        self.api_transport: httpx.BaseTransport | None = None

    def _write(self, source_id: str, rows: list[dict[str, Any]]) -> None:
        """Store rows. The caller saves its position next; until it has, the files are
        `_unsaved`, and `_undo_unsaved` takes them back if the save fails, so the retry
        does not store the batch a second time (audit 2026-11 H6)."""
        if self._retry_stuck():  # an earlier undo is still owed: nothing new until done
            raise OSError(errno.EIO, "an earlier write could not be undone yet")
        self._unsaved += self._writer.write(rows)
        self.skew.observe(source_id, rows)

    def _retry_stuck(self) -> bool:
        """Try again to take back files an undo could not remove. True while some remain."""
        if self._stuck:
            self._stuck = self._writer.discard(self._stuck, UNDO_REASON)
        return bool(self._stuck)

    def held(self) -> set[Path]:
        """Lake files ingest may still take back: compaction must not merge them."""
        return {*self._unsaved, *self._stuck}

    def _undo_unsaved(self) -> None:
        """A position was not saved after a write: remove what was written for it."""
        unsaved, self._unsaved = self._unsaved, []
        if unsaved:
            self._stuck += self._writer.discard(unsaved, UNDO_REASON)
            log.warning("ingest.write_undone", files=len(unsaved), left=len(self._stuck))

    def _is_text(self, source: SourceConfig) -> bool:
        """A source whose files `_ingest_text` reads line by line: file sources, but not
        .evtx. Spool files are the server's own and have their own reader."""
        return source.kind == "file" and self._framing(source) != "evtx"

    def _framing(self, source: SourceConfig) -> str:
        if source.template_id is None or self._templates is None:
            return "lines"
        template = self._templates.get(source.template_id)
        return template.framing.mode if template is not None else "lines"

    def _missing_error(self, source: SourceConfig) -> str | None:
        """The source's error while its configured template is not in the registry
        (ADR-0050): shown even with no new data, until the template loads again."""
        if source.template_id is None or source.template_id == AUTO_PARSER:
            return None
        if self._templates is not None and self._templates.get(source.template_id) is not None:
            return None
        return fallback_error(source.source_id, source.template_id)

    def _normalizer(
        self, source: SourceConfig
    ) -> Normalizer | TemplateNormalizer | AutoNormalizer | TemplateMissingNormalizer:
        if source.template_id is None:
            return Normalizer(source.spec(), clock=self._clock)
        if source.template_id == AUTO_PARSER:
            # The registry as it is now: a template approved later is used from the next pass.
            reg = self._templates
            return AutoNormalizer(
                source.spec(),
                reg.all() if reg else [],
                reg.starter_ids if reg else frozenset(),
                clock=self._clock,
                tables=reg.tables if reg else None,
            )
        template = self._templates.get(source.template_id) if self._templates else None
        if template is None:
            # ADR-0050: keep storing with the generic parser, every row marked
            # template_missing; never silently: run_once keeps the source's error set.
            return TemplateMissingNormalizer(source.spec(), source.template_id, clock=self._clock)
        return template_normalizer(
            source, template, self._templates.tables if self._templates else None, self._clock
        )

    def _checkpoint(self, source_id: str, path: str) -> Any:
        with self._meta.connect() as con:
            return con.execute(
                "SELECT inode, offset, csv_header, skip_to_newline, file_signature, content_digest"
                " FROM checkpoints"
                " WHERE source_id = ? AND path = ?",
                (source_id, path),
            ).fetchone()

    def _drop_checkpoint(self, source_id: str, path: str) -> None:
        with self._meta.connect() as con:
            con.execute(
                "DELETE FROM checkpoints WHERE source_id = ? AND path = ?", (source_id, path)
            )

    def _save_checkpoint(
        self,
        source_id: str,
        path: str,
        inode: int,
        offset: int,
        csv_header: str | None,
        skip_to_newline: bool,
        file_signature: str | None = None,
        content_digest: str | None = None,
        position: FilePosition | None = None,
        replaces: FilePosition | None = None,
    ) -> None:
        """`position`: a text file's own position (ADR-0051), saved in the same
        transaction."""
        now = self._clock().isoformat()
        with self._meta.connect() as con:
            if position is not None:
                self._positions.save(position, con, replaces, now)
            con.execute(
                "INSERT INTO checkpoints (source_id, path, inode, offset, csv_header,"
                " skip_to_newline, file_signature, content_digest, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (source_id, path) DO UPDATE SET inode = excluded.inode,"
                " offset = excluded.offset, csv_header = excluded.csv_header,"
                " skip_to_newline = excluded.skip_to_newline,"
                " file_signature = excluded.file_signature,"
                " content_digest = excluded.content_digest, updated_at = excluded.updated_at",
                (
                    source_id,
                    path,
                    inode,
                    offset,
                    csv_header,
                    int(skip_to_newline),
                    file_signature,
                    content_digest,
                    now,
                ),
            )
        self._unsaved = []
