"""The browser extension's signed build (ADR-0056 row 2, D286).

`GET /api/browser-extension` (admins): the extension id, version, update URL, the
policy values to copy, and the browser sources with their device tokens (Settings >
Browser extension); the first read generates the signing key. `update.xml` and the CRX
are served without a session, since managed browsers fetch them by policy; until an admin
has read the settings once, both answer 404. Router only; the build is in
`app.ai.browser_extension`.
"""

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.ai.browser_extension import CRX_PATH, UPDATE_PATH, Build, ExtensionBuilder, update_xml
from app.api.access import AdminUser, client_ip
from app.api.plugins import TokenOut, token_out
from app.core.errors import NotFoundError
from app.ingest.otlp_tokens import OtlpTokens

router = APIRouter(tags=["browser extension"])
public_router = APIRouter(include_in_schema=False)

CHROME = r"HKLM\SOFTWARE\Policies\Google\Chrome"
EDGE = r"HKLM\SOFTWARE\Policies\Microsoft\Edge"


class BrowserPolicy(BaseModel):
    browser: str
    forcelist_key: str
    forcelist_value: str  # "<id>;<update URL>"
    settings_key: str  # where managed settings go: server_url, token, user, device
    private_mode_value: str  # the policy that turns private windows off, and its value


class BrowserExtensionOut(BaseModel):
    extension_id: str
    version: str
    update_url: str
    crx_sha256: str
    server_url: str  # the managed `server_url` value
    policies: list[BrowserPolicy]
    sources: list[str] = []  # the browser extension sources
    tokens: list[TokenOut] = []  # their device tokens, newest first; never the token itself


@router.get("/browser-extension")
async def browser_extension(request: Request, user: AdminUser) -> BrowserExtensionOut:
    """The signed build and the policy values to copy. The first read generates the
    signing key (audited browser_extension.key_create), or replaces one this install key
    cannot open (browser_extension.key_replace); each signing is audited
    browser_extension.sign. The key itself is never returned."""
    builder: ExtensionBuilder = request.app.state.browser_extension
    ip = client_ip(request)
    build = await run_in_threadpool(builder.current, True, user.user_id, ip)
    assert build is not None  # with create, there is always a build
    entry = f"{build.extension_id};{build.update_url}"
    policies = [
        BrowserPolicy(
            browser=name,
            forcelist_key=rf"{root}\ExtensionInstallForcelist",
            forcelist_value=entry,
            settings_key=rf"{root}\3rdparty\extensions\{build.extension_id}\policy",
            private_mode_value=private,
        )
        for name, root, private in (
            ("Chrome", CHROME, "IncognitoModeAvailability = 1"),
            ("Edge", EDGE, "InPrivateModeAvailability = 1"),
        )
    ]
    server = build.update_url.removesuffix(UPDATE_PATH)
    # Browser sources' tokens only: OTLP tokens stay on Settings > Claude plugins.
    sources = [s.source_id for s in request.app.state.sources.list() if s.kind == "browser"]
    store: OtlpTokens = request.app.state.otlp_tokens
    tokens = [token_out(t) for t in await run_in_threadpool(store.list) if t.source_id in sources]
    return BrowserExtensionOut(
        extension_id=build.extension_id,
        version=build.version,
        update_url=build.update_url,
        crx_sha256=build.sha256,
        server_url=server,
        policies=policies,
        sources=sources,
        tokens=tokens,
    )


async def _public_build(request: Request) -> Build:
    builder: ExtensionBuilder = request.app.state.browser_extension
    build = await run_in_threadpool(builder.current, False, None, client_ip(request))
    if build is None:
        raise NotFoundError("The browser extension has not been set up on this server")
    return build


@public_router.get(UPDATE_PATH)
async def update_manifest(request: Request) -> Response:
    """The update manifest managed browsers read: the current version and its CRX."""
    b = await _public_build(request)
    body = update_xml(b.extension_id, b.codebase, b.version, b.sha256)
    return Response(body, media_type="application/xml", headers={"Cache-Control": "no-store"})


@public_router.get(CRX_PATH)
async def crx(version: str, request: Request) -> Response:
    """The current version's CRX; an older version is gone once a newer one is built."""
    b = await _public_build(request)
    if version != b.version:
        raise NotFoundError("No such version")
    return Response(b.crx, media_type="application/x-chrome-extension")
