"""Microsoft 365 Copilot conversations on AI usage Activity (D284): one row per thread per
person and app from CopilotInteraction records, counted under Microsoft Copilot, scored by
`app.ai.flags` as every row, Microsoft's marks as chips that are never scored, masked as
the other rows, and opening their own events in Logs."""

import json
import zlib
from typing import Any

from tests.integration.test_ai_activity import _get, _now, _write, lab  # noqa: F401  # fixtures


def _copilot(
    at: str,
    user: str,
    app: str,
    thread: str,
    jailbreak: bool = False,
    xpia: bool = False,
    resources: int = 0,
    ip: str = "203.0.113.10",
) -> str:
    read = [
        {"Id": f"r-{i}", "Name": f"doc{i}.docx", "Type": "docx", "Action": "Read",
         "SiteUrl": "https://contoso.example/sites/ops", "XPIADetected": xpia and i == 0}
        for i in range(resources)
    ]  # fmt: skip
    data = {"AppHost": app, "ThreadId": thread, "AccessedResources": read,
            "Messages": [{"Id": "m-1", "isPrompt": True, "JailbreakDetected": jailbreak}]}  # fmt: skip
    return json.dumps({
        "CreationTime": at, "Id": f"6b2f3a10-0000-4000-8000-{zlib.crc32(f"{at}{thread}".encode()):012d}",
        "Operation": "CopilotInteraction", "RecordType": 261, "UserType": 0, "Version": 1,
        "Workload": "Copilot", "UserId": user, "ClientIP": ip,
        "CopilotEventData": data,
    })  # fmt: skip


LINES = [
    _copilot("2026-10-10T09:00:00", "alice@example.com", "Word", "t-1", resources=2),
    _copilot(
        "2026-10-10T09:10:00", "alice@example.com", "Word", "t-1", jailbreak=True, resources=1
    ),
    _copilot("2026-10-10T09:20:00", "alice@example.com", "Word", "t-1"),
    _copilot("2026-10-10T09:30:00", "alice@example.com", "Teams", "t-2", xpia=True, resources=1),
    _copilot("2026-10-10T09:40:00", "bob@example.com", "Word", "t-3"),
]


def _rows(client: Any, **q: Any) -> list[dict[str, Any]]:
    return [r for r in _get(client, **q)["rows"] if r["kind"] == "copilot"]


def test_one_row_per_thread_person_and_app(lab: dict[str, Any]) -> None:  # noqa: F811
    _write(lab["app"], "m365_management_activity", LINES, "m365")
    rows = {(r["person"], r["app_host"]): r for r in _rows(lab["admin"])}
    assert set(rows) == {
        ("alice@example.com", "Word"),
        ("alice@example.com", "Teams"),
        ("bob@example.com", "Word"),
    }
    word = rows[("alice@example.com", "Word")]
    assert word["service_id"] == "microsoft_copilot" and word["service"] == "Microsoft Copilot"
    assert word["activity"] == 3 and word["thread_id"] == "t-1" and word["device"] is None
    assert word["first"].startswith("2026-10-10T09:00") and word["last"].startswith(
        "2026-10-10T09:20"
    )
    assert word["sources"] == ["Microsoft 365"]
    # Unreviewed 2, First seen 2, After hours 1 (a Saturday); the marks are chips only.
    assert word["flags"] == ["unreviewed", "first_seen", "after_hours"] and word["score"] == 5
    assert word["chips"] == ["jailbreak"] and word["resources"] == 3
    teams = rows[("alice@example.com", "Teams")]
    assert teams["chips"] == ["xpia"] and teams["score"] == 5 and teams["resources"] == 1
    assert rows[("bob@example.com", "Word")]["chips"] == []


def test_first_seen_and_approval_from_the_service(lab: dict[str, Any]) -> None:  # noqa: F811
    earlier = _copilot("2026-09-25T10:00:00", "carol@example.com", "Word", "t-0")
    _write(lab["app"], "m365_management_activity", [*LINES, earlier], "m365")
    a, h = lab["admin"], lab["h"]
    assert a.put("/api/ai/services/microsoft_copilot/status", json={"status": "approved"},
                 headers=h).status_code == 200  # fmt: skip
    lab["app"].state.page_cache.clear()
    rows = _rows(a)
    # Used before the window: not First seen; approved: no approval flag.
    assert {tuple(r["flags"]) for r in rows} == {("after_hours",)}
    assert {r["score"] for r in rows} == {1}
    assert "t-0" not in {r["thread_id"] for r in rows}  # outside the window


def test_hidden_names_without_view_people(lab: dict[str, Any], monkeypatch: Any) -> None:  # noqa: F811
    _write(lab["app"], "m365_management_activity", LINES, "m365")
    monkeypatch.setattr("app.api.ai.can_view_people", lambda user: False)
    res = lab["admin"].get("/api/ai/activity", params={"days": 1})
    rows = [r for r in res.json()["rows"] if r["kind"] == "copilot"]
    assert len(rows) == 3 and all(r["person"] == "Hidden" and r["masked"] for r in rows)
    assert "alice" not in res.text and "bob@" not in res.text


def test_the_callers_sources_only(lab: dict[str, Any]) -> None:  # noqa: F811
    _write(lab["app"], "m365_management_activity", LINES, "m365")
    assert _rows(lab["ana"]) == []  # ana reads only the Linux group


def test_the_cap_covers_every_kind(lab: dict[str, Any], monkeypatch: Any) -> None:  # noqa: F811
    late = _copilot("2026-10-10T11:30:00", "alice@example.com", "Word", "t-9")
    _write(lab["app"], "m365_management_activity", [*LINES, late], "m365")
    full = _get(lab["admin"])
    monkeypatch.setattr("app.ai.activity.MAX_ROWS", 2)
    lab["app"].state.page_cache.clear()
    body = _get(lab["admin"])
    assert body["cut"] is True and len(body["rows"]) == 2
    # The newest two of all kinds: the 11:30 conversation and the 11:00 hourly row.
    assert sorted(r["kind"] for r in body["rows"]) == ["copilot", "hourly"]
    # The conversations past the list still count (owner, 2026-12-06).
    assert body["total_rows"] == len(full["rows"]) and body["days"] == full["days"]


def test_a_conversation_opens_its_own_events_in_logs(lab: dict[str, Any], monkeypatch: Any) -> None:  # noqa: F811
    _write(lab["app"], "m365_management_activity", LINES, "m365")
    (word,) = [r for r in _rows(lab["admin"]) if r["thread_id"] == "t-1"]
    q = {"service_id": "microsoft_copilot", "first": word["first"], "last": word["last"],
         "thread": word["thread_id"]}  # fmt: skip
    drill = lab["admin"].get("/api/ai/activity/drill", params=q).json()
    assert "alice" not in drill["sql"] and "{from}" in drill["sql"]
    sql = drill["sql"].replace("{from}", drill["start"]).replace("{to}", drill["end"])
    res = lab["admin"].post("/api/query", json={"sql": sql}, headers=lab["h"])
    assert res.status_code == 200, res.text
    events = res.json()["rows"]
    assert len(events) == 3 and {e[3] for e in events} == {"Word"}
    monkeypatch.setattr("app.api.ai.can_view_people", lambda user: False)
    assert lab["admin"].get("/api/ai/activity/drill", params=q).json()["sql"] == drill["sql"]
    for bad in ("t-1' OR 1=1 --{to}", "t\n1"):
        res = lab["admin"].get("/api/ai/activity/drill", params={**q, "thread": bad})
        assert res.status_code == 400
    quoted = lab["admin"].get("/api/ai/activity/drill", params={**q, "thread": "t-1' OR 1=1 --"})
    assert "'t-1'' OR 1=1 --'" in quoted.json()["sql"]


def test_a_shared_thread_opens_one_persons_part(lab: dict[str, Any]) -> None:  # noqa: F811
    """A Teams meeting thread several people share is one row each; a row's drill narrows
    to its app and the addresses it was read from, never naming the person (D242)."""
    shared = [
        _copilot("2026-10-10T10:00:00", "alice@example.com", "Teams", "t-m", ip="198.51.100.5"),
        _copilot("2026-10-10T10:05:00", "alice@example.com", "Teams", "t-m", ip="198.51.100.5"),
        _copilot("2026-10-10T10:06:00", "bob@example.com", "Teams", "t-m", ip="198.51.100.6"),
    ]
    _write(lab["app"], "m365_management_activity", shared, "m365")
    (row,) = [r for r in _rows(lab["admin"]) if r["thread_id"] == "t-m" and r["activity"] == 2]
    assert row["addresses"] == ["198.51.100.5"]
    q = {"service_id": "microsoft_copilot", "first": row["first"], "last": row["last"],
         "thread": "t-m", "app": row["app_host"], "address": row["addresses"]}  # fmt: skip
    drill = lab["admin"].get("/api/ai/activity/drill", params=q).json()
    assert "alice" not in drill["sql"]
    sql = drill["sql"].replace("{from}", drill["start"]).replace("{to}", drill["end"])
    events = lab["admin"].post("/api/query", json={"sql": sql}, headers=lab["h"]).json()["rows"]
    assert len(events) == 2  # alice's two, not bob's


def test_the_panels_count_the_conversations_the_table_shows(lab: dict[str, Any]) -> None:  # noqa: F811
    """One rule for the panels and the table (owner, 2026-11-21): Copilot's interactions
    count in the day chart, the service donut, and the approval counts as its rows do."""
    _write(lab["app"], "m365_management_activity", LINES, "m365")
    body = _get(lab["admin"], days=1)
    rows = [r for r in body["rows"] if r["kind"] == "copilot"]
    (co,) = [s for s in body["services"] if s["service_id"] == "microsoft_copilot"]
    assert co["events"] == sum(r["activity"] for r in rows) == 5
    assert co["people"] == len({r["person"] for r in rows}) == 2 and co["devices"] == 0
    (day,) = [d for d in body["days"] if d["day"] == "2026-10-10"]
    others = sum(s["events"] for s in body["services"]) - co["events"]
    assert day["events"] == others + 5
    assert body["approval"]["unreviewed"]["people"] >= 2
