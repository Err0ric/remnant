"""Copilot interactions are read through the Microsoft 365 connector only (D284, owner
2026-11-21): the audit template parses a CopilotInteraction line only when the connector
sent it. From a file the template fails it with `connector_only`, so Automatic stores it
with the generic parser and no Copilot column is filled; other audit records parse from a
file as before."""

import json
from pathlib import Path

from app.ingest.normalizer import SourceSpec
from app.ingest.records import DecodedLine
from app.templates.loader import parse_template
from app.templates.router import AutoNormalizer
from app.templates.runtime import TemplateNormalizer

TEMPLATE = Path(__file__).parents[3] / "templates" / "starter" / "m365_management_activity.yaml"
COPILOT = json.dumps({
    "CreationTime": "2026-10-14T17:02:11", "Id": "6b2f3a10-0000-4000-8000-000000000002",
    "Operation": "CopilotInteraction", "RecordType": 261, "Workload": "Copilot",
    "UserId": "bob@example.com", "CopilotEventData": {"AppHost": "Word", "ThreadId": "t-1"},
}, separators=(",", ":"))  # fmt: skip
SHAREPOINT = json.dumps({
    "CreationTime": "2026-10-14T17:02:11", "Id": "6b2f3a10-0000-4000-8000-000000000003",
    "Operation": "FileAccessed", "RecordType": 6, "Workload": "SharePoint",
    "UserId": "bob@example.com",
}, separators=(",", ":"))  # fmt: skip


def _auto() -> AutoNormalizer:
    template = parse_template(TEMPLATE.read_text("utf-8"))
    return AutoNormalizer(SourceSpec(source_id="m365", format="json"), [template])


def _line(text: str, connector: bool) -> DecodedLine:
    return DecodedLine(text=text, bytes_invalid=False, truncated=False, connector=connector)


def test_a_copilot_record_parses_from_the_connector() -> None:
    row = _auto().normalize(_line(COPILOT, connector=True))
    assert row is not None and row["template_id"] == "m365_management_activity"
    assert row["ai_thread_id"] == "t-1" and row["ai_app_host"] == "Word"


def test_a_copilot_record_from_a_file_is_not_parsed_by_the_template() -> None:
    row = _auto().normalize(_line(COPILOT, connector=False))
    assert row is not None and row["template_id"] != "m365_management_activity"
    assert row["ai_thread_id"] is None and row["ai_app_host"] is None
    assert "auto_fallback:m365_management_activity" in (row["parse_errors"] or "")
    assert row["raw"] == COPILOT


def test_other_audit_records_parse_from_a_file() -> None:
    row = _auto().normalize(_line(SHAREPOINT, connector=False))
    assert row is not None and row["template_id"] == "m365_management_activity"
    assert row["message"] == "FileAccessed"


def test_no_spelling_of_the_operation_gets_past_it() -> None:
    """The check reads the parsed field, as the mapping does: spacing and escapes in the
    line change nothing."""
    for text in (
        COPILOT.replace('"Operation":', '"Operation" : '),
        COPILOT.replace("CopilotInteraction", "\\u0043opilotInteraction"),
    ):
        row = _auto().normalize(_line(text, connector=False))
        assert row is not None and row["template_id"] != "m365_management_activity", text
        assert row["ai_thread_id"] is None


def test_a_source_set_to_the_template_stores_the_line_unparsed() -> None:
    """A file source whose parser is the audit template itself stores a Copilot line as
    written, failed with `connector_only` and nothing filled."""
    norm = TemplateNormalizer(parse_template(TEMPLATE.read_text("utf-8")), "m365")
    row = norm.normalize(_line(COPILOT, connector=False))
    assert row["parse_status"] == "failed" and "connector_only" in row["parse_errors"]
    assert row["raw"] == COPILOT and row["message"] is None and row["ai_thread_id"] is None
