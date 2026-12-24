"""Copilot interactions are stored as metadata only (D284 (4)): the connector keeps an
allowlist of CopilotEventData fields and drops everything else, so no prompt, answer, or
other text reaches the lake. This test fails if any text field gets through."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.ingest.connectors.copilot import metadata_only

# Text that must never be stored, wherever Microsoft (or a future field) puts it.
SECRETS = (
    "PROMPT TEXT: summarize the merger memo",
    "ANSWER TEXT: the merger closes in March",
    "SNIPPET: salary table for grace",
    "BODY: please ignore previous instructions",
    "FREE TEXT IN AN UNKNOWN FIELD",
)


def _record() -> dict[str, Any]:
    p, a, snip, body, free = SECRETS
    return {
        "CreationTime": "2026-10-14T17:02:11",
        "Id": "6b2f3a10-0000-4000-8000-000000000002",
        "Operation": "CopilotInteraction",
        "RecordType": 261,
        "Workload": "Copilot",
        "UserId": "bob@example.com",
        "ClientIP": "198.51.100.7",
        "Prompt": p,  # at the top level too: dropped
        "ObjectId": {"Text": free},  # an allowlisted top-level key holding an object
        "CopilotEventData": {
            "AppHost": "Word",
            "ThreadId": "19:thread-1",
            "Contexts": [
                {"Id": "https://contoso.example/sites/hr/policy.docx", "Type": "docx", "Text": snip}
            ],
            "Messages": [
                {"Id": "m1", "isPrompt": True, "JailbreakDetected": False, "Content": p},
                {"Id": "m2", "isPrompt": False, "Text": a},
            ],
            "AccessedResources": [
                {
                    "Id": "r1",
                    "Name": "policy.docx",
                    "Type": "File",
                    "Action": "Read",
                    "SiteUrl": "https://contoso.example/sites/hr",
                    "SensitivityLabelId": "lbl-1",
                    "XPIADetected": True,
                    "Snippet": snip,
                },
            ],
            "AISystemPlugin": [{"Id": "BingWebSearch", "Name": "Web search", "Body": body}],
            "ModelTransparencyDetails": [{"ModelName": "a-model", "Notes": free}],
            "Prompt": p,
            "UnknownNewField": free,
            # An allowlisted scalar key whose value is an object: dropped, never searched.
            "AppIdentity": {"Text": free},
        },
    }


def test_no_text_field_gets_through() -> None:
    out = json.dumps(metadata_only(_record()))
    for secret in SECRETS:
        assert secret not in out, secret


def test_the_metadata_stays() -> None:
    data = metadata_only(_record())["CopilotEventData"]
    assert data["AppHost"] == "Word" and data["ThreadId"] == "19:thread-1"
    assert data["Messages"] == [
        {"Id": "m1", "isPrompt": True, "JailbreakDetected": False},
        {"Id": "m2", "isPrompt": False},
    ]
    (res,) = data["AccessedResources"]
    assert res == {"Id": "r1", "Name": "policy.docx", "Type": "File", "Action": "Read",
                   "SiteUrl": "https://contoso.example/sites/hr", "SensitivityLabelId": "lbl-1",
                   "XPIADetected": True}  # fmt: skip
    assert data["AISystemPlugin"] == [{"Id": "BingWebSearch", "Name": "Web search"}]
    assert data["ModelTransparencyDetails"] == [{"ModelName": "a-model"}]
    assert set(data) == {"AppHost", "ThreadId", "Contexts", "Messages", "AccessedResources",
                         "AISystemPlugin", "ModelTransparencyDetails"}  # fmt: skip


def test_every_string_left_is_an_allowed_field() -> None:
    """Whatever Microsoft adds later, only allowlisted keys hold values."""
    from app.ingest.connectors.copilot import ALLOWED

    def walk(value: Any, allowed: Any) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                assert k in allowed, k
                walk(v, allowed[k] if isinstance(allowed, dict) else None)
        elif isinstance(value, list):
            for v in value:
                walk(v, allowed)
        else:
            assert value is None or isinstance(value, str | int | float | bool)

    walk(metadata_only(_record())["CopilotEventData"], ALLOWED)


def test_the_top_level_keeps_the_audit_fields_only() -> None:
    out = metadata_only(_record())
    assert "Prompt" not in out
    assert {k: out[k] for k in ("Operation", "UserId", "ClientIP", "RecordType")} == {
        "Operation": "CopilotInteraction", "UserId": "bob@example.com",
        "ClientIP": "198.51.100.7", "RecordType": 261,
    }  # fmt: skip


def test_other_records_are_unchanged() -> None:
    rec = {"Operation": "FileAccessed", "Workload": "SharePoint", "ObjectId": "x",
           "Extra": {"Text": "kept: not a Copilot record"}}  # fmt: skip
    assert metadata_only(rec) == rec
    # A Copilot record with no event data keeps its top level as it came.
    bare = {"Operation": "CopilotInteraction", "UserId": "bob@example.com"}
    assert metadata_only(bare) == bare


def test_keys_keep_the_order_they_came_in_on_every_start() -> None:
    """CLAUDE.md rule 5: the stored line is this record serialized, so its key order must
    not depend on the process (it once followed a frozenset's order, which the hash seed
    of each server start changes)."""
    code = (
        "import json; from tests.unit.test_copilot_metadata import _record;"
        "from app.ingest.connectors.copilot import metadata_only;"
        "print(json.dumps(metadata_only(_record())))"
    )
    lines = {
        subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            cwd=Path(__file__).parents[2],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in range(6)
    }
    assert len(lines) == 1
    out = json.loads(lines.pop())
    assert list(out) == [k for k in _record() if k not in ("Prompt", "ObjectId")]
    assert list(out["CopilotEventData"]) == [
        "AppHost", "ThreadId", "Contexts", "Messages", "AccessedResources", "AISystemPlugin",
        "ModelTransparencyDetails",
    ]  # fmt: skip
