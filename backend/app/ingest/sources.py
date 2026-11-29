"""Source configuration and the allowed-roots rule (CLAUDE.md security rule 6, SPEC T11)."""

import errno
import hashlib
import os
import secrets
import stat
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast, get_args

import structlog
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from app.core.errors import NotFoundError, SourceRejectedError
from app.core.ids import AUTO_PARSER, BROWSER_TEMPLATE, RESERVED_SOURCE_PREFIX
from app.ingest.connectors.anthropic import AnthropicSettings
from app.ingest.connectors.loki import LokiSettings
from app.ingest.connectors.m365 import M365Settings
from app.ingest.connectors.proxmox import ProxmoxSettings
from app.ingest.envelope import SyslogEnvelopeConfig
from app.ingest.listener_settings import SyslogSettings
from app.ingest.normalizer import SourceFormat, SourceSpec
from app.meta.db import MetaDB
from app.meta.secrets import SecretBox

CONNECTOR_LABELS = {
    "loki": "Loki",
    "m365": "Microsoft 365",
    "anthropic": "Anthropic",
    "proxmox": "Proxmox",
    "syslog": "Syslog listener",
    "browser": "Browser extension",
}
# Kinds whose records the server receives and spools for ingest, with their file suffix.
SPOOL_SUFFIX = {"otlp": ".jsonl", "syslog": ".syslog", "browser": ".browser.jsonl"}
SourceKind = Literal["file", "loki", "otlp", "m365", "anthropic", "syslog", "proxmox", "browser"]
# Kinds that take named per-device ingest tokens (D127; the browser extension, ADR-0056).
TOKEN_KINDS = frozenset({"otlp", "browser"})
KNOWN_KINDS: frozenset[str] = frozenset(get_args(SourceKind))

log = structlog.get_logger(__name__)

# Built-in sources the server writes itself, by id and template (ADR-0040). Each records
# only when someone uses or probes this server (sign-ins, changes, refusals), so a quiet
# night or weekend is expected: Health and the Dashboard never call it quiet or count it as
# the longest wait (handoff items 4 and 9).
BUILT_IN_QUIET_OK: frozenset[str] = frozenset({"server_events"})


def built_in(source: "SourceConfig") -> bool:
    """A source the server created and writes itself."""
    return (
        source.source_id in BUILT_IN_QUIET_OK
        and source.kind == "otlp"
        and source.template_id == source.source_id
    )


def quiet_expected(source: "SourceConfig") -> bool:
    """A source with events only when someone uses or probes the server: quiet is fine."""
    return built_in(source)


# "Quiet is normal for up to N days" on push sources (D260): the choices, and the start for
# Claude Code sources, which send only while people use Claude Code.
QUIET_OK_DAYS = (1, 3, 7, 14, 30)
QUIET_PUSH_ONLY = "Quiet is normal applies to OTLP, syslog listener, and browser extension sources"
QuietOkDays = Literal[1, 3, 7, 14, 30]
CLAUDE_QUIET_OK_DAYS: QuietOkDays = 7


def inside_quiet_days(days: int | None, last: datetime | None, now: datetime) -> bool:
    """The one rule for "Quiet is normal for up to N days" (D260, D262): marked, and the
    newest event is less than N days old. Health reads it for the source's condition, and
    the quiet watch holds the source's quiet alert while it holds. Never sent is not
    inside: a source that never delivered may not be set up right."""
    if not days or last is None:
        return False
    last = last if last.tzinfo else last.replace(tzinfo=UTC)
    return now - last < timedelta(days=days)


def quiet_ok(source: "SourceConfig", last_event_at: str | None, now: datetime) -> bool:
    """Marked "Quiet is normal" and its newest event is inside those days."""
    last = datetime.fromisoformat(last_event_at) if last_event_at else None
    return inside_quiet_days(source.quiet_ok_days, last, now)


# Settings that can change after a source is added (F44). Tenant, app, cloud, key type, and
# the Loki address and sign-in stay: they go with the stored credential.
EDITABLE_SETTINGS: dict[str, frozenset[str]] = {
    "m365": frozenset({"content_types", "graph", "backfill_hours"}),
    "anthropic": frozenset({"feeds", "backfill_days"}),
    "proxmox": frozenset({"poll_minutes", "ca_pem"}),
    "loki": frozenset({"query", "backfill_hours"}),
}


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str
    format: SourceFormat
    # file: a file or folder under allowed_roots. loki: lines pulled from Grafana Loki
    # (ADR-0011), and `path` is empty. otlp: records pushed to the OTLP receiver
    # (ADR-0015), spooled by the server, and `path` is empty. m365 and anthropic: records
    # pulled from Microsoft 365 (ADR-0002) or the Anthropic Admin APIs (ADR-0015 row 10).
    # syslog: messages received on a port (ADR-0021), spooled like OTLP; `path` is empty.
    kind: SourceKind = "file"
    path: str = Field(default="", max_length=4096)
    loki: LokiSettings | None = None
    m365: M365Settings | None = None
    anthropic: AnthropicSettings | None = None
    proxmox: ProxmoxSettings | None = None  # guest inventory (ADR-0045)
    syslog: SyslogSettings | None = None
    glob: str = Field(default="*", min_length=1, max_length=200)
    timezone: str = "UTC"
    classification: Literal["local_only", "cloud_allowed"] = "local_only"
    retention_days: int = Field(default=30, ge=1, le=3650)
    enabled: bool = True
    # Parse with this template (SPEC 4); None uses the generic parser for `format`;
    # `auto` picks a template per line (ADR-0012).
    template_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,63}$")
    # OTLP sources: keep prompt text and tool content instead of dropping it (ADR-0015 row 4).
    otlp_keep_content: bool = False
    # Push sources (OTLP, the syslog listener): silence up to this many days is normal and not
    # a problem on Health or the Dashboard (D260). None: off, quiet after 24 hours as before.
    quiet_ok_days: QuietOkDays | None = None

    @field_validator("source_id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        SourceSpec(source_id=value, format="syslog")  # reuse the lake-safe id rule
        return value

    @field_validator("glob")
    @classmethod
    def _safe_glob(cls, value: str) -> str:
        if value.startswith("/") or ".." in Path(value).parts:
            raise ValueError("glob must be relative and must not contain '..'")
        return value

    @model_validator(mode="after")
    def _auto_formats(self) -> "SourceConfig":
        if self.template_id == AUTO_PARSER and self.format == "csv":
            raise ValueError("Automatic parsing is for syslog and JSON sources, not CSV")
        return self

    @model_validator(mode="after")
    def _kind_fields(self) -> "SourceConfig":
        if self.kind != "otlp" and self.otlp_keep_content:
            raise ValueError("Keeping prompt and tool content applies to OTLP sources only")
        if self.quiet_ok_days is not None and self.kind not in SPOOL_SUFFIX:
            raise ValueError(QUIET_PUSH_ONLY)
        settings = {
            "loki": self.loki,
            "m365": self.m365,
            "anthropic": self.anthropic,
            "proxmox": self.proxmox,
            "syslog": self.syslog,
        }
        for kind, value in settings.items():
            if value is not None and kind != self.kind:
                raise ValueError(f"{CONNECTOR_LABELS[kind]} settings are only for that kind")
        if self.kind == "file":
            if not self.path:
                raise ValueError("A file source needs a path")
            return self
        if self.path:
            raise ValueError(f"A {CONNECTOR_LABELS.get(self.kind, 'OTLP')} source has no path")
        if self.kind in TOKEN_KINDS:
            if self.format != "json":
                raise ValueError("Received records are stored as JSON lines; use format json")
            if self.kind == "browser" and self.template_id is None:
                self.template_id = BROWSER_TEMPLATE
        elif settings[self.kind] is None:
            raise ValueError(f"A {CONNECTOR_LABELS[self.kind]} source needs its settings")
        if self.kind == "syslog" and self.format != "syslog":
            raise ValueError("A syslog listener source uses format syslog")
        if self.kind in ("m365", "anthropic", "proxmox") and self.format != "json":
            raise ValueError("API records are stored as JSON lines; use format json")
        return self

    def connector_json(self) -> str | None:
        """The connector settings stored in sources.connector."""
        value = {
            "loki": self.loki,
            "m365": self.m365,
            "anthropic": self.anthropic,
            "proxmox": self.proxmox,
            "syslog": self.syslog,
        }.get(self.kind)
        return value.model_dump_json() if value is not None else None

    def spec(self, owner_id: str = "local") -> SourceSpec:
        return SourceSpec(
            source_id=self.source_id,
            format=self.format,
            classification=self.classification,
            owner_id=owner_id,
            envelope=SyslogEnvelopeConfig(timezone=self.timezone),
        )


def _loaded[M: BaseModel](cls: type[M], kind: str, row_kind: str, text: str | None) -> M | None:
    return cls.model_validate_json(text) if row_kind == kind and text else None


def _quiet_days(value: int | None) -> QuietOkDays | None:
    return cast(QuietOkDays, value) if value in QUIET_OK_DAYS else None


def resolve_source_path(path: Path | str, allowed_roots: list[Path]) -> Path:
    """Resolve symlinks and require the real path to sit under an allowed root."""
    if not allowed_roots:
        raise SourceRejectedError(
            "No folders are allowed yet. Set paths.allowed_roots (or APP__PATHS__ALLOWED_ROOTS) "
            "to the log folders this server may read."
        )
    real = Path(os.path.realpath(path))
    if not real.exists():
        raise SourceRejectedError(f"Path does not exist: {path}")
    for root in allowed_roots:
        root_real = Path(os.path.realpath(root))
        if real == root_real or root_real in real.parents:
            return real
    raise SourceRejectedError(f"Path is outside the allowed roots: {path}")


def path_key(path: Path) -> str:
    """Text form of a path for checkpoints and status.

    A name that is not valid UTF-8 decodes to lone surrogates, which sqlite and JSON refuse;
    one such name once stopped every source. Those paths are keyed by their bytes instead,
    under a prefix no absolute path can start with, so two names never share a checkpoint.
    """
    text = str(path)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return "fsbytes:" + os.fsencode(path).hex()
    return text


def display_name(name: str) -> str:
    """A file or folder name safe to show and serialize: undecodable bytes become U+FFFD."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _inside(real: Path, allowed_roots: list[Path]) -> bool:
    for root in allowed_roots:
        root_real = Path(os.path.realpath(root))
        if real == root_real or root_real in real.parents:
            return True
    return False


def open_regular(path: Path, allowed_roots: list[Path]) -> BinaryIO:
    """Open a log file for reading, refusing anything that is not a regular file inside the
    allowed roots at the moment it is opened.

    A FIFO or device swapped in after the directory listing would otherwise block open()
    or read() forever and stall ingest. O_NONBLOCK makes open() return at once, O_NOFOLLOW
    refuses a symlink swapped in for the file itself, and fstat on the open descriptor is
    the check that counts. O_NOFOLLOW only covers the last component, so a parent folder
    swapped for a symlink after the path was resolved is caught by checking where the open
    descriptor really points.
    """
    nonblock = getattr(os, "O_NONBLOCK", 0)  # not on Windows, where FIFOs do not apply
    fd = os.open(path, os.O_RDONLY | nonblock | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        if os.path.isdir("/proc/self/fd"):
            real = Path(os.readlink(f"/proc/self/fd/{fd}"))
        else:  # no /proc (macOS development): the resolved path must be this same file
            real = Path(os.path.realpath(path))
            now = os.stat(real)
            if (now.st_dev, now.st_ino) != (info.st_dev, info.st_ino):
                raise OSError(errno.EACCES, "file changed while opening", str(path))
        if not _inside(real, allowed_roots):
            raise OSError(errno.EACCES, "outside the allowed roots when opened", str(path))
        if nonblock:
            os.set_blocking(fd, True)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def spool_dir(spool_root: Path, source_id: str) -> Path:
    """Where the OTLP receiver or the syslog listener appends a source's records."""
    return spool_root / source_id


def spool_name(now: datetime, kind: str = "otlp") -> str:
    """The spool file the receiver appends to in this UTC hour; names sort by time."""
    return f"{now.astimezone(UTC):%Y%m%d%H}{SPOOL_SUFFIX[kind]}"


def spool_files(source: SourceConfig, spool_root: Path) -> list[Path]:
    """A spooled source's files, oldest first (their names sort by hour)."""
    if source.kind not in SPOOL_SUFFIX:
        return []
    folder = spool_dir(spool_root, source.source_id)
    if not folder.is_dir():
        return []
    pattern = f"*{SPOOL_SUFFIX[source.kind]}"
    return [p for p in sorted(folder.glob(pattern)) if p.is_file() and not p.is_symlink()]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def files_for(source: SourceConfig, allowed_roots: list[Path]) -> list[Path]:
    """Files a source covers right now. Every file is re-checked against the roots."""
    if source.kind != "file":
        return []
    base = resolve_source_path(source.path, allowed_roots)
    if base.is_file():
        return [base]
    out = []
    for candidate in sorted(base.glob(source.glob)):
        if not candidate.is_file():
            continue
        try:
            out.append(resolve_source_path(candidate, allowed_roots))
        except SourceRejectedError:
            continue  # e.g. a symlink pointing outside the roots
    return out


class SourceStore:
    def __init__(
        self,
        meta: MetaDB,
        allowed_roots: list[Path],
        box: SecretBox | None = None,
        spool_root: Path | None = None,
    ) -> None:
        self._meta = meta
        self.allowed_roots = allowed_roots
        self._box = box
        # Server-owned folder for OTLP spool files; readable by ingest, never configurable.
        self.spool_root = spool_root
        # The web interface's TCP port, which a syslog listener may not take.
        self.web_port: int | None = None

    def read_roots(self) -> list[Path]:
        """Roots ingest may open files under: the configured ones plus the spool."""
        return [*self.allowed_roots, *([self.spool_root] if self.spool_root else [])]

    def add(self, source: SourceConfig, secret: str | None = None) -> SourceConfig:
        # Checked here, not in SourceConfig, so a row stored before the rule still loads.
        if source.source_id.startswith(RESERVED_SOURCE_PREFIX):
            raise SourceRejectedError(
                f"Source ids starting with {RESERVED_SOURCE_PREFIX} are reserved"
            )
        if source.kind == "file":
            resolve_source_path(source.path, self.allowed_roots)
        if source.syslog is not None:
            self._check_port(source.source_id, source.syslog)
        if secret and self._box is None:
            raise SourceRejectedError("Credentials cannot be stored on this server")
        secret_enc = self._box.encrypt(secret) if secret and self._box else None
        connector = source.connector_json()
        with self._meta.connect() as con:
            if con.execute(
                "SELECT 1 FROM sources WHERE source_id = ?", (source.source_id,)
            ).fetchone():
                raise SourceRejectedError(f"A source named {source.source_id} already exists")
            con.execute(
                "INSERT INTO sources (source_id, format, path, glob, timezone, classification,"
                " retention_days, enabled, template_id, created_at, kind, connector,"
                " connector_secret_enc, otlp_keep_content, quiet_ok_days)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source.source_id,
                    source.format,
                    source.path,
                    source.glob,
                    source.timezone,
                    source.classification,
                    source.retention_days,
                    int(source.enabled),
                    source.template_id,
                    datetime.now(UTC).isoformat(),
                    source.kind,
                    connector,
                    secret_enc,
                    int(source.otlp_keep_content),
                    source.quiet_ok_days,
                ),
            )
        return source

    def _check_port(self, source_id: str, settings: SyslogSettings) -> None:
        """One listener per port and transport (ADR-0021 row 1); never the web port."""
        if self.web_port is not None and settings.port == self.web_port:
            raise SourceRejectedError(f"Port {settings.port} is the web interface's port")
        udp = settings.protocol == "udp"
        for other in self.list():
            if other.source_id == source_id or other.syslog is None:
                continue
            if other.syslog.port == settings.port and (other.syslog.protocol == "udp") == udp:
                raise SourceRejectedError(
                    f"Port {settings.port} is already used by source {other.source_id}"
                )

    def list(self) -> list[SourceConfig]:
        with self._meta.connect() as con:
            rows = con.execute("SELECT * FROM sources ORDER BY source_id").fetchall()
        # A kind added by a newer version, after a rollback: skipped (kept in the database,
        # back on roll-forward) instead of failing every caller, which stopped all ingest.
        unknown = [r for r in rows if r["kind"] not in KNOWN_KINDS]
        if unknown:
            log.warning("sources.unknown_kind_skipped", count=len(unknown))
            rows = [r for r in rows if r["kind"] in KNOWN_KINDS]
        return [
            SourceConfig(
                source_id=r["source_id"],
                format=r["format"],
                path=r["path"],
                glob=r["glob"],
                timezone=r["timezone"],
                classification=r["classification"],
                retention_days=r["retention_days"],
                enabled=bool(r["enabled"]),
                template_id=r["template_id"],
                kind=r["kind"],
                loki=_loaded(LokiSettings, "loki", r["kind"], r["connector"]),
                m365=_loaded(M365Settings, "m365", r["kind"], r["connector"]),
                anthropic=_loaded(AnthropicSettings, "anthropic", r["kind"], r["connector"]),
                proxmox=_loaded(ProxmoxSettings, "proxmox", r["kind"], r["connector"]),
                syslog=_loaded(SyslogSettings, "syslog", r["kind"], r["connector"]),
                otlp_keep_content=bool(r["otlp_keep_content"]),
                quiet_ok_days=_quiet_days(r["quiet_ok_days"]),
            )
            for r in rows
        ]

    def ids(self) -> set[str]:
        """Every source id, including kinds this version cannot load (see list())."""
        with self._meta.connect() as con:
            return {r[0] for r in con.execute("SELECT source_id FROM sources")}

    def created(self) -> dict[str, str]:
        """When each source was added: the tie between two equally specific sources over
        one file goes to the older (D273)."""
        with self._meta.connect() as con:
            rows = con.execute("SELECT source_id, created_at FROM sources").fetchall()
        return {r[0]: r[1] or "" for r in rows}

    def retention_days(self) -> dict[str, int]:
        """Retention per source id, including kinds this version cannot load, so a
        rollback never ages their data out on the shorter orphan retention."""
        with self._meta.connect() as con:
            rows = con.execute("SELECT source_id, retention_days FROM sources").fetchall()
        return {r[0]: r[1] for r in rows}

    # --- OTLP ingest tokens (ADR-0015 row 3) ------------------------------------------

    def issue_otlp_token(self, source_id: str) -> str:
        """A new ingest token for an OTLP source, replacing any earlier one. Returned once;
        only its SHA-256 is kept. Raises NotFoundError or SourceRejectedError."""
        token = "rmt_" + secrets.token_urlsafe(32)
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT kind FROM sources WHERE source_id = ?", (source_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("No such source")
            if row["kind"] != "otlp":
                raise SourceRejectedError("Ingest tokens are for OTLP sources only")
            con.execute(
                "UPDATE sources SET otlp_token_hash = ? WHERE source_id = ?",
                (hash_token(token), source_id),
            )
        return token

    def otlp_source_for(self, token: str) -> SourceConfig | None:
        """The enabled OTLP source this token writes to, or None."""
        if not token.startswith("rmt_") or len(token) > 200:
            return None
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT source_id FROM sources WHERE otlp_token_hash = ? AND kind = 'otlp'",
                (hash_token(token),),
            ).fetchone()
        if row is None:
            return None
        found = [s for s in self.list() if s.source_id == row["source_id"]]
        return found[0] if found and found[0].enabled else None

    def has_otlp_token(self, source_id: str) -> bool:
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT otlp_token_hash FROM sources WHERE source_id = ?", (source_id,)
            ).fetchone()
        return bool(row and row["otlp_token_hash"])

    def set_keep_content(self, source_id: str, keep: bool) -> tuple[bool, SourceConfig]:
        """The previous choice and the source after the change (ADR-0015 row 4)."""
        found = [s for s in self.list() if s.source_id == source_id]
        if not found:
            raise NotFoundError("No such source")
        if found[0].kind != "otlp":
            raise SourceRejectedError("Keeping content applies to OTLP sources only")
        with self._meta.connect() as con:
            con.execute(
                "UPDATE sources SET otlp_keep_content = ? WHERE source_id = ?",
                (int(keep), source_id),
            )
        (source,) = [s for s in self.list() if s.source_id == source_id]
        return found[0].otlp_keep_content, source

    def set_quiet_ok_days(
        self, source_id: str, days: QuietOkDays | None
    ) -> tuple[int | None, SourceConfig]:
        """The previous "Quiet is normal" days and the source after the change (D260)."""
        found = [s for s in self.list() if s.source_id == source_id]
        if not found:
            raise NotFoundError("No such source")
        if built_in(found[0]):
            raise SourceRejectedError("This built-in source is always allowed to be quiet")
        if found[0].kind not in SPOOL_SUFFIX:
            raise SourceRejectedError(QUIET_PUSH_ONLY)
        with self._meta.connect() as con:
            con.execute(
                "UPDATE sources SET quiet_ok_days = ? WHERE source_id = ?", (days, source_id)
            )
        (source,) = [s for s in self.list() if s.source_id == source_id]
        return found[0].quiet_ok_days, source

    def set_loki_label_map(
        self, source_id: str, label_map: Mapping[str, Sequence[str]]
    ) -> tuple[dict[str, tuple[str, ...]], SourceConfig]:
        """The previous label map and the source after the change (install finding 10)."""
        found = [s for s in self.list() if s.source_id == source_id]
        if not found:
            raise NotFoundError("No such source")
        if found[0].loki is None:
            raise SourceRejectedError("Label maps apply to Loki sources only")
        before = {str(k): tuple(v) for k, v in found[0].loki.label_map.items()}
        try:
            loki = LokiSettings.model_validate(
                {**found[0].loki.model_dump(), "label_map": {k: [*v] for k, v in label_map.items()}}
            )
        except ValidationError as exc:
            raise SourceRejectedError(
                "Label names: up to 10 per part, letters, digits, and _"
            ) from exc
        updated = found[0].model_copy(update={"loki": loki})
        with self._meta.connect() as con:
            con.execute(
                "UPDATE sources SET connector = ? WHERE source_id = ?",
                (updated.connector_json(), source_id),
            )
        (source,) = [s for s in self.list() if s.source_id == source_id]
        return before, source

    def set_retention(self, source_id: str, days: int) -> tuple[int, SourceConfig]:
        """The previous retention and the source after the change (install finding F44).
        The nightly retention job reads it on its next run; nothing is deleted now."""
        found = [s for s in self.list() if s.source_id == source_id]
        if not found:
            raise NotFoundError("No such source")
        SourceConfig.model_validate({**found[0].model_dump(), "retention_days": days})
        with self._meta.connect() as con:
            con.execute(
                "UPDATE sources SET retention_days = ? WHERE source_id = ?", (days, source_id)
            )
        (source,) = [s for s in self.list() if s.source_id == source_id]
        return found[0].retention_days, source

    def set_connector_settings(
        self, source_id: str, changes: Mapping[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], SourceConfig]:
        """Change the settings of an API or Loki source that do not depend on its stored
        credential (install finding F44): feeds, first-run history, the Loki query. Returns
        the old and new values of what changed, and the source. The credential is kept."""
        found = [s for s in self.list() if s.source_id == source_id]
        if not found:
            raise NotFoundError("No such source")
        src = found[0]
        settings: BaseModel | None = src.m365 or src.anthropic or src.proxmox or src.loki
        if settings is None or src.kind not in EDITABLE_SETTINGS:
            raise SourceRejectedError("This source has no connector settings to change")
        allowed = EDITABLE_SETTINGS[src.kind]
        locked = sorted(set(changes) - allowed)
        if locked:
            raise SourceRejectedError(
                f"{', '.join(locked)} cannot be changed here: it goes with the stored"
                " credential. Use Replace credentials, or add a new source"
            )
        current = settings.model_dump()
        try:
            updated = type(settings).model_validate({**current, **changes})
        except ValidationError as exc:
            msg = str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
            raise SourceRejectedError(msg) from exc
        after = updated.model_dump()
        changed = [k for k in allowed if k in changes and after[k] != current[k]]
        if not changed:
            raise SourceRejectedError("Nothing to change")
        new_source = src.model_copy(update={src.kind: updated})
        with self._meta.connect() as con:
            con.execute(
                "UPDATE sources SET connector = ? WHERE source_id = ?",
                (new_source.connector_json(), source_id),
            )
        (source,) = [s for s in self.list() if s.source_id == source_id]
        return {k: current[k] for k in changed}, {k: after[k] for k in changed}, source

    def connector_secret(self, source_id: str) -> str | None:
        """Decrypted connector credential, for the ingest worker and the connection test."""
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT connector_secret_enc FROM sources WHERE source_id = ?", (source_id,)
            ).fetchone()
        if row is None or row["connector_secret_enc"] is None or self._box is None:
            return None
        return self._box.decrypt(row["connector_secret_enc"])

    def set_connector_secret(self, source_id: str, secret: str) -> None:
        """Replace an API source's stored credential (encrypted)."""
        if self._box is None:
            raise SourceRejectedError("Credentials cannot be stored on this server")
        with self._meta.connect() as con:
            con.execute(
                "UPDATE sources SET connector_secret_enc = ? WHERE source_id = ?",
                (self._box.encrypt(secret), source_id),
            )

    def set_classification(
        self, source_id: str, classification: Literal["local_only", "cloud_allowed"]
    ) -> tuple[str, SourceConfig]:
        """The previous label and the source after the change. Events already stored keep
        the label they were written with (CLAUDE.md rule 6); only new events take this one.
        Raises NotFoundError for an unknown source."""
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT classification FROM sources WHERE source_id = ?", (source_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("No such source")
            con.execute(
                "UPDATE sources SET classification = ? WHERE source_id = ?",
                (classification, source_id),
            )
        (source,) = [s for s in self.list() if s.source_id == source_id]
        return str(row["classification"]), source

    def set_timezone(self, source_id: str, timezone: str) -> tuple[str, SourceConfig]:
        """The previous zone and the source after the change. Only lines read from now on
        use it: stored events keep the time they were read with (re-parsing is backlog)."""
        found = [s for s in self.list() if s.source_id == source_id]
        if not found:
            raise NotFoundError("No such source")
        SyslogEnvelopeConfig(timezone=timezone)  # refuses an unknown zone
        with self._meta.connect() as con:
            con.execute(
                "UPDATE sources SET timezone = ? WHERE source_id = ?", (timezone, source_id)
            )
        (source,) = [s for s in self.list() if s.source_id == source_id]
        return found[0].timezone, source

    def set_parser(
        self, source_id: str, template_id: str | None
    ) -> tuple[str | None, SourceConfig]:
        """The previous parser and the source after the change (ADR-0012). Reading continues
        from the saved position, so only lines read from now on use the new parser; stored
        events keep the one they were read with. Raises NotFoundError for an unknown source
        and SourceRejectedError when the parser does not suit the source's format."""
        found = [s for s in self.list() if s.source_id == source_id]
        if not found:
            raise NotFoundError("No such source")
        before = found[0].template_id
        try:
            SourceConfig.model_validate({**found[0].model_dump(), "template_id": template_id})
        except ValidationError as exc:
            msg = str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
            raise SourceRejectedError(msg) from exc
        with self._meta.connect() as con:
            con.execute(
                "UPDATE sources SET template_id = ? WHERE source_id = ?", (template_id, source_id)
            )
        (source,) = [s for s in self.list() if s.source_id == source_id]
        return before, source

    def delete(self, source_id: str) -> bool:
        """Remove the configuration. Data already in the lake stays until retention removes it.

        Its read positions go to the other file sources that list the same files now (the
        further position wins), so one of them carries on without storing a line twice
        (D273); the rest are dropped, and a source added later reads the files no source
        holds from their start."""
        listing: dict[tuple[int, int], list[str]] = {}
        for other in self.list():
            if other.kind != "file" or other.source_id == source_id:
                continue
            try:
                paths = files_for(other, self.allowed_roots)
            except Exception:  # noqa: S112  # a broken source takes no part; the delete goes on
                continue
            for path in paths:
                try:
                    st = path.stat()
                except OSError:
                    continue
                here = (_signed(st.st_dev), _signed(st.st_ino))
                listing.setdefault(here, []).append(other.source_id)
        with self._meta.connect() as con:
            for dev, ino in con.execute(
                "SELECT device, inode FROM file_positions WHERE source_id = ?", (source_id,)
            ).fetchall():
                for heir in listing.get((dev, ino), []):
                    con.execute(
                        f"INSERT INTO file_positions (source_id, {_POSITION_COLUMNS})"  # noqa: S608  # fixed list
                        f" SELECT ?, {_POSITION_COLUMNS} FROM file_positions"
                        " WHERE source_id = ? AND device = ? AND inode = ?"
                        " ON CONFLICT (source_id, device, inode) DO UPDATE SET "
                        + ", ".join(f"{c} = excluded.{c}" for c in _POSITION_COLUMNS.split(", "))
                        + " WHERE excluded.offset > file_positions.offset",
                        (heir, source_id, dev, ino),
                    )
            cur = con.execute("DELETE FROM sources WHERE source_id = ?", (source_id,))
            # A source added again under this id starts its Loki position afresh.
            con.execute("DELETE FROM connector_checkpoints WHERE source_id = ?", (source_id,))
            # And reads its files afresh (ADR-0051: positions are keyed by the file).
            con.execute("DELETE FROM file_positions WHERE source_id = ?", (source_id,))
            return cur.rowcount > 0


_POSITION_COLUMNS = (
    "device, inode, path, offset, size, mtime_ns, head, tail, csv_header, skip_to_newline,"
    " updated_at, seen_at"
)


def _signed(n: int) -> int:
    """As `file_positions` stores a device or inode number (SQLite integers are signed)."""
    return n - (1 << 64) if n >= 1 << 63 else n
