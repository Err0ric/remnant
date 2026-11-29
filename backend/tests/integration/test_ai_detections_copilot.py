"""AI detections on Microsoft 365 Copilot records (ADR-0055 rules 1 to 4, D287): each rule
fires on one interaction and not on another, its switch stops it alone, its item opens the
conversation in Logs and names no one without View people in AI usage, and its chip shows
on the matching AI usage Activity row and no other (row 4). Synthetic data only."""

import json
from typing import Any

import pytest

from app.ai import detections
from tests.integration.test_ai_activity import _write
from tests.integration.test_ai_copilot import _copilot
from tests.integration.test_ai_detections import TEXT, _check, _defaults, lab  # noqa: F401

SECRET, PUBLIC = "lbl-0000-secret", "lbl-0000-public"


def _line(at: str, user: str, thread: str, labels: tuple[str, ...] = (),
          plugins: tuple[str, ...] = (), agent: str | None = None, **kw: Any) -> str:  # fmt: skip
    """A Copilot interaction as the connector writes it, with label and plugin ids."""
    record = json.loads(_copilot(f"2026-10-10T{at}:00", user, "Word", thread, **kw))
    data = record["CopilotEventData"]
    data["AccessedResources"] += [
        {"Id": f"r-l{i}", "Type": "docx", "SensitivityLabelId": x} for i, x in enumerate(labels)
    ]
    data["AISystemPlugin"] = [{"Id": p, "Name": "a connector"} for p in plugins]
    if agent:
        data["AppIdentity"] = agent
    return json.dumps(record)


LINES = [
    _line("10:10", "alice@example.com", "t-1", jailbreak=True),  # rule 1 fires
    _line("10:15", "bob@example.com", "t-2"),  # nothing marked
    _line("10:20", "alice@example.com", "t-3", xpia=True, resources=1),  # rule 2 fires
    _line("10:30", "carol@example.com", "t-4", labels=(SECRET,)),  # rule 3 fires
    _line("10:35", "dave@example.com", "t-5", labels=(PUBLIC,)),  # a label not chosen
    _line("10:40", "erin@example.com", "t-6", plugins=("plugin-0042",)),  # rule 4 fires
    # More of erin's t-6 that is no hit: in the hour, and in the hour before.
    _line("10:41", "erin@example.com", "t-6"),
    _line("10:42", "erin@example.com", "t-6", plugins=("BingWebSearch",)),
    _line("09:50", "erin@example.com", "t-6"),
    _line("10:45", "frank@example.com", "t-7", plugins=("BingWebSearch",)),  # Microsoft's own
    _line("10:50", "erin@example.com", "t-8", plugins=("plugin-0042",)),  # a second conversation
    _line("10:55", "grace@example.com", "t-9", agent="Copilot.Studio.agent-0001"),  # an agent
    _line("10:56", "heidi@example.com", "t-10", agent="Copilot.MicrosoftCopilot.Word"),  # own
]


@pytest.fixture
def copilot(lab: dict[str, Any]) -> dict[str, Any]:  # noqa: F811
    _write(lab["app"], "m365_management_activity", LINES, "m365")
    body = {"enabled": True, "detections": {**_defaults(lab["admin"]), "labels": [SECRET]}}
    assert lab["admin"].put("/api/ai/watch", json=body, headers=lab["h"]).status_code == 200
    return lab


def _copilot_items(app: Any) -> dict[tuple[str, str], dict[str, Any]]:
    return {k: v for k, v in _check(app).items() if k[0] in detections.COPILOT_RULES}


def test_each_copilot_rule_fires_on_its_interaction_and_not_on_another(
    copilot: dict[str, Any],
) -> None:
    found = _copilot_items(copilot["app"])
    assert set(found) == {
        ("copilot_jailbreak", "alice@example.com"), ("copilot_xpia", "alice@example.com"),
        ("copilot_label", "carol@example.com"), ("copilot_connector", "erin@example.com"),
        ("copilot_connector", "grace@example.com"),  # a Copilot Studio agent is one too
    }  # fmt: skip
    jb = found[("copilot_jailbreak", "alice@example.com")]
    assert jb["severity"] == "high" and jb["why"].startswith("Microsoft marked 1 Copilot")
    assert "attempt" not in jb["why"] and json.loads(jb["row_keys"]) == ["t-1"]
    assert found[("copilot_xpia", "alice@example.com")]["severity"] == "high"
    label = found[("copilot_label", "carol@example.com")]
    assert label["severity"] == "medium" and SECRET in label["why"]
    assert (label["service"], label["hit_hour"]) == ("microsoft_copilot", "2026-10-10T10")
    erin = found[("copilot_connector", "erin@example.com")]
    # One item for erin's hour, about both her conversations, its count theirs.
    assert "plugin-0042" in erin["why"] and erin["count"] == 2
    assert json.loads(erin["row_keys"]) == ["t-6", "t-8"]
    assert "Copilot.Studio.agent-0001" in found[("copilot_connector", "grace@example.com")]["why"]


def test_every_hit_is_read_however_many(
    copilot: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Copilot rules page through their hits in a fixed order: none is left unread."""
    monkeypatch.setattr(detections, "MAX_ROWS", 1)
    assert len(_copilot_items(copilot["app"])) == 5


def test_labels_none_chosen_keep_rule_3_off(copilot: dict[str, Any]) -> None:
    body = {"enabled": True, "detections": {**_defaults(copilot["admin"]), "labels": []}}
    assert copilot["admin"].put("/api/ai/watch", json=body, headers=copilot["h"]).status_code == 200
    assert detections.Settings().labels == ()
    assert "copilot_label" not in {r for r, _ in _copilot_items(copilot["app"])}


@pytest.mark.parametrize("off", detections.COPILOT_RULES)
def test_a_copilot_rule_turned_off_stops_only_that_rule(copilot: dict[str, Any], off: str) -> None:
    body = {"enabled": True, "detections": {**_defaults(copilot["admin"]), off: False}}
    assert copilot["admin"].put("/api/ai/watch", json=body, headers=copilot["h"]).status_code == 200
    assert {r for r, _ in _copilot_items(copilot["app"])} == set(detections.COPILOT_RULES) - {off}


def test_the_item_opens_its_conversation_and_names_no_one_masked(
    copilot: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _check(copilot["app"])
    a = copilot["admin"]
    items = a.get("/api/alerts").json()["items"]
    (item,) = [i for i in items if i["rule"] == "copilot_connector" and "erin" in i["title"]]
    assert "erin" in item["title"] and "{from}" in item["drill"]
    sql = item["drill"].replace("{from}", "2026-10-10T00:00:00+00:00")
    sql = sql.replace("{to}", "2026-10-11T00:00:00+00:00")
    res = a.post("/api/query", json={"sql": sql}, headers=copilot["h"])
    assert res.status_code == 200, res.text
    # Its hits only: t-6's and t-8's plugin-0042 interactions, as many as the item counts,
    # though t-6 holds three more that are no hit.
    assert len(res.json()["rows"]) == item["count"] == 2
    with copilot["app"].state.meta.connect() as con:  # stored without names (D242)
        for r in con.execute("SELECT * FROM alert_items WHERE rule LIKE 'copilot_%'"):
            assert "erin" not in " ".join(str(r[k]) for k in TEXT) and r["row_keys"]
    monkeypatch.setattr("app.api.alert_items.can_view_people", lambda user: False)
    items = a.get("/api/alerts").json()["items"]
    mine = [i for i in items if i["rule"] in detections.COPILOT_RULES]
    assert len(mine) == 5 and "erin" not in json.dumps(mine) and "alice" not in json.dumps(mine)


def test_a_chip_on_the_matching_activity_row_and_not_on_another(copilot: dict[str, Any]) -> None:
    _check(copilot["app"])
    copilot["app"].state.page_cache.clear()
    res = copilot["admin"].get("/api/ai/activity", params={"days": 1})
    assert res.status_code == 200, res.text
    chips = {r["thread_id"]: r["chips"] for r in res.json()["rows"] if r["kind"] == "copilot"}
    assert chips["t-6"] == chips["t-8"] == ["copilot_connector"]
    assert chips["t-4"] == ["copilot_label"] and chips["t-10"] == []
    assert chips["t-7"] == [] and chips["t-5"] == [] and chips["t-2"] == []
    # Rules 1 and 2 are Microsoft's marks, already the row's own chips: shown once.
    assert chips["t-1"] == ["jailbreak"] and chips["t-3"] == ["xpia"]
    # Chips add no score points.
    rows = {r["thread_id"]: r for r in res.json()["rows"] if r["kind"] == "copilot"}
    assert rows["t-6"]["score"] == rows["t-7"]["score"]
