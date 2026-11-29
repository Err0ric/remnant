"""What the browser extension may send (ADR-0056; owner, 2026-11-22): metadata only, strict
types and bounds, unknown fields dropped, and refusals that never echo a value."""

import json
from typing import Any

import pytest

from app.core.errors import ParamInvalidError
from app.ingest.browser import MAX_RECORDS, Upload, Visit, line, parse

BASE = {"time": "2026-11-23T09:00:00+01:00", "host": "claude.ai", "extension_version": "1.0.0"}


def _one(**rec: Any) -> Any:
    (got,) = parse(json.dumps({"records": [{**BASE, **rec}]}).encode()).records
    return got


def _refused(rec: dict[str, Any]) -> str:
    with pytest.raises(ParamInvalidError) as exc:
        parse(json.dumps({"records": [{**BASE, **rec}]}).encode())
    return str(exc.value)


@pytest.mark.parametrize(
    ("sent", "host"),
    [
        ("chatgpt.com", "chatgpt.com"),
        ("https://ChatGPT.com/c/8f2e?model=x#top", "chatgpt.com"),
        ("user@ai.example:443/new", "ai.example"),
        ("gemini.google.com.", "gemini.google.com"),
    ],
)
def test_the_host_is_cut_to_the_host_name(sent: str, host: str) -> None:
    assert _one(kind="paste", count=1, total_chars=5, host=sent).host == host


@pytest.mark.parametrize(
    "rec",
    [
        {"kind": "paste", "count": "3", "total_chars": 5},  # a number as text
        {"kind": "paste", "count": True, "total_chars": 5},  # a boolean
        {"kind": "paste", "count": 0, "total_chars": 5},  # below the bound
        {"kind": "prompt", "count": 1, "total_chars": 10**9},  # above it
        {"kind": "paste", "count": 1, "total_chars": 5, "account": "x" * 201},
        {"kind": "paste", "count": 1, "total_chars": 5, "host": "not a host"},
        {"kind": "paste", "count": 1, "total_chars": 5, "time": "2026-11-23T09:00:00"},  # no zone
        {
            "kind": "visit",
            "start": "2026-11-23T09:00:00Z",
            "end": "2026-11-23T08:00:00Z",
            "active_seconds": 5,
        },  # ends before it starts
        {"kind": "keystrokes", "count": 1},
    ],
)
def test_strict_types_and_bounds(rec: dict[str, Any]) -> None:
    _refused(rec)


@pytest.mark.parametrize(
    "rec",
    [
        {"kind": "paste", "count": "SECRET words", "total_chars": 5},
        {"kind": "SECRET words", "count": 1},  # Pydantic's own message quotes the tag
        {"kind": "paste", "count": 1, "total_chars": 5, "host": "SECRET words"},
        {"kind": "paste", "count": 1, "total_chars": 5, "account": "SECRET words" * 20},
        {"kind": "paste", "count": 1, "total_chars": 5, "time": "SECRET words"},
        {
            "kind": "upload",
            "count": 1,
            "total_bytes": 1,
            "files": [{"name": "a", "size": "SECRET words"}],
        },
    ],
)
def test_a_refusal_names_the_place_never_the_value(rec: dict[str, Any]) -> None:
    msg = _refused(rec)
    assert msg.startswith("records.0") and "SECRET" not in msg


def test_unknown_fields_are_dropped_before_the_line_is_built() -> None:
    rec = _one(
        kind="upload", count=1, total_bytes=10, text="typed words", prompt="the prompt",
        title="Page title", content="file body",
        files=[{"name": "Q3 Plan.PDF", "size": 10, "content": "file body", "type": "exe"}],
    )  # fmt: skip
    assert isinstance(rec, Upload)
    stored = line(rec, "192.0.2.10", "tok-1").decode()
    for gone in ("typed words", "the prompt", "Page title", "file body", '"text"', '"title"',
                 '"content"', '"prompt"', "exe"):  # fmt: skip
        assert gone not in stored
    got = json.loads(stored)
    assert got["event"] == "browser.upload" and got["time"] == "2026-11-23T08:00:00Z"
    assert got["files"] == [{"name": "Q3 Plan.PDF", "type": "pdf", "size": 10}]
    assert got["client"] == "192.0.2.10" and got["token_id"] == "tok-1"


def test_file_names_are_capped_and_typed_by_extension_only() -> None:
    rec = _one(kind="upload", count=2, total_bytes=2,
               files=[{"name": "a" * 300 + ".txt", "size": 1}, {"name": "README", "size": 1}])  # fmt: skip
    assert len(rec.files[0].name) == 200 and rec.files[0].type is None  # the cut lost ".txt"
    assert rec.files[1].type is None


def test_a_visit_reports_its_latest_time() -> None:
    rec = _one(kind="visit", time="2026-11-23T09:00:00Z", start="2026-11-23T09:00:00Z",
               end="2026-11-23T09:30:00Z", active_seconds=600)  # fmt: skip
    assert isinstance(rec, Visit) and rec.latest().isoformat() == "2026-11-23T09:30:00+00:00"


def test_at_most_500_records() -> None:
    one = {**BASE, "kind": "paste", "count": 1, "total_chars": 1}
    assert len(parse(json.dumps({"records": [one] * MAX_RECORDS}).encode()).records) == 500
    with pytest.raises(ParamInvalidError, match="max_length 500"):
        parse(json.dumps({"records": [one] * (MAX_RECORDS + 1)}).encode())
    with pytest.raises(ParamInvalidError):
        parse(b'{"records": []}')


def _visit(start: str, end: str, active: int) -> dict[str, Any]:
    return {"kind": "visit", "start": start, "end": end, "active_seconds": active}


@pytest.mark.parametrize(
    ("rec", "rule"),
    [
        (_visit("2026-11-23T09:00:00Z", "2026-11-23T08:59:00Z", 0), "end_before_start"),
        (_visit("2026-11-22T08:00:00Z", "2026-11-23T09:00:00Z", 60), "visit_over_a_day"),
        (_visit("2026-11-23T08:59:00Z", "2026-11-23T09:00:00Z", 86_400), "active_over_visit"),
        (_visit("2026-11-23T08:50:00Z", "2026-11-23T09:00:00Z", 661), "active_over_visit"),
    ],
)
def test_a_visit_is_consistent(rec: dict[str, Any], rule: str) -> None:
    msg = _refused(rec)
    assert msg == f"records.0.visit: {rule}"  # the rule, never a time or a number sent


def test_active_seconds_may_round_past_the_visit_by_a_minute() -> None:
    rec = _one(**_visit("2026-11-23T08:50:00Z", "2026-11-23T09:00:00Z", 660))
    assert isinstance(rec, Visit) and rec.active_seconds == 660
