"""The demo's stored Monthly report (`scripts/demo/report.json`, ADR-0058 O8) is a row as
generating stores it: its sources in scope are named, never empty (an empty list would be
read by every role, with the Admin-only removed-source flag, decision row 12), and they are
the sources its figures read. Its figures parse as stored figures."""

import json
from pathlib import Path

from app.search.report_store import FIGURES

STORED = Path(__file__).resolve().parents[3] / "scripts" / "demo" / "report.json"


def test_the_demo_report_names_the_sources_it_was_generated_over() -> None:
    stored = json.loads(STORED.read_text(encoding="utf-8"))
    assert stored["sources_in_scope"]
    assert stored["sources_in_scope"] == stored["figures"]["sources"]
    assert set(stored["retention_marks"]) == set(stored["sources_in_scope"])
    f = FIGURES.validate_python(stored["figures"])
    assert f"{f.start:%Y-%m}" == stored["month"]
