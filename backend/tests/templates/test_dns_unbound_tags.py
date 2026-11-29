"""Unbound with `log-tag-queryreply: yes` writes `query:` and `reply:` where it otherwise
writes `info:` (owner list 2026-11-27, item 4). The template is found for such a file, as
it is for an untagged one."""

import pytest

from app.templates.loader import load_dir
from app.templates.matcher import match_templates
from app.templates.registry import STARTER_DIR
from app.templates.tables import load_tables

pytestmark = pytest.mark.templates
TABLES, _ = load_tables(STARTER_DIR / "maps")
TEMPLATES, _ = load_dir(STARTER_DIR, TABLES)


@pytest.mark.parametrize(("query", "reply"), [("info", "info"), ("query", "reply")])
def test_an_unbound_log_file_suggests_the_template_tagged_or_not(query: str, reply: str) -> None:
    lines = []
    for i in range(10):  # Unbound's own log file: no syslog header
        lines.append(f"[1791578{i:03d}] unbound[812:0] {query}: 10.20.1.5 www.example.com. A IN")
        lines.append(
            f"[1791578{i:03d}] unbound[812:0] {reply}: 10.20.1.5 www.example.com. A IN NOERROR 0.012345 0 98"
        )
    found = match_templates(lines, TEMPLATES.values(), TABLES)
    assert found and found[0].template_id == "dns_unbound", [m.template_id for m in found]
