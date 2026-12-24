"""Application configuration.

One AppConfig model, loaded from config/app.yaml plus environment overrides in
the form APP__SECTION__KEY (for example APP__SERVER__HOST=0.0.0.0). No other
module reads os.environ.
"""

import ipaddress
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core.errors import ConfigError
from app.core.net import parse_trusted

ENV_PREFIX = "APP__"
DEFAULT_CONFIG_PATH = Path("config/app.yaml")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _split_list(value: object) -> object:
    """Env overrides arrive as one string: split on the OS path separator or commas."""
    if isinstance(value, str):
        return [p.strip() for p in re.split(rf"[,{re.escape(os.pathsep)}]", value) if p.strip()]
    return value


def _split_commas(value: object) -> object:
    """Comma separated only: IPv6 addresses contain the path separator (":")."""
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    return value


class ServerConfig(_Strict):
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    static_dir: Path | None = None
    # Bring-your-own certificate. Off loopback, a self-signed one is generated when unset.
    tls_cert: Path | None = None
    tls_key: Path | None = None
    # Extra DNS names or IPs for the generated certificate (for example the VM's name).
    public_names: list[str] = Field(default_factory=list)
    # The address people open in a browser, for links in alerts (ADR-0007). When unset,
    # built from the first public name and the port, or omitted on loopback.
    public_url: str | None = Field(default=None, max_length=300, pattern=r"^https?://[^\s]+$")
    # Optional label shown in the top bar, for example "Production" or "Lab", so people can
    # tell installs apart. Shown before sign-in too, so keep it free of anything sensitive.
    environment_label: str | None = Field(default=None, max_length=24, pattern=r"^[\w .()-]+$")
    # Memory budget for the server in MB; query memory is sized from it (D58, D80).
    # 0: 75% of the machine's or container's memory. Enforce the process limit with the
    # service manager (systemd MemoryMax=, Docker mem_limit), not here.
    memory_limit_mb: int = Field(default=0, ge=0, le=1_048_576)
    # Opt-in: also cap the process's address space at the budget plus room for thread
    # stacks (the D58 behavior). Off by default: address space counts reservations, not
    # use, so a cap can stop a thread from starting while memory is free (D80).
    address_space_cap: bool = False
    # DuckDB threads per query. 0: the usable CPUs, at most 4 (D79).
    query_threads: int = Field(default=0, ge=0, le=64)
    # Queries running at once; more wait for a slot, then get "busy". 0: 4 (D79).
    max_concurrent_queries: int = Field(default=0, ge=0, le=64)
    # Disk all queries together may write when they pass their memory, in MB, under
    # data/tmp/duckdb (emptied at start). 0: no limit beyond DuckDB's own (D58, D80).
    query_spill_limit_mb: int = Field(default=10_240, ge=0, le=10_485_760)
    # Memory a page-section query reserves and may use before it spills, in MB. 0: one
    # share of the budget (D58/D80). Smaller lets more sections fit at once; slots (above)
    # still cap how many run (owner re-time, 2026-11-01, option a; proposed, D145).
    page_query_mb: int = Field(default=0, ge=0, le=1_048_576)
    # Microsoft 365 fact queries one page section runs at once. 0: 4. 1: one after
    # another on one slot (option c; proposed, D145).
    section_parallel: int = Field(default=0, ge=0, le=16)
    # Keep one DuckDB instance per slot for page sections, reused across queries with
    # Parquet footers cached. Its readable folders are the data folders, not the caller's
    # sources (`events` still is). Off: a new instance per query (D146, proposed).
    query_pool: bool = False
    # Live pages and live searches on Logs one person may have open at once, together, over all
    # their browsers and command lines (ADR-0059; live searches: at most 2 of them). A browser
    # talking HTTP/1.1 keeps only about 6 connections to one site: docs/install/tls.md.
    live_per_user: int = Field(default=5, ge=1, le=100)
    # Log each page query's sources, files, rollup days, timings, and slowest operators
    # as `query.trace` (plans and counts, never values). For timing a real install.
    trace_queries: bool = False
    # Reverse proxies whose X-Forwarded-For is believed (ADR-0027): IPs and CIDRs. Empty:
    # the header is ignored. For an HA pair, list the node addresses, not only the VIP.
    trusted_proxies: list[str] = Field(default_factory=list, max_length=64)

    _split_names = field_validator("public_names", mode="before")(_split_list)
    _split_proxies = field_validator("trusted_proxies", mode="before")(_split_commas)

    @field_validator("trusted_proxies")
    @classmethod
    def _trusted(cls, value: list[str]) -> list[str]:
        try:
            parse_trusted(value)
        except ValueError as exc:
            raise ValueError(f"trusted_proxies: {exc}") from exc
        return value

    _blank_url = field_validator("public_url", "environment_label", mode="before")(
        lambda v: v or None
    )


class AuthConfig(_Strict):
    session_hours: int = Field(default=12, ge=1, le=24 * 7)
    cli_token_days: int = Field(default=30, ge=1, le=365)
    login_max_failures: int = Field(default=5, ge=1, le=100)
    login_window_s: int = Field(default=300, ge=10, le=86400)


_MULTI_TENANT = re.compile(r"/(common|organizations|consumers|\{tenantid\})(/|$)", re.IGNORECASE)


class SsoConfig(_Strict):
    """Optional OpenID Connect sign-in (ADR-0013). Off unless `enabled` is true."""

    # Validation errors must never echo the client secret back into a log.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    # One tenant's issuer, e.g. https://login.microsoftonline.com/<tenant-id>/v2.0
    issuer: str | None = Field(default=None, max_length=300)
    client_id: str | None = Field(default=None, max_length=200)
    client_secret: SecretStr | None = None
    label: str = Field(default="Microsoft", min_length=1, max_length=40)
    # Group object ids; when set, the ID token's groups claim must contain one of them.
    required_groups: list[str] = Field(default_factory=list)
    # Scopes beyond "openid profile", e.g. "groups" for Authelia, Keycloak, or Authentik.
    extra_scopes: list[str] = Field(default_factory=list, max_length=10)
    # How the client secret reaches the token endpoint. "auto" uses HTTP Basic unless the
    # provider's discovery document offers only client_secret_post.
    token_auth_method: Literal["auto", "client_secret_basic", "client_secret_post"] = "auto"  # noqa: S105  # a method name
    # With SSO on, who may still sign in with a password ("admins" is the break-glass path).
    password_login: Literal["admins", "everyone"] = "admins"  # noqa: S105  # a policy name, not a secret

    _split_groups = field_validator("required_groups", "extra_scopes", mode="before")(_split_list)

    @field_validator("extra_scopes")
    @classmethod
    def _scope_names(cls, value: list[str]) -> list[str]:
        for scope in value:
            if not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,64}", scope):
                raise ValueError(f"not a scope name: {scope!r}")
        return value

    # Compose passes unset variables as empty strings.
    _blank = field_validator("issuer", "client_id", "client_secret", mode="before")(
        lambda v: v or None
    )

    @model_validator(mode="after")
    def _complete(self) -> "SsoConfig":
        if not self.enabled:
            return self
        missing = [
            name
            for name, value in (
                ("issuer", self.issuer),
                ("client_id", self.client_id),
                ("client_secret", self.client_secret),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"SSO is enabled but {', '.join(missing)} is not set")
        issuer = str(self.issuer)
        if not issuer.startswith("https://"):
            raise ValueError("the SSO issuer must be an https:// URL")
        if _MULTI_TENANT.search(issuer):
            raise ValueError(
                "the SSO issuer must name one tenant (use the tenant id, not common,"
                " organizations, or consumers)"
            )
        return self


class PathsConfig(_Strict):
    data_dir: Path = Path("data")
    allowed_roots: list[Path] = Field(default_factory=list)
    # Folders Sigma rules may be imported from (ADR-0006); separate from log folders so a
    # rule set is never watched as logs.
    rule_roots: list[Path] = Field(default_factory=list)
    # Shipped parser templates; None means the copy next to the code (repo or image).
    starter_templates: Path | None = None
    # Shipped query library packs (ADR-0033); None means the copy next to the code.
    library: Path | None = None

    _split_roots = field_validator("allowed_roots", "rule_roots", mode="before")(_split_list)


class IngestConfig(_Strict):
    enabled: bool = True
    poll_interval_s: float = Field(default=2.0, ge=0.2, le=3600)


class LLMConfig(_Strict):
    # Hosts treated as local even if they resolve to public addresses (SPEC 6.1).
    trusted_local_hosts: list[str] = Field(default_factory=list)
    # Store full prompt and response bodies in llm_calls (SPEC 6.4). Hashes are always kept.
    store_bodies: bool = False
    # Ask prompt version (a file in llm/prompts). Change only after the Ask accuracy suite
    # (backend/evals/nl_queries) shows the new version at least as good on your model.
    ask_prompt: str = Field(default="ask.v4", pattern=r"^ask\.v[0-9]+$")

    _split_hosts = field_validator("trusted_local_hosts", mode="before")(_split_list)


class MaintenanceConfig(_Strict):
    enabled: bool = True
    compaction_interval_s: float = Field(default=3600, ge=60)
    retention_interval_s: float = Field(default=86400, ge=60)
    # Retention for data whose source was removed from the configuration.
    orphan_retention_days: int = Field(default=30, ge=1, le=3650)
    # Full log integrity verification (ADR-0022): re-hashes every lake file.
    integrity_interval_s: float = Field(default=86400, ge=300)
    # Threat intel list checks when automatic updates are on (ADR-0023 row 3).
    intel_check_s: float = Field(default=14400, ge=3600)


class BackupConfig(_Strict):
    """Scheduled backups (handoff item 8). Time, count, and on or off are Settings."""

    # Where scheduled backups are written; None means `backups/` in the data folder,
    # which backups themselves never include.
    dir: Path | None = None


class SchedulesConfig(_Strict):
    """Scheduled searches and rules (SPEC 5.5)."""

    enabled: bool = True
    # Wall-clock zone for cron times; IANA name such as America/Los_Angeles.
    timezone: str = "UTC"
    keep_runs: int = Field(default=30, ge=1, le=1000)
    sample_rows: int = Field(default=500, ge=1, le=5000)
    # Each run's range ends this long before its fire time, so events that arrive a little
    # late (relays, batching, file polling) are still inside some run's range.
    lag_seconds: int = Field(default=120, ge=0, le=3600)

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value


class NetworkConfig(_Strict):
    """Outbound proxy for the fixed-host API connectors and Teams or Slack alerts, and an
    extra CA bundle for outbound TLS (ADR-0018). Credentials come from the environment."""

    https_proxy: str | None = Field(default=None, max_length=300)
    proxy_username: str | None = Field(default=None, max_length=200)
    proxy_password: SecretStr | None = None
    ca_bundle: Path | None = None

    _blank = field_validator(
        "https_proxy", "proxy_username", "proxy_password", "ca_bundle", mode="before"
    )(lambda v: v or None)

    @field_validator("https_proxy")
    @classmethod
    def _proxy_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        m = re.fullmatch(
            r"(https?)://([^/@\s:]+|\[[0-9A-Fa-f:]+\])(?::(\d{1,5}))?/?", value.strip()
        )
        if not m:
            raise ValueError(
                "https_proxy must be http://host:port or https://host:port, with no user name"
                " or password in it (set proxy_username and proxy_password instead)"
            )
        return value.strip().rstrip("/")

    @model_validator(mode="after")
    def _pair(self) -> "NetworkConfig":
        if (self.proxy_username is None) != (self.proxy_password is None):
            raise ValueError("set both proxy_username and proxy_password, or neither")
        if self.proxy_username and not self.https_proxy:
            raise ValueError("proxy_username is set but https_proxy is not")
        if self.ca_bundle is not None and not self.ca_bundle.is_file():
            raise ValueError(f"ca_bundle {self.ca_bundle} is not a file")
        return self


class M365Config(_Strict):
    # Move Entra sign-in error codes between classes on this install (D158), on top of the
    # shipped app/content/m365/signin_codes.yaml: {"50074": "failed"} counts MFA interrupts
    # as failures. Classes: failed, interrupted, expired, other.
    signin_classes: dict[str, Literal["failed", "interrupted", "expired", "other"]] = Field(
        default_factory=dict, max_length=500
    )

    @field_validator("signin_classes")
    @classmethod
    def _codes(cls, value: dict[str, str]) -> dict[str, str]:
        for code in value:
            if not str(code).strip().isdigit():
                raise ValueError(f"signin_classes: {code!r} is not an Entra error code")
        return value


MODEL_TIMEOUT_MIN_S, MODEL_TIMEOUT_MAX_S = 5, 3600  # Ask's model time limit, config and UI


class AskConfig(_Strict):
    # Ask runs its query at once when it passes the guard (ADR-0042, D167); false restores
    # click-to-run. Guard, read-only engine, and the caller's sources apply either way.
    auto_run: bool = True
    # The answer step's model call (ADR-0042 condition 4): statements about the rows, each
    # citing event ids. False shows only the code-written headline and the rows, with no
    # model call after the query; for slow CPU-only models.
    summarize: bool = True
    # The longest one Ask model call may take, in seconds (D270): the query call and the
    # summary call each. Waiting for the model's queue is not counted. On a timeout the
    # provider request is closed and the asker keeps whatever results already exist.
    # An Admin's value from Settings > AI providers takes its place (`LLMGate.time_limit`).
    model_timeout_s: int = Field(default=90, ge=MODEL_TIMEOUT_MIN_S, le=MODEL_TIMEOUT_MAX_S)


class AgentsConfig(_Strict):
    # A Claude Code session with no stop record and no record for this long shows as
    # "Ended (no end event)" (owner 2026-11-02): a closed window or a crash sends no stop.
    session_idle_minutes: int = Field(default=120, ge=5, le=10080)
    # Health: a machine whose hooks plugin queue holds records and delivered none for this
    # many days is unhealthy and raises an alert item (owner 2026-11-02).
    queue_stuck_days: int = Field(default=3, ge=1, le=7)
    # ADR-0043: a new agent's "changed" alerts are silent this many days (new MCP servers
    # and tools still alert); and this many blocked or failed tool calls in an hour for one
    # agent raise a high alert.
    learning_days: int = Field(default=14, ge=0, le=60)
    blocked_burst: int = Field(default=10, ge=2, le=10_000)


class SourcesConfig(_Strict):
    # Flap guard for a source that stops, sends again, and stops again the same day
    # (owner, 2026-11-03): its open gap alert notifies again only when the source was back
    # at least this many minutes, and at most this many times a day in all; after that the
    # alert keeps counting and its title says "flapping".
    gap_renotify_min_back: int = Field(default=15, ge=0, le=1440)
    gap_max_notify_per_day: int = Field(default=3, ge=1, le=100)


class AlertsConfig(_Strict):
    """Alert handling numbers (Alerts > Handling, D261): an open alert is overdue once it
    has been open longer than this many days for its severity. Alerts with no severity
    use `overdue_days_low`. Observed and reported only; nothing is enforced."""

    overdue_days_critical: int = Field(default=1, ge=1, le=365)
    overdue_days_high: int = Field(default=3, ge=1, le=365)
    overdue_days_medium: int = Field(default=7, ge=1, le=365)
    overdue_days_low: int = Field(default=30, ge=1, le=365)


class EnrichmentConfig(_Strict):
    # Treat documentation addresses (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24,
    # 2001:db8::/32) as public so a GeoIP file can place them. For the demo install only
    # (D157); a real network never uses these ranges.
    place_documentation_ranges: bool = False


class BrowserConfig(_Strict):
    # The browser extension's ids (ADR-0056 row 5): the receiver at /browser/v1/events
    # answers CORS for `chrome-extension://<id>` of these only, and refuses any other
    # Origin. Chrome and Edge ids are 32 letters a to p. Empty: no browser Origin allowed.
    extension_ids: list[Annotated[str, StringConstraints(pattern=r"^[a-p]{32}$")]] = Field(
        default_factory=list, max_length=10
    )

    _split_ids = field_validator("extension_ids", mode="before")(_split_commas)


class AppConfig(_Strict):
    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    sso: SsoConfig = Field(default_factory=SsoConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    ingest: IngestConfig = Field(default_factory=IngestConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    schedules: SchedulesConfig = Field(default_factory=SchedulesConfig)
    backup: BackupConfig = Field(default_factory=BackupConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    enrichment: EnrichmentConfig = Field(default_factory=EnrichmentConfig)
    m365: M365Config = Field(default_factory=M365Config)
    agents: AgentsConfig = Field(default_factory=AgentsConfig)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    ask: AskConfig = Field(default_factory=AskConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)


def _env_overrides(environ: Mapping[str, str]) -> dict[str, Any]:
    tree: dict[str, Any] = {}
    for key, value in environ.items():
        if not key.startswith(ENV_PREFIX):
            continue
        parts = [p.lower() for p in key[len(ENV_PREFIX) :].split("__") if p]
        if not parts:
            continue
        node = tree
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ConfigError(f"Environment override {key} conflicts with another override")
        node[parts[-1]] = value
    return tree


def _merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: Path | None = None, environ: Mapping[str, str] | None = None) -> AppConfig:
    """Load config from YAML (if present) and apply APP__ env overrides."""
    path = path or DEFAULT_CONFIG_PATH
    environ = os.environ if environ is None else environ
    data: dict[str, Any] = {}
    if path.exists():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"{path} must contain a mapping at the top level")
        data = loaded
    data = _merge(data, _env_overrides(environ))
    try:
        return AppConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"Invalid configuration: {exc}") from exc


def is_loopback_host(host: str) -> bool:
    """True only for loopback addresses. 0.0.0.0 and :: are wildcards, not loopback."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def public_url(config: AppConfig) -> str | None:
    """Where people open the app, for links in alerts (ADR-0007); None on loopback."""
    if config.server.public_url:
        return config.server.public_url.rstrip("/")
    if config.server.public_names:
        return f"https://{config.server.public_names[0]}:{config.server.port}"
    return None
