#!/usr/bin/env python3
"""A stand-in Microsoft 365 for the demo, so its Copilot conversations go through the real
Microsoft 365 connector code (D284: Copilot is read through the connector only; owner,
2026-11-22). Nothing here ships in the app, and the app is not changed: this wraps
`app.main.create_app` so the app it returns sends connector requests to an
`httpx.MockTransport`, never to Microsoft.

    cd backend && uv run python ../scripts/demo/m365_fake.py <records.jsonl>

starts the server as `app-server` does. The file holds synthetic Management Activity
records, one JSON object per line (`generate.py` writes `<logs>/m365_connector/`). The
fake answers the Entra token request, the subscription calls, content listing (one blob
per UTC hour of CreationTime, Audit.General only), the blobs, and Graph (no records);
anything else is a 404.
"""

from __future__ import annotations

import ipaddress
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

LOGIN, MANAGE, GRAPH = "login.microsoftonline.com", "manage.office.com", "graph.microsoft.com"
GENERAL = "Audit.General"  # the content type that holds Copilot interactions
ADDRESS = "203.0.113.80"  # what the three names resolve to here; never looked up


def _t(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _blobs(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Records by the UTC hour of their CreationTime ("2026-11-21T09")."""
    out: dict[str, list[dict[str, Any]]] = {}
    for line in path.read_text("utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            out.setdefault(str(rec["CreationTime"])[:13], []).append(rec)
    return out


def handler(records: Path) -> Any:
    def handle(req: httpx.Request) -> httpx.Response:
        host, path = req.headers.get("host", req.url.host), req.url.path
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(req.url)).query).items()}
        if host == LOGIN and path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "demo", "expires_in": 3599})
        if host == GRAPH:
            return httpx.Response(200, json={"value": []})
        root = path.split("/activity/feed/", 1)
        if host != MANAGE or len(root) != 2:
            return httpx.Response(404)
        feed = f"https://{MANAGE}{root[0]}/activity/feed"
        if root[1] == "subscriptions/start":
            return httpx.Response(200, json={"contentType": q.get("contentType")})
        if root[1] == "subscriptions/list":
            return httpx.Response(200, json=[{"contentType": GENERAL, "status": "enabled"}])
        blobs = _blobs(records)
        if root[1] == "subscriptions/content":
            start, end = _t(q["startTime"]), _t(q["endTime"])
            # A blob is made once its last record is in, as Microsoft's are.
            last = {h: max(str(r["CreationTime"]) for r in rs) for h, rs in blobs.items()}
            made = {h: t.rstrip("Z") + "Z" for h, t in last.items()}
            listed = [
                {"contentType": GENERAL, "contentId": hour, "contentCreated": made[hour],
                 "contentUri": f"{feed}/audit/{hour}"}
                for hour in sorted(blobs)
                if q.get("contentType") == GENERAL and start <= _t(made[hour]) < end
            ]  # fmt: skip
            return httpx.Response(200, json=listed)
        if root[1].startswith("audit/") and root[1][6:] in blobs:
            return httpx.Response(200, json=blobs[root[1][6:]])
        return httpx.Response(404)

    return handle


def transport(records: Path) -> httpx.MockTransport:
    return httpx.MockTransport(handler(records))


def install(records: Path) -> None:
    """Every app `app.main.create_app` makes from now on reads Microsoft 365 from the fake;
    the Microsoft names resolve to a documentation address without a DNS lookup."""
    import app.core.egress as net
    import app.main as main

    fake = transport(records)
    resolve, make = net._resolve, main.create_app

    def fake_resolve(host: str, port: int) -> Any:
        known = host in (LOGIN, MANAGE, GRAPH)
        return [ipaddress.ip_address(ADDRESS)] if known else resolve(host, port)

    def create_app(*args: Any, **kwargs: Any) -> Any:
        made = make(*args, **kwargs)
        made.state.ingest.api_transport = fake
        return made

    net._resolve = fake_resolve
    main.create_app = create_app  # type: ignore[assignment]  # same signature, wrapped


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    install(Path(sys.argv[1]).resolve())
    from app.launch import run

    raise SystemExit(run())
