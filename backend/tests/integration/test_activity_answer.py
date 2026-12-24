"""AI usage Activity answers as it did before its hour-row queries read the kept address
observations once: every field of `GET /api/ai/activity`, over 1, 7, and 30 days, as an
Admin and as an Analyst (whose group reads none of these sources), equals what
`origin/main` answered before the change.

`tests/fixtures/ai/activity_answer.json` holds that answer (see its README). The lab has a
row for each kind of match (User-ID, VPN, logon, a sign-in on a leased device, a hold past
its logon, an old mapping, the firewall's own user, another log's user), a handover
(possible), a window split by level with its flags judged on the whole window, a device
with no match, a Claude Code session, and closed days read from the AI rollup, among them
a User-ID login on the day before, kept in `ai_ident`. The service account's login there
does not reach this answer; `test_address_spans` and `test_ai_rollup` test that rule."""

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.templates.loader import parse_template
from tests.integration.test_addresses import add_source, logon_line, userid_line
from tests.integration.test_ai_activity import (
    DNS_TIMES,
    ROOT,
    _dns,
    _gp,
    _hook,
    _signin,
    _source,
    _write,
)
from tests.integration.test_example_searches import _pan_dhcp
from tests.integration.test_schedules import NOW, make_lab

ANSWER = Path(__file__).parent.parent / "fixtures" / "ai" / "activity_answer.json"


@pytest.fixture(autouse=True)
def _now(pin_now: Callable[[datetime], None]) -> None:
    pin_now(NOW)


def _day9(line: str) -> str:
    return line.replace("Oct 10", "Oct  9").replace("2026/10/10", "2026/10/09")


def _logout(user: str, ip: str, at: str) -> str:
    return userid_line(user, ip, at).replace("USERID,login", "USERID,logout")


def _firewall_rows() -> list[str]:
    """A URL Filtering row with the firewall's own user, at 10:44 from 10.40.0.10."""
    spec = parse_template((ROOT / "templates" / "starter" / "paloalto_threat.yaml").read_text())
    url = next(x.input for x in spec.tests if x.name.startswith("URL Filtering row"))
    url = url.replace("Oct  9 20:44:00", "Oct 10 10:44:00").replace(
        "2026/10/09 20:44:00", "2026/10/10 10:44:00"
    )
    return [url.replace("10.20.1.5", "10.40.0.10")]


def activity_answer(tmp_path: Path) -> dict[str, Any]:
    lab = make_lab(tmp_path)
    app, a, h = lab["app"], lab["admin"], lab["h"]
    for sid, template in (("dns", "dns_bind"), ("pan", "paloalto_threat"), ("gw", "cef_generic")):
        _source(lab, tmp_path, sid, template)
    work = {"enabled": False, "work_days": [5], "work_start": "08:00", "work_end": "10:00"}
    assert a.put("/api/ai/watch", json=work, headers=h).status_code == 200
    hooks = [
        _hook("2026-10-10T10:00:00Z", "claude_hooks.pre_tool_use", tool_name="mcp__wiki__search",
              mcp_server_name="wiki", mcp_tool_name="search"),
        _hook("2026-10-10T10:00:05Z", "claude_hooks.post_tool_use_failure", tool_name="Bash"),
    ]  # fmt: skip
    _write(app, "claude_hooks", hooks, "hooks")
    uid = [
        userid_line("alice", "10.40.0.5", "10:30:00"),
        userid_line("alice", "10.40.0.5", "11:00:00"),
        userid_line("alice", "10.40.0.9", "08:00:00"),
        userid_line("alice", "10.40.0.13", "09:00:00"),
        _logout("alice", "10.40.0.13", "09:30:00"),
        userid_line("alice", "10.40.0.14", "09:00:00"),
        _logout("alice", "10.40.0.14", "09:30:00"),
        # Closed days, kept in `ai_ident` (the service account's does not reach the answer).
        _day9(userid_line("carol", "10.40.0.20", "09:00:00")),
        _day9(userid_line("svc-backup", "10.40.0.21", "09:00:00")),
    ]
    _write(app, "paloalto_userid", uid, "uid")
    _write(app, "paloalto_globalprotect", [_gp("10:30:00", "gateway-connected", "alice",
                                                "10.40.0.6")], "gp")  # fmt: skip
    leases = [
        _pan_dhcp("10:00:00", "10.40.0.8", "00:00:5e:00:53:0a", "WS-0099", day=10),
        _pan_dhcp("08:00:00", "10.40.0.13", "00:00:5e:00:53:0b", "WS-0077", day=10),
    ]
    _write(app, "paloalto_system", leases, "fw")
    _write(app, "m365_signin", [_signin("10:10:00", "alice@example.com", "WS-0099")], "m365")
    _write(app, "paloalto_threat", _firewall_rows(), "pan")
    cef = ("<134>Oct 10 10:50:00 gw01 CEF:0|ExampleCorp|WebGW|1.0|allow|Web request|1|"
           "src=10.40.0.11 suser=bob dhost=chatgpt.com")  # fmt: skip
    _write(app, "cef_generic", [cef], "gw")
    logons = [
        logon_line("alice", "10.40.0.7", "10:30:00"),
        logon_line("alice", "10.40.0.12", "09:00:00"),
        logon_line("bob", "10.40.0.12", "09:30:00"),
    ]
    add_source(lab, tmp_path, "dc", "windows_nxlog_json", logons)
    dns = (
        [_dns(t) for t in DNS_TIMES]
        + [_dns("10:40", ip) for ip in ("10.40.0.5", "10.40.0.6", "10.40.0.7", "10.40.0.8")]
        + [_dns("08:20", "10.20.1.5"), _dns("08:50", "10.40.0.9"), _dns("10:40", "10.40.0.9")]
        + [_dns("09:10", "10.40.0.12"), _dns("09:50", "10.40.0.12")]
        + [_dns(t, "10.40.0.13") for t in ("09:10", "09:50", "10:05")]
        + [_dns("09:00", "10.40.0.14", d, s) for d in range(2, 10) for s in range(15)]
        + [_dns(t, "10.40.0.14", 10, s) for t in ("09:10", "09:50") for s in range(15)]
        + [_dns("10:05", "10.40.0.14", 10, s) for s in range(30)]
        + [_dns(t, "10.40.0.20", 9) for t in ("09:10", "09:40")]
        + [_dns("09:20", "10.40.0.21", 9)]
        + [_dns(t, "10.99.0.8", 8) for t in DNS_TIMES]
    )
    _write(app, "dns_bind", dns, "dns")
    assert app.state.ai_rollup.run().built >= 1
    app.state.ai_rollup.refresh_today()
    out: dict[str, Any] = {}
    for who in ("admin", "ana"):
        for days in (1, 7, 30):
            app.state.page_cache.clear()
            res = lab[who].get("/api/ai/activity", params={"days": days})
            assert res.status_code == 200, res.text
            out[f"{who} {days}"] = res.json()
    return out


def test_activity_answers_as_before_the_kept_observations_were_read_once(
    tmp_path: Path,
) -> None:
    assert activity_answer(tmp_path) == json.loads(ANSWER.read_text())
