"""A value from log data never changes how a query reads (owner, 2026-12-08; T104).

Every query surface that takes a person or host name is asked for a hostile name and for
a plain twin with the same records: the answers must be the same once the two names are
swapped, and the hostile person's answer holds no one else's rows. Before the fix a name
holding `$id_org` was rewritten inside the person page's SQL text (`person_where`, the
timeline's consent condition), so it read differently on the person page and in AI usage;
a name holding `{{person:...}}` or `{from}` was rewritten inside the Logs link it opened.
"""

import json
import re
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import pytest

from app.ai.identity import key_of
from app.ingest.writer import LakeWriter
from tests.integration.test_around_event import _signin
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import NOW, make_lab

HOSTILE = [
    "$id_org",
    "{{person}}",
    "{{org_domains}}",
    "{{person:actor_user_name}}",
    "{from}",
    "$1",
    "?",
    "'",
    '"',
    "@\\x",  # after an `@`, so the name keeps its backslash (no `DOMAIN\` to strip)
    "{}",
    "'; DROP TABLE x; --",
    " OR 1=1",
    " UNION SELECT 1",
    "x" * 10_000,
]
DOMAINS = ["example.com"]
HOOK = "a failed tool call from the Windows plugin names the Claude account"
CALL = "claude_hooks.pre_tool_use"
T0 = NOW - timedelta(hours=3)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CUT = 256  # routes cut a name at 256 characters
VOLATILE = {"elapsed_ms"}


def _pair(i: int, h: str) -> tuple[str, str]:
    """The hostile name and its plain twin, of the same length so a cut cuts both alike."""
    return f"u{i:02d}{h}", f"t{i:02d}" + "z" * len(h)


PAIRS = [_pair(i, h) for i, h in enumerate(HOSTILE)]
EVERYONE = [n for p in PAIRS for n in p] + ["bob"]
# One address each, so a page that joins by address joins no one else; the twin's differs
# from the hostile name's in its first three octets only.
IP = {
    n: f"{net}.{10 + i}"
    for i, p in enumerate(PAIRS)
    for n, net in zip(p, ("203.0.113", "198.51.100"), strict=True)
}
IP["bob"] = "192.0.2.9"


def _records(name: str) -> list[dict[str, Any]]:
    """The same records for every name: two Microsoft 365 sign-ins (one failed) from a
    device named after the person, and a Claude session."""
    a = {"event_name": CALL, "session_id": f"s-{name}", "claude_account_email": name,
         "os_user": name, "tool_name": "Bash"}  # fmt: skip
    return [
        _signin(
            "m365_signin",
            T0.isoformat(),
            name,
            0,
            deviceDetail={"displayName": f"h-{name}"},
            ipAddress=IP[name],
        ),
        _signin(
            "m365_signin",
            (T0 + timedelta(minutes=5)).isoformat(),
            name,
            50126,
            deviceDetail={"displayName": f"h-{name}"},
            ipAddress=IP[name],
        ),
        _row(
            "claude_hooks",
            HOOK,
            "claude",
            time=(T0 + timedelta(minutes=9)).isoformat(),
            event=CALL,
            attr=a,
        ),
    ]


@pytest.fixture(scope="module")
def lab(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    from app.core import clock

    clock.pin(NOW)
    out = make_lab(tmp_path_factory.mktemp("hostile"))
    out["app"].state.identities.set_domains(DOMAINS, "admin")
    LakeWriter(out["app"].state.engine._lake).write([r for n in EVERYONE for r in _records(n)])
    from app.engine.duckdb import QueryScope

    res = out["app"].state.engine.run(
        "SELECT actor_user_name, min(event_id) FROM events WHERE template_id = 'm365_signin'"
        " AND status_id = 1 GROUP BY 1",
        QueryScope(None, NOW - timedelta(days=30), NOW),
    )
    out["ids"] = {str(n): str(e) for n, e in res.rows}
    yield out
    clock.pin(None)


def _swap(value: Any, name: str, twin: str) -> Any:
    """`value` with every form of `name` written as `twin`'s, and ids masked."""
    forms = [
        (name, twin), (name[:CUT], twin[:CUT]), (name.lower(), twin.lower()),
        (key_of(name, DOMAINS), key_of(twin, DOMAINS)), (name.replace("'", "''"), twin),
        (name.lower().replace("'", "''"), twin.lower()), (IP[name], IP[twin]),
    ]  # fmt: skip
    forms.sort(key=lambda f: -len(f[0]))
    if isinstance(value, str):
        for a, b in forms:
            value = value.replace(a, b)
        return UUID.sub("<id>", value)
    if isinstance(value, list):
        return [_swap(v, name, twin) for v in value]
    if isinstance(value, dict):
        return {k: _swap(v, name, twin) for k, v in value.items() if k not in VOLATILE}
    return value


def _others(name: str, twin: str) -> list[str]:
    return [n for n in EVERYONE if n not in (name, twin)]


def _get(lab: dict[str, Any], path: str, **params: Any) -> tuple[int, Any]:
    res = lab["admin"].get(path, params=params)
    return res.status_code, res.json()


SURFACES: dict[str, Callable[[dict[str, Any], str], tuple[int, Any]]] = {
    "person timeline": lambda lab, n: _get(lab, f"/api/people/{quote(n, safe='')}/timeline",
                                           days=30),
    "person sign-ins": lambda lab, n: _get(lab, f"/api/people/{quote(n, safe='')}/signins",
                                           days=30),
    "person Microsoft 365": lambda lab, n: _get(lab, f"/api/people/{quote(n, safe='')}/m365",
                                                name="sign_ins", days=30),
    "person record": lambda lab, n: _get(lab, f"/api/people/{quote(n, safe='')}/record"),
    "person hosts": lambda lab, n: _get(lab, f"/api/people/{quote(n, safe='')}/hosts", days=30),
    "person AI activity": lambda lab, n: _get(
        lab, f"/api/ai/people/{quote(n, safe='')}/activity", days=7),
    "sessions person=": lambda lab, n: _get(lab, "/api/ai/sessions", days=7, person=n),
    "investigate person": lambda lab, n: _get(lab, "/api/entities/graph", kind="user", value=n),
    "person summary": lambda lab, n: _get(lab, "/api/entities/summary", kind="user", value=n),
    "host summary": lambda lab, n: _get(lab, "/api/entities/summary", kind="host",
                                        value=f"h-{n}"),
    "investigate host": lambda lab, n: _get(lab, "/api/entities/graph", kind="host",
                                            value=f"h-{n}"),
    "identities lookup": lambda lab, n: _get(lab, "/api/entities/lookup", q=n),
    "around an event": lambda lab, n: _get(
        lab, f"/api/events/{lab['ids'][n]}/around", at=T0.isoformat()),
    "search {{person}}": lambda lab, n: _query(
        lab, "SELECT actor_user_name, count(*) AS n FROM events"
             f" WHERE {{{{person:actor_user_name}}}} = {_lit(key_of(n, DOMAINS))} GROUP BY 1"),
}  # fmt: skip


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _query(lab: dict[str, Any], sql: str) -> tuple[int, Any]:
    body = {"sql": sql, "start": (NOW - timedelta(days=30)).isoformat(), "end": NOW.isoformat()}
    res = lab["admin"].post("/api/query", json=body, headers=lab["h"])
    out = res.json()
    if res.status_code == 200:
        out = {"columns": out["columns"], "rows": sorted(out["rows"], key=json.dumps)}
    return res.status_code, out


def _links(value: Any) -> list[str]:
    """Every Logs link (Search SQL with `{from}` and `{to}`) in an answer."""
    if isinstance(value, dict):
        return [s for v in value.values() for s in _links(v)]
    if isinstance(value, list):
        return [s for v in value for s in _links(v)]
    if isinstance(value, str) and "TIMESTAMPTZ '{from}'" in value:
        return [value]
    return []


def _fill(sql: str) -> str:
    """As the page fills a link: only the bounds' own literals (lib/drill.ts)."""
    return sql.replace(
        "TIMESTAMPTZ '{from}'", f"TIMESTAMPTZ '{(NOW - timedelta(days=30)).isoformat()}'"
    ).replace("TIMESTAMPTZ '{to}'", f"TIMESTAMPTZ '{NOW.isoformat()}'")


CASES = [(s, i) for s in SURFACES for i in range(len(PAIRS))]


@pytest.mark.parametrize(("surface", "i"), CASES, ids=[f"{s}-{i:02d}" for s, i in CASES])
def test_a_hostile_name_reads_as_its_plain_twin(lab: dict[str, Any], surface: str, i: int) -> None:
    from app.core import clock

    clock.pin(NOW)
    name, twin = PAIRS[i]
    got_status, got = SURFACES[surface](lab, name)
    want_status, want = SURFACES[surface](lab, twin)
    assert got_status == want_status, (got_status, got)
    assert _swap(got, name, twin) == _swap(want, twin, twin)
    text = json.dumps(got)
    for other in _others(name, twin):
        assert json.dumps(other)[1:-1] not in text, other
    # Every Logs link in the answer opens the same rows for both.
    links, twin_links = _links(got), _links(want)
    assert len(links) == len(twin_links)
    for mine, theirs in zip(links, twin_links, strict=True):
        a, b = _query(lab, _fill(mine)), _query(lab, _fill(theirs))
        # Logs takes at most 20,000 characters: a link for the 10 KB name is refused for
        # its length, the twin's alike; any other answer is the same rows.
        assert a[0] == b[0] and a[0] in (200, 422), (a, mine)
        if a[0] == 200:
            assert _swap(a[1], name, twin) == _swap(b[1], twin, twin)


def test_people_and_devices_rank_a_hostile_name_as_its_twin(lab: dict[str, Any]) -> None:
    """People & devices lists everyone at once: each hostile person's row, host, and
    address read as their twin's, and every Logs link opens the same rows."""
    from app.core import clock

    clock.pin(NOW)
    window = {"start": (NOW - timedelta(days=30)).isoformat(), "end": NOW.isoformat()}
    res = lab["admin"].get("/api/entities/risk", params=window)
    assert res.status_code == 200, res.text
    page = res.json()
    rows = {(r["kind"], r["value"]): r for part in ("users", "hosts", "ips") for r in page[part]}
    for name, twin in PAIRS:
        for kind, mine, theirs in (
            ("user", key_of(name, DOMAINS), key_of(twin, DOMAINS)),
            ("host", f"h-{name}", f"h-{twin}"),
            ("ip", IP[name], IP[twin]),
        ):
            a, b = rows.get((kind, mine)), rows.get((kind, theirs))
            assert a is not None and b is not None, (kind, name[:40])
            assert _swap(a, name, twin) == _swap(b, twin, twin), (kind, name[:40])
            got, want = _query(lab, _fill(a["search_sql"])), _query(lab, _fill(b["search_sql"]))
            assert got[0] == want[0] and got[0] in (200, 422), (got, a["search_sql"][:200])
            if got[0] == 200:
                assert _swap(got[1], name, twin) == _swap(want[1], twin, twin)


SHORT = [p for p in PAIRS if len(p[0]) <= 512]  # entity routes take at most 512 characters


@pytest.mark.parametrize("name", [n for p in SHORT for n in p], ids=lambda n: n[:24])
def test_an_investigate_person_link_opens_the_rows_it_counts(
    lab: dict[str, Any], name: str
) -> None:
    """The person's Investigate graph and summary open Logs with the very condition their
    counts ran (`person_match`, inlined), for a hostile name and for a plain one."""
    from app.ai.identity import person_match
    from app.engine.duckdb import QueryScope
    from app.engine.sqltext import inline

    start, end = NOW - timedelta(days=30), NOW
    store = lab["app"].state.identities
    ident = store.scoped(
        lab["app"].state.engine, QueryScope(None, start, end), ["actor_user_name"], None, "admin"
    )
    mine = inline(*person_match(ident, ident.keys_for(name)))
    window = {"kind": "user", "value": name, "start": start.isoformat(), "end": end.isoformat()}
    status, graph = _get(lab, "/api/entities/graph", **window)
    assert status == 200, graph
    root = next(c for c in graph["cards"] if c["id"] == "0:root")
    status, summary = _get(lab, "/api/entities/summary", **window)
    assert status == 200, summary
    for link, counted in (
        (root["search_sql"], root["events"]),
        (summary["search_sql"], summary["events"]),
    ):
        assert mine in link
        status, rows = _query(lab, f"SELECT count(*) AS n FROM ({_fill(link)})")
        assert status == 200, rows
        assert rows["rows"] == [[counted]], (rows, counted)
