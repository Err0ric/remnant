"""The monthly figures (ADR-0058 PR 9): each is what its page's own function returns, for
the same range, zone, and viewer (decision row 6), and none holds a person, device,
address, or row key (decision row 10, T103).

The lab has two log sources with rule matches (one rule's run kept only part of its
matches, one match has no event time), shared and system alerts of each kind (one closed
by a person, one raised before the window), and AI use: DNS to an Unreviewed service from
addresses User-ID names as alice and a domain controller names as bob, a leased device,
and a Claude Code session with an MCP server. An Admin reads every source; ana, an Analyst
without View people in AI usage, reads two."""

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import fields, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.ai import flags
from app.ai.activity import STATUSES
from app.ai.watch_summary import SIGNALS_SQL
from app.alerts.metrics import KINDS, SEVERITIES
from app.auth.users import User
from app.core.errors import QueryTimeoutError
from app.core.windows import bounds
from app.detect.matches import LEVELS, NO_LEVEL
from app.engine.views import permitted_sources
from app.ingest.writer import LakeWriter
from app.meta.db import MetaDB
from app.search import report
from app.search.report import (
    CHECKS,
    Deps,
    Figures,
    Month,
    blind_spans,
    month,
    monthly,
    whole,
)
from app.search.report_text import VERSION, render
from tests.integration.test_addresses import add_source, logon_line, userid_line
from tests.integration.test_ai_activity import _dns, _hook, _source, _write
from tests.integration.test_example_searches import _pan_dhcp
from tests.integration.test_schedules import NOW, _lake_rows, make_lab

LATER = datetime(2026, 11, 3, 16, 0, tzinfo=UTC)  # October's report opens on the 2nd at 16:00
AGO = "2026-06-01T00:00:00+00:00"  # when the lab's sources were added: before every range
US = timedelta(microseconds=1)


@pytest.fixture(autouse=True)
def _now(pin_now: Callable[[datetime], None]) -> None:
    pin_now(NOW)


def _user(lab: dict[str, Any], name: str) -> User:
    with lab["app"].state.meta.connect() as con:
        uid = con.execute("SELECT user_id FROM users WHERE username = ?", (name,)).fetchone()[0]
    user = lab["app"].state.auth.users.get(uid)
    assert user is not None
    return user


def _added_before(lab: dict[str, Any]) -> None:
    """`SourceStore.add` stamps the real clock: date the sources before the lab's ranges."""
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE sources SET created_at = ?", (AGO,))


def _added_on(lab: dict[str, Any], source_id: str, at: str) -> None:
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE sources SET created_at = ? WHERE source_id = ?", (at, source_id))


def _stamp(at: datetime | None) -> str | None:
    """An event time as the runner stores it (DuckDB's text of a UTC time)."""
    if at is None:
        return None
    text = at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")
    return f"{text}+00"


def seed_matches(meta: MetaDB, at: datetime, source: str | None = None) -> None:
    """Rule runs and their matches, as the runner stores them (test_detection_counts):
    "SSH failed password" (medium) on lin_auth, one match with no event time and one before
    the window; "Windows logon burst" (high) on win_dc and on lin_auth's first event, by a
    run that counted 1,500 and kept 3. `source`: one rule's one match on that source."""
    day = timedelta(days=1)
    # (title, level, run's sources, counted, [(event id, time, source)])
    rules: list[tuple[str, str, list[str], int | None, list[tuple[str, datetime | None, str]]]]
    if source is not None:
        rules = [("Late rule", "high", [source], None, [("late-1", at, source)])]
    else:
        rules = [
            ("SSH failed password", "medium", ["lin_auth"], None,
             [("e1", at - 7 * day, "lin_auth"), ("e2", at - 5 * day, "lin_auth"),
              ("e0", None, "lin_auth"), ("e9", at - 40 * day, "lin_auth")]),
            ("Windows logon burst", "high", ["win_dc", "lin_auth"], 1500,
             [("e1", at - 7 * day, "lin_auth"), ("e4", at - 7 * day, "win_dc"),
              ("e5", at - day, "win_dc")]),
        ]  # fmt: skip
    with meta.connect() as con:
        con.execute(
            "INSERT INTO rule_imports VALUES ('imp-r', '/rules', 'admin', '2026-11-01', 1, 1, 0,"
            " 1, 0)"
        )
        for i, (title, level, read, counted, matches) in enumerate(rules):
            sha, rule, run = f"sha-r{i}", f"rule-r{i}", f"run-r{i}"
            product = "windows" if title.startswith("Windows") else "linux"
            con.execute(
                "INSERT INTO rule_versions VALUES (?, ?, ?, 'j.doe', ?, 'stable', ?,"
                " NULL, NULL, '[]', 'title: x', 'imp-r')",
                (sha, rule, title, level, product),
            )
            con.execute(
                "INSERT INTO rules VALUES (?, ?, 'r.yml', 1, 'imp-r', '2026-11-01')", (rule, sha)
            )
            con.execute(
                "INSERT INTO rule_runs VALUES (?, ?, ?, 'admin', '2026-11-08', ?, ?, 'ok', ?, ?,"
                " 5, ?, NULL)",
                (run, rule, sha, (at - 60 * day).isoformat(), (at + day).isoformat(),
                 counted or len(matches), len(matches), json.dumps(read)),
            )  # fmt: skip
            con.executemany(
                "INSERT INTO rule_matches VALUES (?, ?, ?, ?)",
                [(run, e, _stamp(t), src) for e, t, src in matches],
            )


def _figures(lab: dict[str, Any], who: str, m: Month, now: datetime = NOW) -> Figures:
    app = lab["app"]
    user = _user(lab, who)
    return monthly(Deps.of(app.state), user, permitted_sources(app.state.meta, user), m, now)


def _alerts(lab: dict[str, Any]) -> None:
    """Shared and system alerts of each kind: a High one open 20 days (overdue), one
    closed by ana after a day, a gap, a shared saved search, one raised before the window."""
    app, clock = lab["app"], lab["clock"]
    items = app.state.alert_items
    items._clock = clock
    ana = app.state.auth.users.get(lab["ids"]["ana"])
    for days, kind, subject, sources, extra in (
        (40, "rule", "old", ["lin_auth"], {}),
        (20, "rule", "win", ["win_dc"], {"severity": "high"}),
        (10, "rule", "lin", ["lin_auth"], {}),
        (5, "gap", "dns", ["dns"], {"severity": "medium"}),
        (3, "schedule", "mine", ["lin_auth"], {"owner_id": lab["ids"]["ana"], "shared": True}),
        (2, "ai_watch", "svc", ["dns"], {"severity": "high"}),
    ):
        clock.now = NOW - timedelta(days=days)
        item = items.raise_item(kind, subject, subject.title(), ref_id=subject, sources=sources,
                                **extra)  # fmt: skip
        if subject == "lin":
            clock.now = NOW - timedelta(days=9)
            items.close(item.item_id, ana, "resolved", None, None)
    clock.now = NOW


def _ai(lab: dict[str, Any], tmp_path: Path) -> None:
    """DNS to ChatGPT (Unreviewed) from alice's and bob's addresses over ten days, with a
    busy last day, a leased device, and alice's Claude Code session with an MCP server."""
    app = lab["app"]
    for sid, template in (("dns", "dns_bind"), ("uid", "paloalto_userid"),
                          ("hooks", "claude_hooks"), ("fw", "paloalto_system")):  # fmt: skip
        _source(lab, tmp_path, sid, template)
    hooks = [
        _hook("2026-10-10T10:00:00Z", "claude_hooks.pre_tool_use", tool_name="mcp__wiki__search",
              mcp_server_name="wiki", mcp_tool_name="search"),
        _hook("2026-10-10T10:00:05Z", "claude_hooks.post_tool_use_failure", tool_name="Bash"),
    ]  # fmt: skip
    _write(app, "claude_hooks", hooks, "hooks")
    uid = [
        userid_line("alice", "10.40.0.5", "10:30:00"),
        userid_line("alice", "10.40.0.14", "09:00:00"),
        userid_line("alice", "10.40.0.14", "09:00:00").replace("USERID,login", "USERID,logout"),
    ]
    _write(app, "paloalto_userid", uid, "uid")
    _write(app, "paloalto_system", [_pan_dhcp("10:00:00", "10.40.0.8", "00:00:5e:00:53:0a",
                                               "WS-0099", day=10)], "fw")  # fmt: skip
    logons = [logon_line("bob", "10.40.0.12", "09:30:00")]
    add_source(lab, tmp_path, "dc", "windows_nxlog_json", logons)
    dns = (
        [_dns(t) for t in ("08:00", "08:10", "11:00")]
        + [_dns("10:40", ip) for ip in ("10.40.0.5", "10.40.0.8")]
        + [_dns(t, "10.40.0.12") for t in ("09:10", "09:50")]
        + [_dns("09:00", "10.40.0.14", d, s) for d in range(2, 10) for s in range(15)]
        + [_dns("09:10", "10.40.0.14", 10, s) for s in range(60)]
    )
    _write(app, "dns_bind", dns, "dns")
    assert app.state.ai_rollup.run().built >= 1
    app.state.ai_rollup.refresh_today()


@pytest.fixture
def lab(tmp_path: Path) -> dict[str, Any]:
    out = make_lab(tmp_path)
    app = out["app"]
    _ai(out, tmp_path)
    seed_matches(app.state.meta, NOW)
    _alerts(out)
    # ana's group reads Linux and DNS: fewer sources than the Admin, with AI use among them.
    out["admin"].put(f"/api/groups/{out['gid']}/sources", json={"source_ids": ["lin_auth", "dns"]},
                     headers=out["h"])  # fmt: skip
    _added_before(out)
    app.state.overview._clock = lambda: NOW
    app.state.page_cache.clear()
    return out


def _window() -> Month:
    """The Dashboard's 30-day window as a month: its start up to now."""
    start, _, _ = bounds("30d", NOW, "UTC")
    return Month(start, NOW, NOW - US)


def vars_of(x: Any) -> dict[str, Any]:
    return {f.name: getattr(x, f.name) for f in fields(x)}


def _day(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(UTC).date().isoformat()


@pytest.mark.parametrize("who", ["admin", "ana"])
def test_monthly_over_the_dashboards_window_equals_each_pages_answer(
    lab: dict[str, Any], who: str
) -> None:
    c, m = lab[who], _window()
    # The pages first: the report's Health summary is the one the Overview just built.
    det = c.get("/api/dashboard/sections", params={"window": "30d", "part": "detections"})
    assert det.status_code == 200, det.text
    d = det.json()["detections"]
    met = c.get("/api/alerts/metrics", params={"start": m.start.isoformat(),
                                               "end": m.end.isoformat()})  # fmt: skip
    assert met.status_code == 200, met.text
    a = met.json()
    act = c.get("/api/ai/activity", params={"start": m.start.isoformat(), "end": NOW.isoformat()})
    assert act.status_code == 200, act.text
    ai = act.json()
    over = c.get("/api/overview").json()
    inv = c.get("/api/ai/inventory/count").json()
    f = _figures(lab, who, m)

    assert (f.detections.events, f.detections.matches) == (d["matches"]["value"],
                                                           d["matches"]["extra"])  # fmt: skip
    assert (f.detections.rules, f.detections.rules_on) == (d["rules_matched"]["value"],
                                                           d["rules_matched"]["extra"])  # fmt: skip
    assert f.detections.rules_on == over["rules_enabled"]
    assert f.detections.busiest == [(s["label"], sum(s["counts"])) for s in d["by_rule"]][:5]
    for key in ("by_top_level", "undated", "capped", "kept_per_run"):
        assert getattr(f.detections, key) == d[key], key

    for key in ("opened", "opened_by_kind", "opened_by_severity", "opened_open", "closed",
                "closed_not_timed", "open", "open_by_severity", "overdue",
                "overdue_by_severity"):  # fmt: skip
        assert getattr(f.alerts, key) == a[key], key
    assert (f.alerts.closed_by_person, f.alerts.median_s) == (a["time_to_close"]["count"],
                                                              a["time_to_close"]["median_s"])  # fmt: skip
    assert f.alerts.overdue_days == a["thresholds"]

    for key in ("people", "devices", "approval", "sensitive", "cut", "total_rows", "panels_cut"):
        assert getattr(f.ai, key) == ai[key], key
    # The sources that can show AI use, by template and kind, not the rows the month held
    # (owner, 2026-12-08): the DNS source, the hooks, and the Windows sources (their
    # template writes DNS lookups), never a Linux sign-in or a firewall's system log.
    assert f.ai.sources == (["dc", "dns", "hooks", "win_dc"] if who == "admin" else ["dns"])
    assert [vars_of(s) for s in f.ai.services] == ai["services"]
    assert [vars_of(x) for x in f.ai.days] == [
        {k: x[k] for k in ("day", "events", "people", "flagged")} for x in ai["days"]
    ]
    page_top = [r for r in ai["rows"] if r["score"] > 0][:5]
    assert [vars_of(s) for s in f.ai.sessions] == [
        {"service_id": r["service_id"], "service": r["service"], "kind": r["kind"],
         "flags": {x: ai["points"][x] for x in r["flags"]}, "score": r["score"],
         "day": _day(r["last"])}
        for r in page_top
    ]  # fmt: skip
    assert (f.ai.to_review, f.ai.not_approved) == (inv["to_review"], inv["not_approved"])

    s = over["source_summary"]
    assert (f.health.total, f.health.healthy, f.health.idle) == (s["total"], s["healthy"],
                                                                 s["idle"])  # fmt: skip
    assert f.health.quiet == [w["source_id"] for w in s["quiet"]]
    assert f.health.as_of == datetime.fromisoformat(over["generated_at"])

    # The lab is not empty for either viewer: each part was compared on real numbers.
    assert f.detections.events and f.alerts.opened and f.ai.days and f.health.total
    if who == "admin":
        assert f.ai.sessions and f.detections.capped and f.detections.undated
        assert f.health.removed is False and f.restricted is False
    else:
        assert f.sources == ["dns", "lin_auth"] and f.restricted is True
        assert f.health.removed is None  # asked for an Admin's report only


def test_every_place_that_asks_which_sources_show_ai_use_calls_one_function(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`shows_ai_use` is the one rule (owner, 2026-12-08): the report's figure is its answer,
    and both places in the text that ask (the AI usage note and "Needs a source that shows
    AI use") read that figure only."""
    calls: list[list[str]] = []

    def spy(templates: dict[str, str | None], sources: list[str]) -> list[str]:
        calls.append(sorted(sources))
        return ["lin_quiet"]

    monkeypatch.setattr(report, "shows_ai_use", spy)
    f = _figures(lab, "admin", _window())
    assert calls == [f.sources] and f.ai.sources == ["lin_quiet"]
    (ai,) = [s for s in render(f, None, VERSION).sections if s.key == "ai"]
    assert "Needs a source that shows AI use." not in ai.sentences
    none = replace(f, ai=replace(f.ai, sources=[]))
    (ai,) = [s for s in render(none, None, VERSION).sections if s.key == "ai"]
    assert ai.sentences == ["Needs a source that shows AI use."]
    # Only the source module defines the rule; the report imports it.
    app = Path(report.__file__).resolve().parents[1]
    defined = [
        p for p in app.rglob("*.py") if "AI_ROW_TEMPLATES =" in p.read_text(encoding="utf-8")
    ]
    assert [p.relative_to(app).as_posix() for p in defined] == ["ai/activity.py"]


@pytest.mark.parametrize("who", ["admin", "ana"])
def test_the_detections_note_names_the_sources_the_matched_rules_read(
    lab: dict[str, Any], tmp_path: Path, who: str
) -> None:
    """Detections: every source in the report's scope whose template a matched rule applies
    to (`applies`, as the runner routes it), a silent one too; never one no matched rule
    reads (ADR-0058 sections table, "for the sources the matched rules read")."""
    add_source(lab, tmp_path, "lin_quiet", "linux_sshd", [])  # silent, read by the Linux rule
    _added_before(lab)
    f = _figures(lab, who, _window())
    if who == "admin":
        # The Linux rule reads both Linux sources, the Windows rule both Windows ones.
        assert f.detections.sources == ["dc", "lin_auth", "lin_quiet", "win_dc"]
    else:
        assert f.detections.sources == ["lin_auth"]  # ana reads Linux and DNS only
    assert "dns" not in f.detections.sources
    if who == "admin":
        notes = render(f, {}, VERSION).sections[1].notes
        assert any(n.startswith("The lin_quiet source was silent") for n in notes)
        assert not any(n.startswith("The dns source") for n in notes)


def _metrics(lab: dict[str, Any], who: str, m: Month) -> dict[str, Any]:
    met = lab[who].get("/api/alerts/metrics", params={"start": m.start.isoformat(),
                                                      "end": m.end.isoformat()})  # fmt: skip
    assert met.status_code == 200, met.text
    out: dict[str, Any] = met.json()
    return out


@pytest.mark.parametrize("who", ["admin", "ana"])
def test_top_risks_cite_alerts_as_handling_counts_them(lab: dict[str, Any], who: str) -> None:
    """Check 1 cites the overdue alerts and check 4 the High alerts raised, each as Alerts >
    Handling shows it. The lab's overdue and raised severities differ, so a swap shows."""
    m = _window()
    a = _metrics(lab, who, m)
    assert a["overdue_by_severity"] != a["opened_by_severity"]
    risks = {r.key: r.cites for r in _figures(lab, who, m).risks}
    assert risks["overdue"] == {"overdue": a["overdue"], "by_severity": a["overdue_by_severity"]}
    assert risks["high_alerts"] == {"raised": a["opened_by_severity"]["high"]}


def test_a_source_removed_in_the_month_is_a_risk_on_an_admins_report_only(
    lab: dict[str, Any],
) -> None:
    """Numbers row 17: a `source.delete` in the month flags the Admin's report (top risk 2
    cites it); an Analyst's report is not asked."""
    with lab["app"].state.meta.connect() as con:
        con.execute(
            "INSERT INTO audit_log (ts, user_id, action, outcome, detail)"
            " VALUES (?, ?, 'source.delete', 'success', ?)",
            ((NOW - timedelta(days=3)).isoformat(), _user(lab, "admin").user_id,
             json.dumps({"source_id": "old_fw"})),
        )  # fmt: skip
    admin = _figures(lab, "admin", _window())
    assert admin.health.removed is True
    assert {r.key: r.cites for r in admin.risks}["unwatched"]["removed"] is True
    ana = _figures(lab, "ana", _window())
    assert ana.health.removed is None
    assert "removed" not in {r.key: r.cites for r in ana.risks}.get("unwatched", {})


def test_a_sessions_day_is_its_day_in_the_install_zone(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session last active at 02:00 UTC on October 11 was last active on October 10 in
    New York: the day its link opens AI usage Activity on (decision row 10)."""
    real = report.activity

    def late_evening(*args: Any, **kwargs: Any) -> Any:
        act = real(*args, **kwargs)
        next(r for r in act.rows if r.score > 0).last = "2026-10-11T02:00:00+00:00"
        return act

    monkeypatch.setattr(report, "activity", late_evening)
    app = lab["app"]
    user = _user(lab, "admin")
    deps = replace(Deps.of(app.state), tz="America/New_York")
    f = monthly(deps, user, permitted_sources(app.state.meta, user), _window(), NOW)
    assert f.ai.sessions[0].day == "2026-10-10"


def _strings(v: Any) -> Iterator[str]:
    """Every string in the figures: values and keys, at any depth."""
    if isinstance(v, str):
        yield v
    elif is_dataclass(v) and not isinstance(v, type):
        for f in fields(v):
            yield from _strings(getattr(v, f.name))
    elif isinstance(v, dict):
        for k, x in v.items():
            yield from _strings(k)
            yield from _strings(x)
    elif isinstance(v, list | tuple):
        for x in v:
            yield from _strings(x)


ISO = re.compile(r"\d{4}-\d{2}-\d{2}")  # a day: the report's own dates
# The app's own keys: statuses, kinds, severities, levels, flags, checks, and the field
# names of the counts held in dictionaries.
KEYS = {
    *STATUSES, *KINDS, *SEVERITIES, *LEVELS, NO_LEVEL, *flags.POINTS, *CHECKS,
    "session", "hourly", "copilot", "browser", "Other", "critical", "low",
    "services", "people", "devices", "by_severity", "silent", "sent_nothing", "quiet_now",
    "removed", "raised", "matched", "before", "signals",
}  # fmt: skip


def _administrator_lists(app: Any) -> set[str]:
    """Strings from lists an administrator controls (T103): source ids, the catalog's
    services, rule titles, the install's zone, and the app's own keys."""
    with app.state.meta.connect() as con:
        titles = {str(r[0]) for r in con.execute("SELECT title FROM rule_versions")}
    out = {s.source_id for s in app.state.sources.list()} | titles | KEYS
    out |= {x for s in app.state.ai_catalog.services() for x in (s.id, s.name)}
    return out | {app.state.config.schedules.timezone}


def _foreign(figures: Figures, allowed: set[str]) -> list[str]:
    return sorted({s for s in _strings(figures) if s not in allowed and not ISO.fullmatch(s)})


@pytest.mark.parametrize("who", ["admin", "ana"])
def test_a_figure_string_not_from_an_administrator_list_fails(
    lab: dict[str, Any], who: str
) -> None:
    allowed = _administrator_lists(lab["app"])
    f = _figures(lab, who, _window())
    assert _foreign(f, allowed) == []
    # The check is not empty: a name in any figure fails it.
    planted = replace(f, health=replace(f.health, quiet=[*f.health.quiet, "alice on WS-0099"]))
    assert _foreign(planted, allowed) == ["alice on WS-0099"]


NAMES = ("alice", "bob", "carol", "WS-0099", "ws-0042", "10.40.", "10.99.", "example.com",
         "wiki", "s-77", "|")  # fmt: skip


@pytest.mark.parametrize("who", ["admin", "ana"])
def test_figures_hold_no_name_device_address_or_row_key(lab: dict[str, Any], who: str) -> None:
    """The page shows alice and bob, their devices and addresses to an Admin; the figures
    hold none of them, nor a row key, whoever generates them."""
    page = lab["admin"].get("/api/ai/activity", params={"days": 30}).json()
    shown = " ".join(str(v) for r in page["rows"] for v in r.values())
    assert all(n in shown for n in ("alice", "bob", "10.40.", "|"))
    found = [(s, n) for s in _strings(_figures(lab, who, _window())) for n in NAMES if n in s]
    assert found == []


def test_an_unshared_alert_is_in_no_figure(tmp_path: Path) -> None:
    """bob's own saved-search alert, not shared, raised in the month and overdue now: an
    Admin's Handling page counts it and bob's own does, the report counts it for neither."""
    lab = make_lab(tmp_path)
    _added_before(lab)
    items = lab["app"].state.alert_items
    items._clock = lab["clock"]
    lab["clock"].now = NOW - timedelta(days=40)
    for subject, shared in (("bobs", False), ("shared", True)):
        items.raise_item("schedule", subject, "Private", ref_id=subject, sources=["lin_auth"],
                         owner_id=lab["ids"]["bob"], shared=shared)  # fmt: skip
    m = Month(NOW - timedelta(days=41), NOW, NOW - US)
    for who in ("admin", "bob"):
        page = lab[who].get("/api/alerts/metrics", params={"start": m.start.isoformat()}).json()
        assert (page["opened"], page["open"], page["overdue"]) == (2, 2, 2), who
        a = _figures(lab, who, m).alerts
        assert (a.opened, a.opened_open, a.open, a.overdue) == (1, 1, 1, 1), who
        assert a.opened_by_kind["schedule"] == a.open_by_severity["other"] == 1, who


def test_use_per_day_has_31_days_for_october(tmp_path: Path, pin_now: Any) -> None:
    """In a zone whose clocks change on October 25: 31 days, the 1st to the 31st."""
    lab = make_lab(tmp_path)
    _added_before(lab)
    pin_now(LATER)
    app = lab["app"]
    deps = replace(Deps.of(app.state), tz="Europe/Berlin")
    m = month("Europe/Berlin", 2026, 10)
    f = monthly(deps, _user(lab, "admin"), None, m, LATER)
    assert [d.day for d in f.ai.days] == [f"2026-10-{i:02d}" for i in range(1, 32)]


def test_a_timed_out_sensitive_count_fails_the_whole_build(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = lab["app"].state.engine
    real = engine.run

    def run(sql: str, *a: Any, **kw: Any) -> Any:
        if sql == SIGNALS_SQL:
            raise QueryTimeoutError("Query exceeded 20s and was stopped")
        return real(sql, *a, **kw)

    monkeypatch.setattr(engine, "run", run)
    with pytest.raises(QueryTimeoutError):
        _figures(lab, "admin", _window())


def test_a_source_added_after_the_month_is_in_no_figure(tmp_path: Path, pin_now: Any) -> None:
    """Owner, 2026-12-06: a source added after the month ended is left out, even with
    events, a rule match, and an alert dated in the month; one added in its last second is
    in. Nor does the whole-month check or the blind sources read it."""
    lab = make_lab(tmp_path)
    app = lab["app"]
    for sid in ("late", "edge"):
        _source(lab, tmp_path, sid, "linux_sshd")
    oct_ = month("UTC", 2026, 10)
    _added_before(lab)
    _added_on(lab, "late", oct_.next.isoformat())  # the first instant of November
    _added_on(lab, "edge", oct_.end.isoformat())  # the last instant of October
    in_oct = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    LakeWriter(app.state.engine._lake).write(
        _lake_rows("late", "generic_syslog", in_oct, 5)
        + _lake_rows("edge", "generic_syslog", in_oct, 3)
    )
    seed_matches(app.state.meta, in_oct + timedelta(days=1), source="late")
    items = app.state.alert_items
    items._clock = lab["clock"]
    lab["clock"].now = in_oct
    items.raise_item("rule", "late", "Late", ref_id="late", sources=["late"])
    pin_now(LATER)
    # The Admin's pages read it: its match and its alert are on them.
    page = lab["admin"].get("/api/alerts/metrics", params={"start": oct_.start.isoformat(),
                                                           "end": oct_.end.isoformat()})  # fmt: skip
    assert page.json()["opened"] == 1
    f = _figures(lab, "admin", oct_, LATER)
    assert "late" not in f.sources and "edge" in f.sources
    # Health lists it now; the report's source summary leaves it out.
    over = lab["admin"].get("/api/overview").json()
    assert "late" in [s["source_id"] for s in over["sources"]]
    assert f.health.total == over["source_summary"]["total"] - 1
    months = {s.source_id: s for s in f.health.months}
    assert "late" not in months
    assert (months["edge"].events, months["edge"].added_in_month) == (3, True)
    assert f.health.added == {"edge": "2026-10-31"}
    assert (f.detections.events, f.alerts.opened) == (0, 0)
    asked = ["edge", "late", "lin_auth"]
    assert "late" not in [s.source_id for s in blind_spans(app.state.engine, asked,
                                                            app.state.sources, oct_)]  # fmt: skip
    # No retention mark yet: not whole, and "late" not judged at all.
    judged = whole(app.state.meta, asked, app.state.sources, oct_)
    assert [w.source_id for w in judged] == ["edge", "lin_auth"]
