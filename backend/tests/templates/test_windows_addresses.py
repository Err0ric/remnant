"""The Windows templates store a client address in the form every other source uses for
that machine (owner list 2026-11-27, item 4). A dual-stack domain controller writes an
IPv4 client as ::ffff:10.0.0.5 in Kerberos events; stored like that, the sign-in never met
the firewall, DNS, and address-page rows of 10.0.0.5. The same four transports, one event."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from app.ingest.records import DecodedLine
from app.templates.loader import load_dir
from app.templates.registry import STARTER_DIR
from app.templates.runtime import TemplateNormalizer
from app.templates.tables import load_tables

pytestmark = pytest.mark.templates
TABLES, _ = load_tables(STARTER_DIR / "maps")
TEMPLATES, _ = load_dir(STARTER_DIR, TABLES)
NOW = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
TITLE = "A Kerberos authentication ticket (TGT) was requested."


def parse(template_id: str, text: str) -> dict[str, Any]:
    norm = TemplateNormalizer(TEMPLATES[template_id], "t", clock=lambda: NOW, tables=TABLES)
    return norm.normalize(DecodedLine(text=text, bytes_invalid=False, truncated=False))


def nxlog(address: str) -> str:
    return json.dumps({
        "EventTime": "2026-10-09 20:44:00", "Hostname": "DC01.corp.example", "EventType": "AUDIT_SUCCESS",
        "Severity": "INFO", "EventID": 4768, "Channel": "Security", "TargetUserName": "dave",
        "IpAddress": address, "IpPort": "49812", "Message": TITLE,
    })  # fmt: skip


def winlogbeat(address: str) -> str:
    return json.dumps({
        "@timestamp": "2026-10-09T20:44:00.000Z", "message": TITLE, "log": {"level": "information"},
        "winlog": {"channel": "Security", "event_id": "4768", "computer_name": "DC01.corp.example",
                   "keywords": ["Audit Success"],
                   "event_data": {"TargetUserName": "dave", "IpAddress": address, "IpPort": "49812"}},
    })  # fmt: skip


def evtx(address: str) -> str:
    return json.dumps({"Event": {
        "System": {"EventID": 4768, "Keywords": "0x8020000000000000", "Channel": "Security",
                   "TimeCreated": {"#attributes": {"SystemTime": "2026-10-09T20:44:00.000000Z"}},
                   "Computer": "DC01.corp.example"},
        "EventData": {"TargetUserName": "dave", "IpAddress": address, "IpPort": "49812"},
    }})  # fmt: skip


def snare(address: str, eid: int = 4768, message: str = "") -> str:
    message = message or (
        f"{TITLE}    Account Information:   Account Name:  dave   Supplied Realm Name: CORP"
        f"    Network Information:   Client Address:  {address}   Client Port:  49812"
    )
    return (
        f"<13>Oct  9 20:44:00 DC01 MSWinEventLog\t1\tSecurity\t4404\tFri Oct 09 20:44:00 2026\t{eid}\t"
        "Microsoft-Windows-Security-Auditing\tN/A\tN/A\tSuccess Audit\tDC01.corp.example\t"
        f"Kerberos Authentication Service\t\t{message}\t905"
    )


TRANSPORTS = [
    ("windows_nxlog_json", nxlog),
    ("windows_winlogbeat", winlogbeat),
    ("windows_evtx", evtx),
    ("windows_snare", snare),
]
# What Windows wrote, and the address the pages know that machine by.
ADDRESSES = [
    ("::ffff:10.20.2.14", "10.20.2.14"),
    ("::ffff:203.0.113.9", "203.0.113.9"),
    ("10.20.2.14", "10.20.2.14"),
    ("2001:db8:20::5", "2001:db8:20::5"),  # a real IPv6 client stays as written
    ("::1", "::1"),
    ("::ffff:0:1", "::ffff:0:1"),  # not an IPv4 address after the prefix
    ("-", None),  # Windows's "none" was never stored
]


@pytest.mark.parametrize(("template_id", "line"), TRANSPORTS, ids=[t for t, _ in TRANSPORTS])
@pytest.mark.parametrize(("written", "stored"), ADDRESSES, ids=[a for a, _ in ADDRESSES])
def test_a_mapped_ipv4_client_is_stored_as_ipv4(
    template_id: str, line: Any, written: str, stored: str | None
) -> None:
    text = line(written)
    row = parse(template_id, text)
    assert row["parse_status"] == "ok", row["parse_errors"]
    assert (row["class_uid"], row["activity_id"], row["actor_user_name"]) == (3002, 3, "dave")
    assert row["src_endpoint_ip"] == stored
    assert row["raw"] == text  # what Windows wrote is still there


def test_snare_reads_the_address_of_a_logon_with_explicit_credentials() -> None:
    message = (
        "A logon was attempted using explicit credentials.    Subject:   Security ID:  S-1-5-21-1000"
        "   Account Name:  carol   Account Domain:  CORP    Account Whose Credentials Were Used:"
        "   Account Name:  svc-backup   Account Domain:  CORP    Network Information:"
        "   Network Address:  10.20.1.6   Port:  0"
    )
    row = parse("windows_snare", snare("", 4648, message))
    assert (row["parse_status"], row["class_uid"]) == ("ok", 3002)
    assert (row["actor_user_name"], row["src_endpoint_ip"]) == ("svc-backup", "10.20.1.6")


def test_snare_stores_no_user_for_a_failed_logon_that_names_no_account() -> None:
    """The message's next label followed the empty name, and its first word was stored: a
    user called Account, who then showed as a targeted username."""
    message = (
        "An account failed to log on.    Subject:   Security ID:  S-1-0-0   Account Name:  -"
        "   Account Domain:  -    Account For Which Logon Failed:   Security ID:  S-1-0-0"
        "   Account Name:     Account Domain:      Network Information:   Workstation Name:  -"
        "   Source Network Address:  203.0.113.9   Source Port:  51234"
    )
    for subject in (
        "-",
        "DC01$",
        "alice",
    ):  # never the Subject's name in its place (review of #759)
        line = snare("", 4625, message.replace("Account Name:  -", f"Account Name:  {subject}"))
        row = parse("windows_snare", line.replace("Success Audit", "Failure Audit"))
        assert (row["parse_status"], row["class_uid"], row["status_id"]) == ("ok", 3002, 2)
        assert row["actor_user_name"] is None, subject
        assert row["src_endpoint_ip"] == "203.0.113.9"


@pytest.mark.parametrize(
    "network",
    ["Network Address:     Port:  0", "Source Network Address:     Source Port:  51234"],
)
def test_snare_stores_no_address_where_the_agent_left_it_out(network: str) -> None:
    """The port's label follows the empty value, and is not an address (review of #759)."""
    message = (
        "A logon was attempted using explicit credentials.    Subject:   Account Name:  carol"
        "   Account Whose Credentials Were Used:   Account Name:  svc-backup"
        f"    Network Information:   {network}"
    )
    row = parse("windows_snare", snare("", 4648, message))
    assert (row["parse_status"], row["actor_user_name"]) == ("ok", "svc-backup")
    assert row["src_endpoint_ip"] is None


@pytest.mark.parametrize("name", ["ANONYMOUS LOGON", "LOCAL SERVICE", "NETWORK SERVICE", "alice"])
def test_snare_stores_a_built_in_account_of_two_words_whole(name: str) -> None:
    """Cut at the space they were users called ANONYMOUS, LOCAL, and NETWORK; the lists of
    accounts that are not people know the whole names (and "anonymous"), not LOCAL or NETWORK."""
    message = (
        "An account was successfully logged on.    Subject:   Security ID:  S-1-5-18"
        "   Account Name:  DC01$   Account Domain:  CORP    New Logon:   Security ID:  S-1-5-7"
        f"   Account Name:  {name}   Account Domain:  NT AUTHORITY   Network Account Name: -"
        "    Network Information:   Workstation Name:  -   Source Network Address:  -   Source Port:  -"
    )
    row = parse("windows_snare", snare("", 4624, message))
    assert (row["parse_status"], row["class_uid"], row["actor_user_name"]) == ("ok", 3002, name)
