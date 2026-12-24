"""Serving the built web UI: its files, the fallback to index.html for the app's own
paths, and the name of the served build.
"""

import re
from pathlib import Path

from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import HTMLResponse, Response
from starlette.types import Scope

# Built files under assets/ carry an 8-character content hash, e.g. index-BdM5148w.js.
HASHED_ASSET = re.compile(r"assets/[\w.-]+-[A-Za-z0-9_-]{8}\.(?:js|css|woff2?|svg|png|webp)")


def ui_build(static_dir: Path) -> str | None:
    """The served build: the hashed entry script's name in index.html ("index-BdM5148w")."""
    try:
        html = (static_dir / "index.html").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'src="/?assets/([\w.-]+)\.js"', html)
    return m.group(1) if m else None


class SpaStaticFiles(StaticFiles):
    """Serve the web UI; unknown paths (like /setup) get index.html so the app can route them.

    /api/* never falls back, so a missing endpoint stays a 404 instead of an HTML page, and
    neither does assets/*: a chunk an old tab asks for after an update is a 404, which the
    app sees as a failed chunk and reloads once, never an HTML page parsed as a script.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path in ("", ".", "index.html"):
            return self._index(scope)
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if (
                exc.status_code != 404
                or path in ("api", "assets")
                or path.startswith(("api/", "assets/"))
            ):
                raise
            return self._index(scope)
        if HASHED_ASSET.fullmatch(path) and response.status_code == 200:
            # Vite names built files by their content hash: a new build is a new name, so
            # the browser may keep these for a year without asking again.
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    def _index(self, scope: Scope) -> Response:
        """index.html with this response's CSP style nonce, for runtime-injected editor styles."""
        assert self.directory is not None
        html = (Path(self.directory) / "index.html").read_text(encoding="utf-8")
        nonce = scope.get("state", {}).get("csp_nonce", "")
        html = html.replace("<head>", f'<head><meta name="csp-nonce" content="{nonce}">', 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
