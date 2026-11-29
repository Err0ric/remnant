"""ADR-0038 section 8: Around this event: same person or device within 5 minutes, every
source the caller may read, at most 50 rows, newest last, with a Likely cause hint."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.ingest.records import DecodedLine
from app.ingest.writer import LakeWriter
from app.search.around import around
from app.templates.runtime import TemplateNormalizer
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import make_lab
from tests.templates.test_pan_url_host import STAMP, TABLES, THREAT, line

T = datetime(2026, 10, 29, 10, tzinfo=UTC)


def _signin(source: str, when: str, user: str, code: int = 0, **more: Any) -> dict[str, Any]:
    return _row(
        "m365_signin", "successful sign-in", source, createdDateTime=when,
        userPrincipalName=user, status={"errorCode": code, "failureReason": f"code {code}"},
        **more,
    )  # fmt: skip


def test_around_joins_person_and_points_at_the_likely_cause(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    engine = lab["app"].state.engine
    event = _signin("entra2", "2026-10-29T10:00:00Z", "alice@example.com")
    rows = [
        event,
        _signin("m365_signin", "2026-10-29T09:58:00Z", "alice@example.com", 50126),
        _signin("m365_signin", "2026-10-29T10:01:00Z", "bob@example.com",
                deviceDetail={"displayName": "WS-0099"}, ipAddress="198.51.100.9"),
        _signin("m365_signin", "2026-10-29T10:20:00Z", "alice@example.com"),
    ]  # fmt: skip
    LakeWriter(engine._lake).write(rows)
    out = around(engine, None, event["event_id"], T)
    times = [r[0] for r in out.rows]
    assert times == sorted(times) and len(out.rows) == 2  # bob and 10:20 are out
    assert out.likely_cause is not None and out.likely_cause != event["event_id"]
    assert "{from}" in out.sql and "alice@example.com" in out.sql
    # A caller who cannot read the event's source is told it is not there.
    res = lab["ana"].get(f"/api/events/{event['event_id']}/around", params={"at": T.isoformat()})
    assert res.status_code == 404
    ok = lab["admin"].get(f"/api/events/{event['event_id']}/around", params={"at": T.isoformat()})
    assert ok.status_code == 200 and ok.json()["likely_cause"] == out.likely_cause


def test_with_no_failure_a_first_seen_destination_is_the_likely_cause(tmp_path: Path) -> None:
    engine = make_lab(tmp_path)["app"].state.engine
    event = _signin("entra2", "2026-10-29T10:00:00Z", "alice@example.com")
    LakeWriter(engine._lake).write(
        [
            event,
            _signin("m365_signin", "2026-10-15T09:00:00Z", "alice@example.com",
                    appDisplayName="Teams"),
            _signin("m365_signin", "2026-10-29T09:58:00Z", "alice@example.com",
                    appDisplayName="NewApp"),
            _signin("m365_signin", "2026-10-29T09:59:00Z", "alice@example.com",
                    appDisplayName="Teams"),
        ]
    )  # fmt: skip
    out = around(engine, None, event["event_id"], T)
    by_id = {r[out.columns.index("event_id")]: r for r in out.rows}
    assert out.likely_cause is not None and out.likely_rule.startswith("No failure before it")
    cause = by_id[out.likely_cause]
    assert cause[out.columns.index("time")].startswith("2026-10-29T09:58")


def _url(when: datetime, url: str, address: str, *, host_stored: bool = True) -> dict[str, Any]:
    """A Palo Alto URL Filtering row of example\\alice; `host_stored=False` is the row as
    paloalto_threat 1.1.0 stored it, with the address and no destination host."""
    text = line("url", url).replace(STAMP, when.strftime("%Y/%m/%d %H:%M:%S"))
    text = text.replace("203.0.113.77", address)
    row = TemplateNormalizer(THREAT, "fw", clock=lambda: T, tables=TABLES).normalize(
        DecodedLine(text=text, bytes_invalid=False, truncated=False)
    )
    assert row["dst_endpoint_hostname"] and row["dst_endpoint_ip"] == address
    if not host_stored:
        row["dst_endpoint_hostname"] = None
    return row


def test_a_site_reached_before_under_its_address_alone_is_not_new(tmp_path: Path) -> None:
    """Rows stored before the parser kept the website's name hold the same site as an
    address. A named row to that address is the site this person already reached, not a
    first visit; a name at an address they never reached still is."""
    engine = make_lab(tmp_path)["app"].state.engine
    event = _url(T, "www.example.com/a", "198.51.100.4")
    LakeWriter(engine._lake).write(
        [
            event,
            _url(T - timedelta(days=14), "www.example.com/", "198.51.100.4", host_stored=False),
            _url(T - timedelta(minutes=2), "www.example.com/b", "198.51.100.4"),
        ]
    )
    assert around(engine, None, event["event_id"], T).likely_cause is None
    new = _url(T - timedelta(minutes=1), "files.example.net/x", "198.51.100.9")
    LakeWriter(engine._lake).write([new])
    out = around(engine, None, event["event_id"], T)
    assert out.likely_cause == new["event_id"]
    assert out.likely_rule.startswith("No failure before it")
    # A different website at an address reached before only under another name is new.
    other = _url(T - timedelta(seconds=30), "portal.example.org/", "198.51.100.9")
    LakeWriter(engine._lake).write([other])
    assert around(engine, None, event["event_id"], T).likely_cause == other["event_id"]
    # Beside rows that name no host (firewall traffic to the same address), the address is
    # all the history can say: the hint stays by address, as it was before names were stored.
    LakeWriter(engine._lake).write(
        [_url(T - timedelta(days=3), "files.example.net/", "198.51.100.9", host_stored=False)]
    )
    assert around(engine, None, event["event_id"], T).likely_cause is None
