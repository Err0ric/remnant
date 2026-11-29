"""The browser extension's manifest against the catalog and the rules (ADR-0056 rows 3 and
7): host permissions and the content script on the catalog's AI website hosts only, no
permission beyond the four it needs, and the product name from the branding constant."""

import json
from pathlib import Path

from app.ai.catalog import ServiceDef, _vendor_domain, browser_hosts, is_website, shipped
from app.core.branding import PRODUCT_NAME

EXTENSION = Path(__file__).resolve().parents[3] / "extension"
MANIFEST = json.loads((EXTENSION / "manifest.json").read_text())


def test_manifest_hosts_are_the_catalogs_browser_ai_hosts() -> None:
    hosts = [f"https://*.{d}/*" for d in browser_hosts(shipped())]
    assert MANIFEST["host_permissions"] == hosts
    assert [c["matches"] for c in MANIFEST["content_scripts"]] == [hosts]
    assert "chatgpt.com" in browser_hosts(shipped())


def test_browser_hosts_leave_out_api_ad_and_broad_vendor_domains() -> None:
    hosts = browser_hosts(shipped())
    for gone in ("api.openai.com", "openai.com", "bzr.openai.com", "api.anthropic.com",
                 "generativelanguage.googleapis.com", "huggingface.co", "replit.com",
                 "smithery.ai", "chat.qwen.ai"):  # fmt: skip
        assert gone not in hosts
    svc = [
        ServiceDef(id="site", name="A", kind="chat", domains=("a.example.com", "example.com")),
        ServiceDef(id="site_api", name="B", kind="api", domains=("api.example.com",)),
    ]
    assert browser_hosts(svc) == ["a.example.com"]


def test_a_vendors_own_domain_beside_its_products_is_left_out() -> None:
    """The hosts the vendor-domain rule removes from the shipped catalog, named."""
    removed = sorted(
        d
        for s in shipped()
        if s.kind in ("chat", "coding", "writing", "image", "meetings")
        for d in s.domains
        if _vendor_domain(s, d)
    )
    assert removed == ["openai.com", "x.ai"]  # openai.com also falls to api.openai.com
    hosts = browser_hosts(shipped())
    assert "grok.com" in hosts and "x.ai" not in hosts
    # A vendor named like its product keeps its domain: Windsurf, Mistral, DeepSeek.
    assert {"windsurf.com", "codeium.com", "mistral.ai", "deepseek.com"} <= set(hosts)
    grok = ServiceDef(id="grok", name="Grok", vendor="xAI", kind="chat", domains=("x.ai",))
    assert browser_hosts([grok]) == ["x.ai"]  # the only host it has is kept


def test_manifest_permissions_and_name() -> None:
    assert MANIFEST["manifest_version"] == 3
    assert MANIFEST["permissions"] == ["storage", "alarms", "identity", "identity.email"]
    assert MANIFEST["name"].startswith(PRODUCT_NAME + " ")
    assert MANIFEST["storage"]["managed_schema"] == "schema.json"
    schema = json.loads((EXTENSION / "schema.json").read_text())
    assert sorted(schema["properties"]) == ["device", "server_url", "token", "user"]


def test_api_file_and_asset_hosts_are_not_websites() -> None:
    """The hosts the rule removes from the shipped catalog's browser kinds, named."""
    removed = sorted(
        d
        for s in shipped()
        if s.kind in ("chat", "coding", "writing", "image", "meetings")
        for d in s.domains
        if not is_website(d)
    )
    assert removed == [
        "copilot-proxy.githubusercontent.com",
        "githubcopilot.com",
        "oaiusercontent.com",
    ]
    for host in ("api.example.com", "cdn.example.com", "static-eu.example.com",
                 "files.usercontent.example", "my-proxy.example.com"):  # fmt: skip
        assert not is_website(host)
    for host in ("chatgpt.com", "chat.openai.com", "copilot.cloud.microsoft", "rapid.example.com"):
        assert is_website(host)
