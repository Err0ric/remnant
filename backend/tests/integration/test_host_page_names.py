"""The host page names no person without View people in AI usage, as the address page does,
and no Logs link on either page carries a name (owner, 2026-12-06).

On a host's page, "What it did" leaves out each activity's user, "Users" keeps its number
and lists no name, a record line's summary drops its user, and How it connects names each
activity by its sign-in outcome or its class, never by a line. Every "Open in Logs" or
"View in Logs" link of the address and host pages filters by addresses, devices, kinds,
and outcomes, never by a person, and selects no person column, for a viewer without the
permission. bob, an analyst in ana's group granted the permission, and the administrator,
who always has it, get the answers as before. Raw log lines stay as stored: Logs access is
its own permission.
"""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.ai.drill import PERSON_COLUMN
from app.core.schema import COLUMN_NAMES
from app.ingest.writer import LakeWriter
from app.search.entity_graph import CLASS_NAMES, CONNECTION_LABELS, SIGNIN_LABELS
from tests.integration.test_address_page_names import lab as names_lab  # noqa: F401  # fixture
from tests.integration.test_addresses import USERID, add_source
from tests.integration.test_addresses import lab as address_lab  # noqa: F401  # fixture
from tests.integration.test_ai_usage import lab as ai_lab  # noqa: F401  # fixture
from tests.integration.test_schedules import FIX

HOST = "web-01"  # sshd: alice, bob, carol, and deploy sign in; pam's session lines name them
FIREWALL = "pa-fw01"  # User-ID logins, dave's GlobalProtect tunnel, bob's and carol's traffic
RANGE = {"start": "2026-10-09T00:00:00Z", "end": "2026-10-10T12:00:00Z"}
PEOPLE = ("alice", "bob", "carol", "dave", "deploy", "mallory")


@pytest.fixture
def lab(names_lab: dict[str, Any], tmp_path: Path) -> dict[str, Any]:  # noqa: F811  # fixture
    """The address page's lab (ana without View people, bob with it, one group), the group
    reading the sshd lines of web-01 and the firewall's traffic too (bob's and carol's
    sessions through pa-fw01, allowed and denied)."""
    admin, h = names_lab["admin"], names_lab["h"]
    traffic = (FIX / "paloalto_traffic" / "sample.log").read_text().splitlines()
    add_source(names_lab, tmp_path, "pa_traffic", "paloalto_traffic", traffic)
    body = {"source_ids": ["userid", "dc_logons", "gp", "lin_auth", "pa_traffic"]}
    res = admin.put(f"/api/groups/{names_lab['gid']}/sources", json=body, headers=h)
    assert res.status_code == 200, res.text
    return names_lab


def _summary(client: Any, value: str = HOST, kind: str = "host") -> dict[str, Any]:
    res = client.get("/api/entities/summary", params={"kind": kind, "value": value, **RANGE})
    assert res.status_code == 200, res.text
    out: dict[str, Any] = res.json()
    return out


def _graph(client: Any, value: str = HOST, kind: str = "host") -> dict[str, Any]:
    params = {"mode": "entity", "kind": kind, "value": value, **RANGE}
    res = client.get("/api/entities/graph", params=params)
    assert res.status_code == 200, res.text
    out: dict[str, Any] = res.json()
    return out


def _named(text: str) -> list[str]:
    return [p for p in PEOPLE if p in text.lower()]


def test_what_it_did_names_no_user_without_view_people(lab: dict[str, Any]) -> None:
    named, hidden = _summary(lab["bob"]), _summary(lab["ana"])
    assert {"alice", "bob"} <= {a["user"] for a in named["activities"]}
    assert {"alice", "bob"} <= {a["user"] for a in _summary(lab["admin"])["activities"]}
    assert named["names_hidden"] is False
    assert hidden["names_hidden"] is True
    assert all(a["user"] is None for a in hidden["activities"])
    # Rows by different users are one row: every event is still counted, once.
    assert sum(a["events"] for a in hidden["activities"]) == sum(
        a["events"] for a in named["activities"]
    )
    # A permitted viewer's row still opens its user's events; this one's opens by no name.
    assert any("'bob'" in a["search_sql"] for a in named["activities"])
    for a in hidden["activities"]:
        assert not _named(a["search_sql"]), a["search_sql"]


def test_users_lists_no_name_without_view_people(lab: dict[str, Any]) -> None:
    named, hidden = _summary(lab["bob"]), _summary(lab["ana"])
    assert {"alice", "bob"} <= {t["value"] for t in named["targets"] if t["kind"] == "user"}
    admin = _summary(lab["admin"])
    assert {"alice", "bob"} <= {t["value"] for t in admin["targets"] if t["kind"] == "user"}
    assert [t for t in hidden["targets"] if t["kind"] == "user"] == []
    # The numbers are the same for every viewer who reads the same sources.
    assert hidden["users"] > 0
    for key in ("users", "sign_ins", "succeeded", "failed", "hosts", "events", "addresses"):
        assert hidden[key] == named[key], key
    hosts = [t for t in named["targets"] if t["kind"] == "host"]
    assert [t for t in hidden["targets"] if t["kind"] == "host"] == hosts


def test_a_record_line_on_a_host_says_no_user_without_view_people(lab: dict[str, Any]) -> None:
    """A User-ID line stored before #425 keeps its whole record as its message: on the
    firewall's page it reads as a summary of its fields, and its user is one of them."""
    t = datetime(2026, 10, 10, 9, 0, tzinfo=UTC)
    row: dict[str, Any] = dict.fromkeys(COLUMN_NAMES)
    row.update(
        event_id=str(uuid.uuid4()), source_id="userid", template_id="paloalto_userid",
        template_version="1", time=t, time_observed=t, raw=USERID, raw_bytes_invalid=False,
        parse_status="ok", classification="local_only", owner_id="system", class_uid=3002,
        activity_id=1, status_id=1, actor_user_name="example\\carol",
        src_endpoint_ip="10.20.1.5", device_hostname=FIREWALL,
        message=USERID.split(f" {FIREWALL} ", 1)[1],
    )  # fmt: skip
    LakeWriter(lab["app"].state.engine._lake).write([row])
    named, hidden = _summary(lab["admin"], FIREWALL), _summary(lab["ana"], FIREWALL)
    assert any("carol" in a["example"] for a in named["activities"])
    assert hidden["names_hidden"] is True
    assert not any("carol" in a["example"] for a in hidden["activities"])
    # Succeeded's sign-in that is not on Sign-in succeeded is this record, on its template's
    # card: the summary says so for this viewer, and a line-named card for the other.
    assert hidden["lines_named"] is False and named["lines_named"] is True
    g = _graph(lab["ana"], FIREWALL)
    cards = [c for c in _lane(g, 2) if c["group"] == "Authentication"]
    elsewhere = [c for c in cards if c["label"] not in SIGNIN_LABELS.values()]
    assert hidden["succeeded_by_line"] == sum(c["events"] for c in elsewhere) == 1


def _rows(lab: dict[str, Any], sql: str) -> list[Any]:
    res = lab["admin"].post("/api/query", json={"sql": sql, **RANGE}, headers=lab["h"])
    assert res.status_code == 200, res.text
    return sorted(json.dumps(r) for r in res.json()["rows"])


def _ids(lab: dict[str, Any], sql: str) -> list[str]:
    res = lab["admin"].post("/api/query", json={"sql": sql, **RANGE}, headers=lab["h"])
    assert res.status_code == 200, res.text
    at = res.json()["columns"].index("event_id")
    return sorted(str(r[at]) for r in res.json()["rows"])


def _lane(g: dict[str, Any], lane: int) -> list[dict[str, Any]]:
    return [c for c in g["cards"] if c["lane"] == lane]


def _bare(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in c.items() if k != "search_sql"} for c in cards]


def test_how_it_connects_names_no_card_by_a_line_without_view_people(
    lab: dict[str, Any],
) -> None:
    named, hidden = _graph(lab["bob"]), _graph(lab["ana"])
    # pam's "session closed for user bob" is a card of its own for a permitted viewer,
    # named by its line and found by its words, as before.
    assert any("for user bob" in c["label"] for c in _lane(named, 2))
    assert any("for user bob" in c["label"] for c in _lane(_graph(lab["admin"]), 2))
    # Without the permission an activity is its sign-in outcome or its class, never a line.
    plain = {*SIGNIN_LABELS.values(), *CONNECTION_LABELS.values(), *CLASS_NAMES.values()}
    assert {c["label"] for c in _lane(hidden, 2)} <= plain
    for c in hidden["cards"]:
        assert not _named(c["label"]), c["label"]
        assert not _named(c["search_sql"] or ""), c["search_sql"]
    # Every event is still on one card, and the other lanes are as for every viewer.
    total = sum(c["events"] for c in _lane(named, 2))
    assert sum(c["events"] for c in _lane(hidden, 2)) == total
    others = (0, 1, 3)
    assert [_bare(_lane(hidden, x)) for x in others] == [_bare(_lane(named, x)) for x in others]
    # Each card opens its own events in Logs.
    for c in _lane(hidden, 2):
        assert len(_ids(lab, c["search_sql"])) == c["events"], c["label"]


@pytest.mark.parametrize(
    ("kind", "value"), [("host", HOST), ("host", FIREWALL), ("ip", "10.20.1.6")]
)
def test_an_outcome_card_counts_what_it_did_counts_without_view_people(
    lab: dict[str, Any], kind: str, value: str
) -> None:
    """One outcome, one name, one number: pam's session lines are on Sign-out, User-ID's
    logins on Sign-in succeeded, and firewall traffic on its connection outcome ("Connection
    denied", What it did's "Denied"), as What it did counts them, never on cards of their own
    words or under a card that repeats its heading; the summary says none of Succeeded is
    elsewhere."""
    s, g = _summary(lab["ana"], value, kind), _graph(lab["ana"], value, kind)
    seen = 0
    for group, labels in (
        ("Authentication", SIGNIN_LABELS),
        ("Network activity", CONNECTION_LABELS),
    ):
        cards = {c["label"]: c["events"] for c in _lane(g, 2) if c["group"] == group}
        assert set(cards) <= set(labels.values()), group
        seen += len(cards)
        for outcome, label in labels.items():
            did = sum(
                a["events"]
                for a in s["activities"]
                if a["kind"] == group and a["outcome"] == outcome.replace(" ", "_")
            )
            assert cards.get(label, 0) == did, label
        if group == "Authentication":
            assert cards.get(SIGNIN_LABELS["succeeded"], 0) == s["succeeded"]
    assert seen and s["succeeded_by_line"] == 0
    assert not [c for c in _lane(g, 2) if c["label"] == c["group"] == "Network activity"]


def test_raw_lines_stay_as_stored_without_view_people(lab: dict[str, Any]) -> None:
    """A line is shown as Logs shows it (Logs access is its own permission): an activity's
    example and, on hover, a sign-in card's or a connection card's newest line keep the
    words they hold. No other card's hover is a line."""
    summary = _summary(lab["ana"])
    assert any(_named(a["example"]) for a in summary["activities"])
    outcomes = {*SIGNIN_LABELS.values(), *CONNECTION_LABELS.values()}
    for value in (HOST, FIREWALL):
        hinted = [c for c in _graph(lab["ana"], value)["cards"] if c["hint"]]
        assert hinted and {c["label"] for c in hinted} <= outcomes, value
        assert all(c["lane"] == 2 for c in hinted), value
        if value == HOST:
            assert any(_named(c["hint"]) for c in hinted)
        else:
            assert {c["label"] for c in hinted} & set(CONNECTION_LABELS.values())


def _links(client: Any, kind: str, value: str) -> list[str]:
    """Every Logs link the page offers: Open in Logs and View all (the summary's), each
    sign-in slice, each activity's View in Logs, each card's, and an address's sections."""
    s, g = _summary(client, value, kind), _graph(client, value, kind)
    out = [s["search_sql"], *(x["search_sql"] for x in s["sign_in_slices"])]
    out += [a["search_sql"] for a in s["activities"]]
    out += [c["search_sql"] for c in g["cards"] if c["search_sql"]]
    for name in ("dhcp", "dns", "access", "ai") if kind == "ip" else ():
        res = client.get(f"/api/addresses/{value}/sections/{name}", params=RANGE)
        assert res.status_code == 200, res.text
        out += [x for x in res.json()["links"] if x]
    return out


@pytest.mark.parametrize(
    ("kind", "value"),
    [("host", HOST), ("host", FIREWALL), ("ip", "10.20.1.6"), ("ip", "10.20.1.5")],
)
def test_no_logs_link_names_anyone_without_view_people(
    lab: dict[str, Any], kind: str, value: str
) -> None:
    links = _links(lab["ana"], kind, value)
    assert len(links) > 3
    for sql in links:
        assert not _named(sql), sql
        # No person column either: the rows a link opens name no one (Logs shows no User).
        assert PERSON_COLUMN not in sql, sql
        # And no empty condition in SQL a person may edit.
        assert "AND true" not in sql, sql
    # A permitted viewer's links show who, as before.
    assert all(PERSON_COLUMN in sql for sql in _links(lab["bob"], kind, value))
    # The page's own links open the same events for every viewer.
    hidden, named = _summary(lab["ana"], value, kind), _summary(lab["bob"], value, kind)
    pairs = [(hidden["search_sql"], named["search_sql"])]
    pairs += [
        (a["search_sql"], b["search_sql"])
        for a, b in zip(hidden["sign_in_slices"], named["sign_in_slices"], strict=True)
    ]
    for a, b in pairs:
        assert _ids(lab, a) == _ids(lab, b)
