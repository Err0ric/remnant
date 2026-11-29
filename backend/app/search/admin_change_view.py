"""One admin change in plain English (ADR-0053, D282). No model is called.

The event is read on the caller's own `events` view (rule 13) and must be an admin change
by D281's rule. For a folded family, the object's earlier records are found by the
family's cmdlets in `message` first, then the object key from `raw` (the lower-cased
ObjectId, else the Identity parameter, else Name), newest first, up to 400 days back, at
most `MAX_RECORDS` and `TIMEOUT_S`; then folded oldest first (rows 3 and 4). A `Set-`
that renames the object carries its history to the new name. An Entra change (a Graph
directory audit, or a Management API record of the AzureActiveDirectory workload) carries its
own old and new values, so it is worded from the record alone (row 1).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from app.core.errors import NotFoundError, QueryTimeoutError
from app.engine.admin_changes import ADMIN_CHANGE, MAIL_SECURITY
from app.engine.duckdb import QueryEngine, QueryScope
from app.search import drill
from app.search.admin_changes import NAMES, SP, EntraChange, entra_change
from app.search.change_words import entra, family_of
from app.search.change_words.base import Facts, Family, Seg, Settings, Warn, phrase
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt
from app.search.mail_rules import _PS, _p

MAX_RECORDS = 1000
DAYS = timedelta(days=400)
TIMEOUT_S = 5.0
FIND = timedelta(hours=1)  # how far from the given time the event itself is looked for
MAX_IDS = 20
MGMT, GRAPH = "m365_management_activity", "m365_directory_audit"
RENAMES = 4  # renames followed back, at most
IGNORED = frozenset({"identity", "confirm", "force", "whatif", "erroraction", "warningaction"})
_TS = drill.TS
# Verbs whose record changes no setting: a removal, and a DKIM key rotation (row 3).
NO_SETTINGS = ("remove",)  # a removal names no settings; a rotation may (-KeySize)

EVENT_SQL = f"""
SELECT event_id, {_TS}, template_id, actor_user_name, message, raw, {ADMIN_CHANGE}
FROM events WHERE list_contains($ids, event_id)"""  # noqa: S608  # fixed SQL text
HISTORY_SQL = f"""
WITH r AS (
  SELECT event_id, {_TS} AS ts, actor_user_name, message, raw, {_PS} AS ps FROM events
  WHERE template_id = '{MGMT}' AND list_contains($ops, admin_op(message)) AND {_TS} <= $at
    -- One tenant's objects only (review of 684): two tenants may name rules alike.
    AND json_extract_string(raw, '$.OrganizationId') IS NOT DISTINCT FROM $org
), k AS (
  SELECT *, lower(coalesce(nullif(json_extract_string(raw, '$.ObjectId'), ''),
                           {_p("identity")}, {_p("name")})) AS k,
         lower({_p("name")}) AS nn FROM r
)
SELECT event_id, ts, actor_user_name, message, raw FROM k
WHERE list_contains($keys, k) OR (list_contains($keys, nn) AND admin_op(message) LIKE 'set-%')
ORDER BY ts DESC, event_id DESC LIMIT $cap"""  # noqa: S608  # fixed SQL text

# The app a Management API actor `ServicePrincipal_<id>` names: the Admin tab's own rule
# (`NAMES`), in the caller's sources (review of 690).
APP_SQL = f"WITH {NAMES}\nSELECT name FROM names WHERE id = $id"  # fixed SQL text


@dataclass(slots=True)
class Record:
    event_id: str
    at: datetime
    actor: str | None
    cmdlet: str
    verb: str
    noun: str
    object: str | None
    params: list[tuple[str, str]]
    org: str | None = None  # the tenant (OrganizationId)

    @property
    def key(self) -> str | None:
        return self.object.lower() if self.object else None

    def settings(self) -> Settings:
        return {n.lower(): (n, x) for n, x in self.params if n.lower() not in IGNORED}

    def renamed_to(self) -> str | None:
        name = self.settings().get("name")
        return name[1].lower() if self.verb == "set" and name else None


@dataclass(slots=True)
class Change:
    change: str  # added, removed, changed, set (earlier value not in the logs), cleared
    setting: str
    name: str
    old: str | None
    new: str | None


@dataclass(slots=True)
class History:
    complete: bool  # the fold starts at the object's creation
    read: int  # earlier records read
    cut: bool
    first: str  # the oldest record folded
    since: str  # the start of the days searched
    note: list[Seg] = field(default_factory=list)


@dataclass(slots=True)
class View:
    event_id: str
    kind: str
    family: str | None
    cmdlet: str
    actor: str | None
    at: str
    object: str | None
    sentence: list[Seg]
    purpose: list[Seg] | None = None
    changes: list[Change] = field(default_factory=list)
    history: History | None = None
    settings: list[tuple[str, str, str]] = field(default_factory=list)  # name, phrase, value
    warnings: list[Warn] = field(default_factory=list)
    parameters: list[tuple[str, str]] = field(default_factory=list)


def _utc(x: Any) -> datetime:
    t = x if isinstance(x, datetime) else datetime.fromisoformat(str(x))
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(UTC)


def _text(x: Any) -> str:
    return x if isinstance(x, str) else "" if x is None else json.dumps(x)


def _record(event_id: Any, ts: Any, actor: Any, message: Any, raw: Any) -> Record:
    try:
        doc = json.loads(str(raw))
    except ValueError:
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    cmdlet = str(doc.get("Operation") or message or "")
    verb, _, noun = cmdlet.lower().partition("-")
    pairs = doc.get("Parameters")
    params = [
        (str(p.get("Name")), _text(p.get("Value")))
        for p in (pairs if isinstance(pairs, list) else [])
        if isinstance(p, dict) and p.get("Name")
    ]
    lower = {n.lower(): x for n, x in params}
    obj = _text(doc.get("ObjectId")) or lower.get("identity") or lower.get("name") or None
    who = str(actor) if actor else None
    org = _text(doc.get("OrganizationId")) or None
    return Record(str(event_id), _utc(ts), who, cmdlet, verb, noun, obj, params, org)


_ORDER = {"new": 0, "remove": 2}


def _chain(
    found: list[Record], key: str, at: datetime
) -> list[tuple[str, datetime | None, datetime]]:
    """The object's names back in time, each with its window (from, up to]: from the
    current name, follow only the latest rename onto a name inside that name's own window
    (review of 684: another rule renamed onto the same name, earlier or later, is another
    object). At most RENAMES renames back."""
    out: list[tuple[str, datetime | None, datetime]] = []
    name, hi = key, at
    for _ in range(RENAMES + 1):
        onto = [x for x in found if x.key != name and x.renamed_to() == name and x.at <= hi]
        # A rename away from this name inside its window ends the window there: whatever
        # held the name before is another object (third review of 684).
        away = [x for x in found if x.key == name and x.renamed_to() not in (None, name)
                and x.at < hi]  # fmt: skip
        last_away = max(away, key=lambda x: (x.at, x.event_id)) if away else None
        last = max(onto, key=lambda x: (x.at, x.event_id)) if onto else None
        if last_away and (last is None or last_away.at >= last.at):
            out.append((name, last_away.at, hi))
            break
        if last is None:
            out.append((name, None, hi))
            break
        if len(out) == RENAMES:
            # The limit: this name's window still starts at the rename onto it (fourth
            # review of 684); what came before is not read, so the history is incomplete.
            out.append((name, last.at, hi))
            break
        out.append((name, last.at, hi))
        if last.key is None:
            break
        name, hi = last.key, last.at
    return out


def _history(
    engine: QueryEngine, allowed: list[str] | None, fam: Family, r: Record
) -> tuple[list[Record], str | None]:
    """The object's records up to `r`, oldest first, and why the read was cut, if it was:
    "cut" (more than MAX_RECORDS) or "timeout" (TIMEOUT_S for all passes together; what
    the passes before read is kept)."""
    if r.key is None:
        return [r], None
    ops = [f"{verb}-{noun}" for verb in fam.verbs for noun in fam.nouns]
    scope = QueryScope(allowed, r.at - DAYS, r.at + timedelta(seconds=1))
    deadline = monotonic() + TIMEOUT_S
    found: list[Record] = []
    rows: list[Any] = []
    chain: list[tuple[str, datetime | None, datetime]] = [(r.key, None, r.at)]
    why: str | None = None
    for _ in range(RENAMES + 1):
        keys = [k for k, _, _ in chain]
        params = {"ops": ops, "keys": keys, "at": r.at, "cap": MAX_RECORDS + 1, "org": r.org}
        left = deadline - monotonic()
        try:
            if left <= 0:
                raise QueryTimeoutError("admin change history: time limit")
            rows = engine.run(
                HISTORY_SQL, scope, params, timeout_s=left, name="admin_change.history"
            ).rows
        except QueryTimeoutError:
            why = "timeout"
            break
        found = [_record(*row) for row in rows[:MAX_RECORDS]]
        chain = _chain(found, r.key, r.at)
        if [k for k, _, _ in chain] == keys:
            break
    kept = [
        x
        for x in found
        for k, lo, hi in chain
        # The rename onto a name belongs to the name before it (its key), so a window
        # starts just after the rename that opened it.
        if x.key == k and x.at <= hi and (lo is None or x.at > lo)
    ]
    # CreationTime is whole seconds and records of one second arrive in any order: within a
    # second a New comes first and a Remove last (fourth review of 684).
    kept.sort(key=lambda x: (x.at, _ORDER.get(x.verb, 1), x.event_id))
    upto = next((i for i, x in enumerate(kept) if x.event_id == r.event_id), None)
    kept = kept[: upto + 1] if upto is not None else [*kept, r]
    if why is None and len(rows) > MAX_RECORDS:
        why = "cut"
    return kept, why


def _fold(records: list[Record]) -> tuple[Settings, Settings, bool]:
    """The settings before and after the last record, and whether they start at creation."""
    state: Settings = {}
    before: Settings = {}
    complete = False
    for x in records:
        before = {} if x.verb == "new" else dict(state)
        if x.verb == "new":
            state, complete = x.settings(), True
        elif x.verb in ("set", "rotate"):  # Rotate-DkimSigningConfig -KeySize (review of 688)
            state.update(x.settings())
        elif x.verb == "remove":
            # Whatever comes after a removal under this name is not known to be the same
            # object's whole history (review of 684): never a complete, empty state.
            state, complete = {}, False
        elif x.verb in ("enable", "disable"):
            state["enabled"] = ("Enabled", str(x.verb == "enable"))
        # Any other verb (Rotate-DkimSigningConfig) leaves the settings as they were.
    return before, state, complete


def _changes(
    fam: Family, r: Record, before: Settings, after: Settings, complete: bool
) -> list[Change]:
    out = []
    for k in ["enabled"] if r.verb in ("enable", "disable") else list(r.settings()):
        name, new = after[k]
        old = before[k][1] if k in before else None
        if old == new:
            continue
        if r.verb == "new" or (old is None and complete and new.strip()):
            kind = "added"
        elif not new.strip():
            kind = "cleared"
        else:
            kind = "set" if old is None else "changed"
        out.append(Change(kind, phrase(fam, name), name, old, new))
    return out


def _time(t: datetime) -> Seg:
    return Seg(t.isoformat(), time=True)


def _note(
    fam: Family, r: Record, records: list[Record], cut: str | None, since: datetime
) -> list[Seg]:
    if r.verb == "new":
        return []
    made = next((x for x in reversed(records) if x.verb == "new"), None)
    if made:
        thing = f"Compared with every change since this {fam.thing} was created, on "
        return [txt(thing), _time(made.at), txt(".")]
    tail = [
        txt("Settings from "),
        _time(records[0].at),
        txt(" on; earlier ones are not in the logs."),
    ]
    if cut == "timeout":
        return [txt("The search for earlier changes stopped at its time limit. "), *tail]
    if cut:
        return [txt(f"Only the last {len(records)} changes were read. "), *tail]
    if len(records) == 1:
        return [
            txt(f"No earlier change to this {fam.thing} in the days searched ("), _time(since),
            # A removal names no settings, so it promises no list (review of 686).
            txt(" to "), _time(r.at),
            txt(").") if r.verb in NO_SETTINGS or not r.settings()
            else txt("). Its settings in this change:"),
        ]  # fmt: skip
    return tail


def _sentence(fam: Family | None, r: Record) -> list[Seg]:
    out = [val(r.actor) if r.actor else txt("Someone")]
    if fam is None:
        out += [txt(" ran "), val(r.cmdlet.rstrip("."))]
        out += [txt(" on "), val(r.object)] if r.object else []
    elif fam.sentence:
        out += fam.sentence(r.verb, r.settings(), r.object)
    else:
        out.append(txt(f" {fam.verbs[r.verb]} {fam.titles[r.noun]}"))
        out += [txt(" "), val(r.object)] if fam.folded and r.object else []
    return [*out, txt(" at "), _time(r.at), txt(".")]


def _app(engine: QueryEngine, allowed: list[str] | None, actor: str, at: datetime) -> str:
    """A `ServicePrincipal_<id>` actor named as the app, when a directory audit in the
    caller's sources within DAYS names it; else as written."""
    if not (m := re.match(SP, actor)):
        return actor
    scope = QueryScope(allowed, at - DAYS, at + timedelta(seconds=1))
    try:
        rows = engine.run(
            APP_SQL, scope, {"id": m.group(1).lower()}, timeout_s=TIMEOUT_S, name="admin_change.app"
        ).rows
    except QueryTimeoutError:  # the sentence keeps the id rather than fail (review of 690)
        return actor
    return str(rows[0][0]) if rows else actor


def _entra(eid: Any, ts: Any, who: str | None, kind: str, c: EntraChange) -> View:
    """An Entra change from its own record: no history (row 1). The actor is the column the
    templates fill (the initiating user's UPN, or the initiating app's name), with a
    Management API app id named as the app."""
    at = _utc(ts)
    return View(
        event_id=str(eid), kind=kind, family=entra.NAME, cmdlet=c.operation, actor=who,
        at=at.isoformat(), object=entra.subject(c),
        sentence=[val(who) if who else txt("Someone"), *entra.sentence(kind, c),
                  txt(" at "), _time(at), txt(".")],
        purpose=entra.purpose(kind, c), changes=[Change(*x) for x in entra.changes(c)],
    )  # fmt: skip


def admin_change_view(
    engine: QueryEngine,
    allowed: list[str] | None,
    event_id: str,
    at: datetime,
    ids: list[str],
    domains: list[str],
) -> View:
    """The view of one admin change, or of the group `ids` (the Graph record when there is
    one, else the first). NotFoundError when the event is not in the caller's sources or is
    not an admin change."""
    at = at.astimezone(UTC)
    wanted = list(dict.fromkeys([event_id, *ids]))[:MAX_IDS]
    rows = engine.run(
        EVENT_SQL, QueryScope(allowed, at - FIND, at + FIND), {"ids": wanted},
        timeout_s=TIMEOUT_S, name="admin_change.event",
    ).rows  # fmt: skip
    by_id = {str(x[0]): x for x in rows}
    pick = next((x for x in rows if x[2] == GRAPH and x[6]), None) or next(
        (by_id[i] for i in wanted if i in by_id), None
    )
    if pick is None:
        raise NotFoundError("That event is not in the sources you can read")
    eid, ts, template, actor, message, raw, kind = pick
    if kind is None:
        raise NotFoundError("That event is not an admin change")
    if kind != MAIL_SECURITY and template in (GRAPH, MGMT) and (c := entra_change(str(raw))):
        who = _app(engine, allowed, str(actor), _utc(ts)) if actor else None
        return _entra(eid, ts, who, str(kind), c)
    r = _record(eid, ts, actor, message, raw)
    fam = family_of(r.noun) if template == MGMT else None
    fam = fam if fam and r.verb in fam.verbs else None
    view = View(
        event_id=r.event_id, kind=str(kind), family=fam.name if fam else None, cmdlet=r.cmdlet,
        actor=r.actor, at=r.at.isoformat(), object=r.object, sentence=_sentence(fam, r),
        parameters=r.params,
    )  # fmt: skip
    if fam is None:
        return view
    complete = True
    if fam.folded:
        records, cut = _history(engine, allowed, fam, r)
        before, after, complete = _fold(records)
        view.changes = [] if r.verb in NO_SETTINGS else _changes(fam, r, before, after, complete)
        since = r.at - DAYS
        view.history = History(
            complete=complete, read=len(records) - 1, cut=cut is not None,
            first=records[0].at.isoformat(), since=since.isoformat(),
            note=_note(fam, r, records, cut, since),
        )  # fmt: skip
        shown = before if r.verb == "remove" else after
    else:
        shown = r.settings()
        how = {"new": "added", "add": "added", "remove": "removed"}.get(r.verb, "set")
        view.changes = [
            Change(how, phrase(fam, n), n, x if how == "removed" else None,
                   None if how == "removed" else x)
            for n, x in shown.values()
        ]  # fmt: skip
    view.purpose, view.warnings = fam.describe(Facts(shown, r.noun, r.verb, complete, domains))
    view.settings = [(n, phrase(fam, n), x) for n, x in shown.values()]
    return view
