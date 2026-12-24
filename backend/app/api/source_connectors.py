"""/api/sources: Loki and API connector tests, and an API source's stored credentials.
Router only."""

from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, Field, SecretStr, ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.access import AdminUser, audit
from app.api.source_store import _store
from app.core.errors import SourceRejectedError
from app.ingest.connectors.anthropic import AnthropicSettings
from app.ingest.connectors.base import ConnectorError
from app.ingest.connectors.loki import LokiSettings
from app.ingest.connectors.loki import test_connection as loki_test
from app.ingest.connectors.m365 import M365Settings, check_certificate
from app.ingest.connectors.proxmox import ProxmoxSettings
from app.ingest.connectors.registry import API_KINDS, check_on_save, probe, secret_text
from app.ingest.sources import SourceConfig
from app.ingest.watcher import IngestService

router = APIRouter(tags=["sources"])


class ApiCredentials(BaseModel):
    """Credentials for an API source: stored encrypted, never returned or logged.
    Anthropic: api_key. Microsoft 365: certificate_pem and private_key_pem, or
    client_secret, matching the source's auth setting. Proxmox: token_secret."""

    api_key: SecretStr | None = Field(default=None, max_length=512)
    token_secret: SecretStr | None = Field(default=None, max_length=64)
    client_secret: SecretStr | None = Field(default=None, max_length=512)
    certificate_pem: str | None = Field(default=None, max_length=16384)
    private_key_pem: SecretStr | None = Field(default=None, max_length=16384)

    def secret_for(self, source: SourceConfig) -> str:
        if source.kind not in API_KINDS:
            raise SourceRejectedError("Credentials of this kind are for API sources")
        try:
            return secret_text(
                source.kind,
                api_key=_plain(self.api_key),
                token_secret=_plain(self.token_secret),
                client_secret=_plain(self.client_secret),
                certificate_pem=self.certificate_pem,
                private_key_pem=_plain(self.private_key_pem),
                auth=source.m365.auth if source.m365 else "certificate",
            )
        except ConnectorError as exc:
            raise SourceRejectedError(str(exc)) from None


def _plain(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value else None


class LokiTest(LokiSettings):
    secret: SecretStr | None = Field(default=None, max_length=4096)


class LokiStreamGroup(BaseModel):
    labels: dict[str, str]
    streams: int  # streams with these labels, apart from per-id labels


class LokiTestOut(BaseModel):
    lines: int  # lines in the last hour, up to 100
    stream_count: int  # distinct streams among those lines
    groups: list[LokiStreamGroup]  # up to 20, largest first
    ignored_labels: list[str]  # per-id labels left out of the grouping (proc_id, pid, ...)
    newest: str | None


@router.post("/sources/loki/test")
async def test_loki(body: LokiTest, request: Request, user: AdminUser) -> LokiTestOut:
    """One small query with these settings, before a Loki source is saved (ADR-0011)."""
    settings = LokiSettings(**body.model_dump(exclude={"secret"}))
    secret = body.secret.get_secret_value() if body.secret else None
    ingest: IngestService = request.app.state.ingest
    client = ingest.loki_client(settings, secret)
    now = request.app.state.auth.clock()
    outcome: Literal["success", "failure"] = "failure"
    try:
        out = await run_in_threadpool(loki_test, client, now)
        outcome = "success"
    finally:
        await audit(
            request,
            user,
            "source.loki_test",
            {"url": settings.url, "query": settings.query, "auth": settings.auth},
            outcome,
        )
    return LokiTestOut(**out)


async def _check_token(request: Request, config: SourceConfig, secret: str | None) -> None:
    """A Proxmox token with any privilege beyond PVEAuditor's is refused before it is
    stored (ADR-0045 A7)."""
    ingest: IngestService = request.app.state.ingest
    try:
        await run_in_threadpool(
            check_on_save, config.kind, config.proxmox, secret, ingest.api_transport
        )
    except ConnectorError as exc:
        raise SourceRejectedError(str(exc)) from None


class ApiTest(BaseModel):
    """Settings and credentials to try before an API source is saved."""

    kind: Literal["m365", "anthropic", "proxmox"]
    m365: M365Settings | None = None
    anthropic: AnthropicSettings | None = None
    proxmox: ProxmoxSettings | None = None
    credentials: ApiCredentials = ApiCredentials()


class ApiTestOut(BaseModel):
    feeds: dict[str, str]  # feed -> "ok" or why it failed
    thumbprint: str | None = None  # Microsoft 365 certificates: the value Entra shows


def _api_source(kind: Literal["m365", "anthropic", "proxmox"], body: ApiTest) -> SourceConfig:
    try:
        return SourceConfig(
            source_id="connection_test",
            format="json",
            kind=kind,
            m365=body.m365 if kind == "m365" else None,
            anthropic=body.anthropic if kind == "anthropic" else None,
            proxmox=body.proxmox if kind == "proxmox" else None,
        )
    except ValidationError as exc:
        msg = str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
        raise SourceRejectedError(msg) from None


@router.post("/sources/api/test")
async def test_api(body: ApiTest, request: Request, user: AdminUser) -> ApiTestOut:
    """One small read per enabled feed with these settings, before the source is saved.
    Audited source.api_test with the kind and feeds, never the credentials."""
    config = _api_source(body.kind, body)
    secret = body.credentials.secret_for(config)
    ingest: IngestService = request.app.state.ingest
    now = request.app.state.auth.clock()
    settings = config.m365 or config.anthropic or config.proxmox
    if settings is None:
        raise SourceRejectedError(f"Give the {body.kind} settings")
    thumb = None
    if body.credentials.certificate_pem and body.credentials.private_key_pem:
        thumb = check_certificate(
            body.credentials.certificate_pem, body.credentials.private_key_pem.get_secret_value()
        )
    outcome: Literal["success", "failure"] = "failure"
    try:
        feeds = await run_in_threadpool(
            probe, body.kind, settings, secret, now, ingest.api_transport
        )
        outcome = (
            "success" if feeds and all(v.startswith("ok") for v in feeds.values()) else "failure"
        )
    except ConnectorError as exc:
        raise SourceRejectedError(str(exc)) from None
    finally:
        await audit(
            request, user, "source.api_test", {"kind": body.kind, **settings.model_dump()}, outcome
        )
    return ApiTestOut(feeds=feeds, thumbprint=thumb)


@router.put("/sources/{source_id}/credentials", status_code=status.HTTP_204_NO_CONTENT)
async def replace_credentials(
    source_id: str, body: ApiCredentials, request: Request, user: AdminUser
) -> Response:
    """Replace an API source's credentials (a renewed certificate or a new key). Reading
    continues from the saved position. Audited source.credentials, never the values."""
    store = _store(request)
    found = await run_in_threadpool(store.get, source_id)
    secret = body.secret_for(found)
    await _check_token(request, found, secret)
    await run_in_threadpool(store.set_connector_secret, source_id, secret)
    await audit(request, user, "source.credentials", {"source_id": source_id})
    return Response(status_code=status.HTTP_204_NO_CONTENT)
