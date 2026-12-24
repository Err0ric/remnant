"""/api/sources: what an OTLP source's senders install: the collector config, the hooks
plugin, and the ingest token. Router only."""

from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from app.ai.claude_plugin import SCRIPT_SHA256
from app.ai.claude_plugin import VERSION as PLUGIN_VERSION
from app.ai.claude_plugin import build_managed as build_plugin_bundle
from app.ai.claude_plugin import build_zip as build_plugin_zip
from app.api.access import AdminUser, audit
from app.api.source_store import _store
from app.auth.tls import resolve_tls
from app.core import clock
from app.core.branding import PRODUCT_NAME
from app.core.errors import ConfigError, NotFoundError, ParamInvalidError, SourceRejectedError
from app.ingest.agent import AgentOs
from app.ingest.agent import render as render_agent

router = APIRouter(tags=["sources"])


@router.get("/sources/{source_id}/agent-config")
async def agent_config(
    source_id: str,
    request: Request,
    user: AdminUser,
    os: AgentOs = "windows",
    # The name in the server's certificate, when agents connect by address (self-signed).
    server_name: Annotated[
        str | None,
        Query(max_length=253, pattern=r"^[A-Za-z0-9]([A-Za-z0-9-]{0,62})(\.[A-Za-z0-9-]{1,63})*$"),
    ] = None,
) -> PlainTextResponse:
    """OpenTelemetry Collector config for an agent group (ADR-0017 row 2). Holds no secret:
    the token is read from a file on the endpoint. Audited source.agent_config."""
    found = await run_in_threadpool(_store(request).get, source_id)
    if found.kind != "otlp":
        raise SourceRejectedError("Agent configs are for OTLP sources")
    base = request.app.state.public_url or str(request.base_url).rstrip("/")
    text = render_agent(os, f"{base}/api/otlp", source_id, PRODUCT_NAME, server_name)
    await audit(
        request,
        user,
        "source.agent_config",
        {"source_id": source_id, "os": os, "server_name": server_name},
    )
    name = f"{PRODUCT_NAME.lower()}-agent-{source_id}-{os}.yaml"
    return PlainTextResponse(
        text,
        media_type="application/yaml",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


class OtlpToken(BaseModel):
    token: str


# The hooks plugin (ADR-0026). A pilot user is an email or an OS user name.
PilotUser = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9._%+@\\-]{1,254}$")
]


class ClaudePluginIn(BaseModel):
    # Only these people send while the plugin rolls out (empty: everyone who has it).
    pilot_users: list[PilotUser] = Field(default_factory=list, max_length=200)
    # Where the plugin sends: the address people's machines reach this server at. Fixed in
    # the plugin; nothing on the machine or in a session can change it.
    server_url: str | None = Field(default=None, max_length=300)
    # One plugin per platform (ADR-0026 amendment 2026-10-29 row 3).
    platform: Literal["windows", "posix"] = "posix"
    # A bundle for endpoint management: the plugin plus the machine-wide hooks.conf that
    # wins over the plugin's own copy (row 7). Off: the plugin's own config holds it all.
    managed: bool = False
    # Bundle this server's certificate when it is the generated self-signed one, so the
    # scripts check the server against it (row 16). Never a switch to skip checking.
    trust_server_certificate: bool = True
    # The named token the package carries (D127): an existing one by id, or a new one
    # with this name. Earlier packages keep sending until their token is revoked.
    token_id: str | None = Field(default=None, max_length=64)
    token_name: str | None = Field(default=None, min_length=1, max_length=80)


class ClaudePluginInfo(BaseModel):
    version: str
    script_sha256: str  # the macOS and Linux script, as before
    scripts: dict[str, str]  # platform -> SHA-256 of its script
    self_signed: bool  # this server serves its generated self-signed certificate


@router.get("/sources/claude-plugin")
async def claude_plugin_info(request: Request, _: AdminUser) -> ClaudePluginInfo:
    """The hooks plugins' version and the SHA-256 of each script, to check a copy against."""
    return ClaudePluginInfo(
        version=PLUGIN_VERSION,
        script_sha256=SCRIPT_SHA256["posix"],
        scripts=dict(SCRIPT_SHA256),
        self_signed=_self_signed_pem(request) is not None,
    )


def _self_signed_pem(request: Request) -> bytes | None:
    """This server's certificate when it is the generated self-signed one (public)."""
    try:
        tls = resolve_tls(request.app.state.config)
    except ConfigError:
        return None
    if tls is None or not tls.self_signed:
        return None
    return tls.cert.read_bytes()


def _plugin_url(raw: str) -> str:
    parts = urlsplit(raw.strip())
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host or parts.query or parts.fragment:
        raise ParamInvalidError("Give the server address, for example https://siem.example:8080")
    if parts.username or parts.password:
        raise ParamInvalidError("The address cannot hold a user name or password")
    if parts.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        raise ParamInvalidError("Use https: the token travels with every record")
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


@router.post("/sources/{source_id}/claude-plugin")
async def claude_plugin(
    source_id: str, body: ClaudePluginIn, request: Request, user: AdminUser
) -> Response:
    """The hooks plugin for this OTLP source as a zip: server address, a named token (an
    existing one, or a new one: earlier packages keep sending until theirs is revoked),
    content on only when the source keeps content, and the pilot list. Audited
    source.claude_plugin with the token id and name (never the token)."""
    store = _store(request)
    found = await run_in_threadpool(store.get, source_id)
    if found.kind != "otlp":
        raise SourceRejectedError("The Claude plugin sends to an OTLP source")
    base = body.server_url or request.app.state.public_url
    if not base:
        raise ParamInvalidError("Give the address people's machines reach this server at")
    url = _plugin_url(base)
    send_content = bool(found.otlp_keep_content)
    ca = _self_signed_pem(request) if body.trust_server_certificate else None
    tokens = request.app.state.otlp_tokens
    if body.token_id:
        owner, token = await run_in_threadpool(tokens.plain, body.token_id)
        if owner != source_id:
            raise NotFoundError("No such token for this source")
        token_id, token_name = body.token_id, None
    else:
        label = body.token_name or f"{body.platform} {clock.now():%Y-%m-%d}"
        made, token = await run_in_threadpool(tokens.create, source_id, label, user.user_id)
        token_id, token_name = made.token_id, made.name
    if body.managed:
        data = build_plugin_bundle(url, token, send_content, body.pilot_users, body.platform, ca)
    else:
        data = build_plugin_zip(url, token, send_content, body.pilot_users, body.platform, ca)
    sha = SCRIPT_SHA256[body.platform]
    await audit(
        request,
        user,
        "source.claude_plugin",
        {
            "source_id": source_id,
            "server_url": url,
            "send_content": send_content,
            "pilot_users": body.pilot_users,
            "version": PLUGIN_VERSION,
            "platform": body.platform,
            "managed": body.managed,
            "server_certificate": ca is not None,
            "script_sha256": sha,
            "token_id": token_id,
            "token_name": token_name,
        },
    )
    kind = "managed" if body.managed else "plugin"
    name = f"{PRODUCT_NAME.lower()}-claude-hooks-{body.platform}-{kind}-{source_id}.zip"
    return Response(
        data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Script-Sha256": sha,
            "Cache-Control": "no-store",
        },
    )


@router.post("/sources/{source_id}/otlp-token")
async def rotate_otlp_token(source_id: str, request: Request, user: AdminUser) -> OtlpToken:
    """A new ingest token for an OTLP source; the old one stops working at once. Shown
    once, stored hashed, audited source.otlp_token (never the token)."""
    token = await run_in_threadpool(_store(request).issue_otlp_token, source_id)
    await audit(request, user, "source.otlp_token", {"source_id": source_id})
    return OtlpToken(token=token)
