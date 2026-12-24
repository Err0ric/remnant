"""The Monthly report's sentences (ADR-0058 decision row 9): every sentence with its forms
for one and many, each empty state, and each "How this is counted" line come from one
versioned file, `app/content/reports/monthly.v<N>.yaml`, checked whole by a Pydantic model
when the server starts. No template engine: a slot is a plain `{name}`, filled once.

Slots take numbers, the file's own words, and ids from lists an administrator controls
(`Listed`: source ids, catalog service names, rule titles), never a plain string, so no
value read from an event reaches a sentence (T103). The ADR's rules: a change is a
percentage only when the month before had at least 20, else both numbers, and zero the
month before reads "none the month before"; a figure with no comparison says why; a capped
count or a cut list says "at least"; a number read at generation carries that day. Days are
in the install's zone. It counts nothing: every number is a figure, or figures added where
the ADR adds them (High or Critical; services by status). No model is called (row 18).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Annotated, Literal, TypeVar, cast, get_args

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.ai import flags
from app.ai.activity import STATUSES
from app.alerts.metrics import KINDS, SEVERITIES, Thresholds
from app.core import clock
from app.core.errors import ConfigError
from app.search.report import CHECKS, HIGH_LEVELS, Cite, Figures, Session, Silence, SourceMonth

FILES = Path(__file__).resolve().parents[1] / "content" / "reports"
VERSION = 1  # the words a new report is made with
PERCENT_FROM = 20  # a change is a percentage only from this many the month before
YOUNG_DAYS = 90  # the first-seen record is noted while younger than this at the month's start
COMPARED = ("events", "matched", "alerts", "still_open")  # the funnel's four numbers
# The highest score a session can reach: a service is Not approved or Unreviewed, never both.
MOST = sum(flags.POINTS.values()) - min(flags.POINTS["not_approved"], flags.POINTS["unreviewed"])
SLOT = re.compile(r"\{([a-z_]+)\}")
BASE = frozenset({"month", "before_month", "as_of"})  # the slots every line the code fills may name
FLAVOR = re.compile(r"s[eé]ance|grimoire|ossuary", re.IGNORECASE)  # CLAUDE.md rule 12


class Listed(str):
    """An id from a list an administrator controls (a source id, a catalog service name, a
    rule title), made only from those figures: the one text a slot takes that the file does
    not hold."""


class Phrase(str):
    """Words of the file: a filled template, a count with its noun, a day."""


Slot = int | Listed | Phrase


def fill(template: str, **slots: Slot) -> Phrase:
    """`template` with each `{name}` replaced once by its slot, a number with thousands
    separators. Any other value, a plain string among them, is refused (T103)."""

    def one(m: re.Match[str]) -> str:
        value = slots[m.group(1)]
        if isinstance(value, bool) or not isinstance(value, int | Listed | Phrase):
            raise TypeError(f"slot {m.group(1)} takes numbers, words, and listed ids only")
        return f"{value:,}" if isinstance(value, int) else str(value)

    return Phrase(SLOT.sub(one, template))


# --- the file ------------------------------------------------------------------------------


def _plain(text: str) -> str:
    if "{" in SLOT.sub("", text) or "}" in SLOT.sub("", text):
        raise ValueError(f"slots are plain {{name}} fields: {text!r}")
    if "\u2014" in text or FLAVOR.search(text):
        raise ValueError(f"no em dash and no flavor name: {text!r}")
    return text


Said = Annotated[str, AfterValidator(_plain)]
V = TypeVar("V")


class Line(str):
    """A line the code fills, with the slots it fills for it besides BASE. Any other text of
    the file is printed as written, so it names no slot at all."""

    takes: frozenset[str]

    def __new__(cls, text: str, takes: frozenset[str] = frozenset()) -> Line:
        line = super().__new__(cls, text)
        line.takes = takes
        return line


def takes(*names: str) -> AfterValidator:
    """The slots the code fills for a field's lines (and `n` for a count's forms): a line
    that names any other stops the start, not a report."""

    def line(text: str, more: frozenset[str] = frozenset()) -> Line:
        if unknown := set(SLOT.findall(text)) - BASE - set(names) - more:
            raise ValueError(f"the code fills no {', '.join(sorted(unknown))} in {text!r}")
        return Line(text, frozenset(names) | more)

    def lines(value: object) -> object:
        if isinstance(value, str):
            return line(value)
        if isinstance(value, Forms):
            n = frozenset({"n"})
            return value.model_copy(update={k: line(v, n) for k, v in value if v is not None})
        return {k: lines(v) for k, v in cast(dict[str, object], value).items()}

    return AfterValidator(lines)


def _texts(value: object, at: str) -> list[tuple[str, str]]:
    if isinstance(value, str):
        return [(at, value)]
    if isinstance(value, BaseModel):
        value = {k: getattr(value, k) for k in type(value).model_fields}
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in _texts(v, f"{at}.{k}".lstrip("."))]
    if isinstance(value, list | tuple):
        return [t for i, v in enumerate(value) for t in _texts(v, f"{at}[{i}]")]
    return []


def _exactly(names: Sequence[str]) -> Callable[[dict[str, V]], dict[str, V]]:
    def check(words: dict[str, V]) -> dict[str, V]:
        if set(words) != set(names):
            raise ValueError(f"needs words for exactly: {', '.join(names)}")
        return words

    return check


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Forms(_Strict):
    one: Said | None = None
    many: Said
    none: Said | None = None
    at_least: Said | None = None


# A field's annotation says which slots the code fills for its lines; a field without one
# is printed as written (a title, a kind, a check), so it names no slot.
class _Section(_Strict):
    title: Said
    counted: Annotated[Said, takes()]


class Funnel(_Section):
    stored: Annotated[Forms, takes("events", "sources")]
    matched: Annotated[Forms, takes()]
    raised: Annotated[Forms, takes("kinds")]
    kind: Annotated[Said, takes("n", "kind")]
    kinds: Annotated[dict[str, Said], AfterValidator(_exactly(KINDS))]
    still_open: Annotated[Forms, takes()]
    change: Annotated[Said, takes("change")]
    closed: Annotated[Forms, takes()]
    by_person: Annotated[Forms, takes("took", "other")]
    other: Annotated[Forms, takes()]
    open_now: Annotated[Forms, takes("overdue")]
    open_outside: Annotated[Forms, takes("overdue")]
    open_both: Annotated[Forms, takes("overdue", "inside", "outside")]
    overdue: Annotated[Forms, takes()]


class Detections(_Section):
    counted: Annotated[Said, takes("kept")]
    high: Annotated[Forms, takes("matched")]
    rules: Annotated[Forms, takes()]
    busiest: Annotated[Said, takes("rule", "n")]
    no_match: Annotated[Said, takes()]
    rules_on: Annotated[Forms, takes()]
    capped: Annotated[Forms, takes("kept")]
    undated: Annotated[Forms, takes()]


class Ai(_Section):
    used: Annotated[Said, takes("people", "services")]
    no_use: Annotated[Said, takes()]
    no_source: Said
    statuses: Annotated[Said, takes("statuses", "people")]
    of_those: Annotated[Forms, takes()]
    status: Annotated[dict[str, Forms], AfterValidator(_exactly(STATUSES)), takes()]
    not_approved_people: Annotated[Forms, takes("people")]
    session: Annotated[Said, takes("score", "most", "flags")]
    flag: Annotated[Said, takes("flag", "points")]
    flags: Annotated[dict[str, Said], AfterValidator(_exactly(tuple(flags.POINTS))), takes()]
    no_session: Annotated[Said, takes()]
    sensitive: Annotated[Said, takes("signals")]
    inventory: Annotated[Said, takes("review", "marked")]
    partial: Said
    newest: Annotated[Said, takes("newest", "rows")]
    outlier: Annotated[Said, takes("factor", "least", "days", "within")]
    first_seen_from: Annotated[Said, takes("day")]


class SilentWhat(_Strict):
    all_month: Annotated[Said, takes()]
    until: Annotated[Said, takes("day")]
    from_day: Annotated[Said, takes("day")]
    span: Annotated[Said, takes("hours", "days")]
    longest: Annotated[Said, takes("hours")]
    only: Annotated[Said, takes()]


class Risks(_Section):
    none: Annotated[Said, takes()]
    checks: Annotated[dict[str, Said], AfterValidator(_exactly(CHECKS))]
    overdue: Annotated[Forms, takes("split")]
    severities: Annotated[dict[str, Said], AfterValidator(_exactly(SEVERITIES)), takes("n", "days")]
    unwatched: Annotated[Said, takes("parts")]
    silent: Annotated[Said, takes("n", "what", "sources")]
    silent_groups: Annotated[Said, takes("n", "groups")]
    group: Annotated[Said, takes("n", "what", "sources")]
    what: SilentWhat
    quiet_now: Annotated[Forms, takes("sources")]
    removed: Annotated[Said, takes()]
    not_approved: Annotated[Forms, takes("people")]
    high_alerts: Annotated[Forms, takes()]
    more_high_matches: Annotated[Forms, takes("change")]
    unreviewed: Annotated[Forms, takes("people")]


class Sources(_Section):
    steady: Annotated[Forms, takes("steady")]
    silent: Annotated[Forms, takes()]
    unjudged: Annotated[Forms, takes("sources")]
    sending: Annotated[Forms, takes("healthy")]
    for_hours: Annotated[Said, takes("source", "hours", "days")]
    from_start: Annotated[Said, takes("source", "day")]
    to_end: Annotated[Said, takes("source", "day")]
    times: Annotated[Said, takes("source", "times", "hours", "longest", "day")]
    nothing: Annotated[Said, takes("source")]
    only: Annotated[Said, takes("source", "hours")]
    added: Annotated[Said, takes("source", "day")]
    added_in: Annotated[Forms, takes()]
    quiet_for: Annotated[Forms, takes("sources")]
    quiet_up_to: Annotated[Said, takes("source", "days")]
    removed: Annotated[Said, takes()]
    restricted: Said
    low: Annotated[Forms, takes("sources")]


class Dates(_Strict):
    on_one: Annotated[Said, takes("date")]
    on_two: Annotated[Said, takes("date", "last")]
    on_more: Annotated[Said, takes("date", "last")]
    start_of: Annotated[Said, takes()]


class Change(_Strict):
    up: Said
    down: Said
    percent: Annotated[Said, takes("way", "percent", "before")]
    under_one: Annotated[Said, takes("way", "percent", "before")]
    both: Annotated[Said, takes("way", "before", "now")]
    floor: Annotated[Said, takes("now", "before")]  # `now` says "at least"
    from_none: Annotated[Said, takes()]
    same: Annotated[Said, takes()]
    not_compared: Annotated[Said, takes("why")]
    no_report: Annotated[Said, takes()]
    added: Annotated[Said, takes("source", "day")]
    other_sources: Annotated[Said, takes()]


NOUNS = ("event", "source", "person", "service", "matched", "hour", "minute", "day", "time",
         "row", "signal", "review", "marked")  # fmt: skip


class Wording(_Strict):
    version: int
    months: Annotated[list[Said], Field(min_length=12, max_length=12)]
    nouns: Annotated[dict[str, tuple[Said, Said]], AfterValidator(_exactly(NOUNS))]
    zero: Annotated[Said, takes("noun")]
    at_least: Annotated[Said, takes("n")]
    dates: Dates
    change: Change
    funnel: Funnel
    detections: Detections
    ai: Ai
    risks: Risks
    sources: Sources

    @model_validator(mode="after")
    def _no_slot_the_code_leaves(self) -> Wording:
        for at, text in _texts(self, ""):
            if not isinstance(text, Line) and SLOT.search(text):
                raise ValueError(f"{at} is printed as written, so it names no slot: {text!r}")
        return self


def load(path: Path) -> Wording:
    """One wording file, checked whole: a missing or unknown sentence, a slot that is not a
    plain name, an em dash, or a flavor name is a ValidationError."""
    return Wording.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@cache
def wording(version: int) -> Wording:
    path = FILES / f"monthly.v{version}.yaml"
    if not path.is_file() or (words := load(path)).version != version:
        raise ConfigError(f"No report wording version {version}")
    return words


def check(folder: Path | None = None) -> None:
    """Every wording file, at server start: a broken file stops the start, not a report.
    Read anew, not from `wording`'s cache, and the current version must be there."""
    folder = folder or FILES
    for path in sorted(folder.glob("monthly.v*.yaml")):
        try:
            words = load(path)
        except ValidationError as e:
            raise ConfigError(f"{path.name}: {e}") from e
        if str(words.version) != path.stem.removeprefix("monthly.v"):
            raise ConfigError(f"{path.name} holds wording version {words.version}")
    if not (folder / f"monthly.v{VERSION}.yaml").is_file():
        raise ConfigError(f"No report wording version {VERSION}")


# --- the text ------------------------------------------------------------------------------


Why = Literal["no_report", "other_sources"]


@dataclass(frozen=True, slots=True)
class NotCompared:
    """Why a figure has no month before (decision row 4): no stored report of that month,
    or one that read other sources."""

    why: Why

    def __post_init__(self) -> None:
        if self.why not in get_args(Why):
            raise ValueError(f"no comparison for a reason the report does not give: {self.why}")


@dataclass(frozen=True, slots=True)
class AddedInMonth:
    """No month before because the figure reads a source added in the month (decision row
    4): one of `Figures.health.added`, or rendering stops."""

    source_id: str


# Figure key (COMPARED) to the month before's stored figure, or why there is none.
Comparison = Mapping[str, int | NotCompared | AddedInMonth]


@dataclass(frozen=True, slots=True)
class Section:
    key: str
    title: str
    sentences: list[str]
    notes: list[str]  # what may make its numbers low, and how far back the flags look
    counted: str  # "How this is counted"
    changes: dict[str, str] = field(default_factory=dict)  # figure key: its month before


@dataclass(frozen=True, slots=True)
class Text:
    version: int
    header: list[str]
    sections: list[Section]


def render(figures: Figures, comparison: Comparison | None, version: int = VERSION) -> Text:
    """The report's words for `figures`, compared with `comparison` (None: no report of the
    month before), in wording `version` (a stored report keeps its own)."""
    w = _Writer(wording(version), figures, comparison or {})
    return Text(version, w.header(), [w.funnel(), w.detections(), w.ai(), w.risks(), w.sources()])


def _join(items: Sequence[Phrase | Listed]) -> Phrase:
    if len(items) < 3:
        return Phrase(" and ".join(items))
    return Phrase(f"{', '.join(items[:-1])}, and {items[-1]}")


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


class _Writer:
    def __init__(self, w: Wording, f: Figures, comparison: Comparison) -> None:
        self.w, self.f, self.comparison = w, f, comparison
        self.zone = clock.zone(f.timezone)
        first = self.local(f.start)
        self.year = first.year
        before = first - timedelta(days=1)
        self.base: dict[str, Slot] = {
            "month": Phrase(w.months[first.month - 1]),
            "before_month": Phrase(w.months[before.month - 1]),
            "as_of": self.day(f.generated_at),
        }

    def local(self, t: datetime) -> date:
        return t.astimezone(self.zone).date()

    def day(self, when: datetime | date) -> Phrase:
        d = self.local(when) if isinstance(when, datetime) else when
        name = f"{self.w.months[d.month - 1]} {d.day}"
        return Phrase(name if d.year == self.year else f"{name}, {d.year}")

    def floor(self, of: Literal["matched", "ai"]) -> bool:
        """Whether figures of `of` are floors, so every sentence that prints one says "at
        least" and no change from one is a percentage: matched events when a rule run was
        capped, AI usage when its panels were cut (decision row 9, the sections table)."""
        return bool(self.f.detections.capped) if of == "matched" else self.f.ai.panels_cut

    def num(self, n: int, more: bool = False) -> Slot:
        return self.say(self.w.at_least, n=n) if more else n

    def count(self, n: int, noun: str, more: bool = False) -> Phrase:
        one, many = self.w.nouns[noun]
        if n == 0 and not more:
            return self.say(self.w.zero, noun=Phrase(many))
        return fill("{n} {noun}", n=self.num(n, more), noun=Phrase(one if n == 1 else many))

    def form(self, forms: Forms, count: int, more: bool = False, **slots: Slot) -> Phrase:
        if count == 0 and forms.none is not None:
            text = forms.none
        elif more and forms.at_least is not None:
            text = forms.at_least
        else:
            text = forms.one if count == 1 and forms.one is not None else forms.many
        return self.say(text, **({"n": self.num(count, more)} | slots))

    def say(self, text: str, **slots: Slot) -> Phrase:
        """A line of the file, with every slot its field declares filled."""
        if not isinstance(text, Line) or not text.takes <= slots.keys():
            raise TypeError(f"a line the code fills, with the slots it declares: {text!r}")
        return fill(text, **(self.base | slots))

    def section(
        self,
        key: str,
        w: _Section,
        out: list[str],
        notes: list[str],
        changes: dict[str, str] | None = None,
        **slots: Slot,
    ) -> Section:
        return Section(key, w.title, [_cap(s) for s in out], [_cap(s) for s in notes],
                       self.say(w.counted, **slots), changes or {})  # fmt: skip

    # --- the month before (decision row 4) --------------------------------------------------

    def change(self, key: str, now: int, more: bool = False) -> tuple[Phrase, bool]:
        before = self.comparison.get(key, NotCompared("no_report"))
        c = self.w.change
        if isinstance(before, int):
            return self.diff(now, before, more), True
        if isinstance(before, AddedInMonth):
            if (added := self.f.health.added.get(before.source_id)) is None:
                raise ValueError(f"the {before.source_id} source was not added in the month")
            day = self.day(date.fromisoformat(added))
            why = self.say(c.added, source=Listed(before.source_id), day=day)
        else:
            why = self.say(c.other_sources if before.why == "other_sources" else c.no_report)
        return self.say(c.not_compared, why=why), False

    def diff(self, now: int, before: int, more: bool = False) -> Phrase:
        """`now` against `before`; `more`: `now` is a floor, so no way when it is not above
        `before` and no percentage."""
        c = self.w.change
        if more and now <= before:
            return self.say(c.floor, now=self.num(now, more), before=before)
        way = Phrase(c.up if now > before else c.down)
        if now == before or before == 0:
            return self.say(c.same if now == before else c.from_none)
        if more or before < PERCENT_FROM:
            return self.say(c.both, way=way, before=before, now=self.num(now, more))
        percent = (200 * abs(now - before) + before) // (2 * before)  # rounded half up
        return self.say(c.percent if percent else c.under_one, way=way, percent=percent,
                        before=before)  # fmt: skip

    # --- the five sections ------------------------------------------------------------------

    def header(self) -> list[str]:
        out = [self.w.sources.restricted] if self.f.restricted else []
        return out + ([self.say(self.w.sources.removed)] if self.f.health.removed else [])

    def funnel(self) -> Section:
        w, f = self.w.funnel, self.f
        a, d, more = f.alerts, f.detections, self.floor("matched")
        kinds = sorted((k for k in KINDS if a.opened_by_kind.get(k)),
                       key=lambda k: -a.opened_by_kind[k])  # fmt: skip
        split = ", ".join(
            self.say(w.kind, n=a.opened_by_kind[k], kind=Phrase(w.kinds[k])) for k in kinds
        )
        events = f.health.events
        out: list[str] = [
            self.form(w.stored, events, events=self.count(events, "event"),
                      sources=self.count(len(f.sources), "source")),
            self.form(w.matched, d.events, more),
            self.form(w.raised, a.opened, kinds=Phrase(split)),
        ]  # fmt: skip
        if a.opened:
            out.append(self.form(w.still_open, a.opened_open))
        change, compared = self.change("alerts", a.opened)
        out.append(self.say(w.change, change=change) if compared else change)
        out.append(self.form(w.closed, a.closed))
        if a.closed:
            other = self.form(w.other, a.closed_not_timed)
            took = self.took(a.median_s)
            out.append(self.form(w.by_person, a.closed_by_person, took=took, other=other))
        out.append(self.open_now())
        numbers = (events, d.events, a.opened, a.opened_open)
        changes: dict[str, str] = {
            k: self.change(k, n, k == "matched" and more)[0]
            for k, n in zip(COMPARED, numbers, strict=True)
        }
        return self.section("funnel", w, out, self.capped() + self.blind(f.sources), changes)

    def open_now(self) -> Phrase:
        """Alerts open now, saying which were raised outside the month (owner, 2026-12-08):
        "of them" above counts only those raised in it."""
        w, a = self.w.funnel, self.f.alerts
        inside, outside = a.opened_open, a.open - a.opened_open
        overdue = self.form(w.overdue, a.overdue)
        if outside <= 0:
            return self.form(w.open_now, a.open, overdue=overdue)
        if not inside:
            return self.form(w.open_outside, a.open, overdue=overdue)
        return self.form(w.open_both, a.open, overdue=overdue, inside=inside, outside=outside)

    def took(self, seconds: int | None) -> Phrase:
        """A median time to close, rounded up so "half within" holds."""
        s = seconds or 0
        if (minutes := max(1, math.ceil(s / 60))) < 60:
            return self.count(minutes, "minute")
        if (hours := math.ceil(s / 3600)) < 48:
            return self.count(hours, "hour")
        return self.count(math.ceil(s / 86400), "day")

    def capped(self) -> list[str]:
        d = self.f.detections
        if not d.capped:
            return []
        return [self.form(self.w.detections.capped, len(d.capped), kept=d.kept_per_run)]

    def detections(self) -> Section:
        w, d = self.w.detections, self.f.detections
        more = self.floor("matched")
        out: list[str] = []
        if d.events:
            high = sum(d.by_top_level.get(level, 0) for level in HIGH_LEVELS)
            matched = self.count(d.events, "matched", more)
            out.append(self.form(w.high, high, more, matched=matched))
            out.append(self.form(w.rules, d.rules, more))
            if d.busiest:
                title, n = d.busiest[0]
                out.append(self.say(w.busiest, rule=Listed(title), n=self.num(n, more)))
        else:
            out.append(self.say(w.no_match))
        out.append(self.form(w.rules_on, d.rules_on))
        notes = self.capped() + ([self.form(w.undated, d.undated)] if d.undated else [])
        return self.section("detections", w, out, notes + self.blind(d.sources),
                            kept=d.kept_per_run)  # fmt: skip

    def ai(self) -> Section:
        w, a = self.w.ai, self.f.ai
        if not a.sources:
            return self.section("ai", w, [w.no_source], [])
        more = self.floor("ai")
        # The three statuses split the services in use, as the page's approval table does.
        in_use = sum(a.approval.get(s, {}).get("services", 0) for s in STATUSES)
        out: list[str] = []
        if in_use or a.people:
            people = self.count(a.people, "person", more)
            out.append(
                self.say(w.used, people=people, services=self.count(in_use, "service", more))
            )
            out += self.statuses(in_use, more)
            out.append(self.session(a.sessions[0]) if a.sessions else self.say(w.no_session))
        else:
            out.append(self.say(w.no_use))
        if a.sensitive:
            out.append(self.say(w.sensitive, signals=self.count(a.sensitive, "signal")))
        out.append(self.say(w.inventory, review=self.count(a.to_review, "review"),
                            marked=self.count(a.not_approved, "marked")))  # fmt: skip
        notes = [w.partial] if more else []
        if a.cut:
            notes.append(self.say(w.newest, newest=a.newest, rows=self.count(a.total_rows, "row")))
        notes.append(self.say(w.outlier, factor=int(flags.OUTLIER_FACTOR),
                              least=flags.OUTLIER_MIN_EVENTS, days=flags.OUTLIER_MIN_DAYS,
                              within=flags.OUTLIER_DAYS))  # fmt: skip
        began = a.first_seen_from
        if began is not None and (self.local(self.f.start) - began).days < YOUNG_DAYS:
            notes.append(self.say(w.first_seen_from, day=self.day(began)))
        return self.section("ai", w, out, notes + self.blind(a.sources))

    def statuses(self, in_use: int, more: bool) -> list[str]:
        w, a = self.w.ai, self.f.ai
        items: list[Phrase] = []
        for st in STATUSES:
            if n := a.approval.get(st, {}).get("services", 0):
                lead = self.num(n, more)  # the first says "of those services"
                lead = lead if items else self.form(w.of_those, in_use, more, n=lead)
                items.append(self.form(w.status[st], n, more, n=lead))
        bad = a.approval.get("not_approved", {})
        people = Phrase("")
        if bad.get("services") and bad.get("people"):
            who = self.count(bad["people"], "person", more)
            people = self.form(w.not_approved_people, bad["services"], people=who)
        return [self.say(w.statuses, statuses=_join(items), people=people)] if items else []

    def session(self, s: Session) -> Phrase:
        w = self.w.ai
        said = [self.say(w.flag, flag=self.say(w.flags[k]), points=p) for k, p in s.flags.items()]
        return self.say(w.session, score=s.score, most=MOST, flags=Phrase(", ".join(said)))

    def risks(self) -> Section:
        w = self.w.risks
        out = [self.risk(r.key, r.cites) for r in self.f.risks]
        notes = [] if out else [w.checks[k] for k in CHECKS]
        return self.section("risks", w, out or [self.say(w.none)], notes)

    def risk(self, key: str, c: Mapping[str, Cite]) -> str:
        w = self.w.risks

        def n(name: str) -> int:
            return cast(int, c[name])

        if key == "overdue":
            days = Thresholds(**self.f.alerts.overdue_days).days
            by = cast(dict[str, int], c["by_severity"])
            split = [self.say(w.severities[s], n=k, days=self.count(days(s), "day"))
                     for s, k in by.items() if k]  # fmt: skip
            return self.form(w.overdue, n("overdue"), split=_join(split))
        if key == "unwatched":
            return self.unwatched(c)
        if key in ("not_approved", "unreviewed"):
            forms, more = (
                w.not_approved if key == "not_approved" else w.unreviewed,
                self.floor("ai"),
            )
            people = self.count(n("people"), "person", more)
            return self.form(forms, n("services"), more, people=people)
        if key == "high_alerts":
            return self.form(w.high_alerts, n("raised"))
        if key == "more_high_matches":
            more = self.floor("matched")
            change = self.diff(n("matched"), n("before"), more)
            return self.form(w.more_high_matches, n("matched"), more, change=change)
        return self.say(self.w.ai.sensitive, signals=self.count(n("signals"), "signal"))

    def unwatched(self, c: Mapping[str, Cite]) -> Phrase:
        """Check 2 in one sentence (decision row 8's five-sentence limit), the one place a
        silence is said: one silent source by its own sentence and several by name, then
        those quiet now and a removed one."""
        w = self.w.risks
        named = {*cast(tuple[str, ...], c["silent"]), *cast(tuple[str, ...], c["sent_nothing"])}
        silent = [m for m in self.f.health.months if m.source_id in named]
        parts: list[Phrase] = []
        if len(silent) == 1:
            parts.append(Phrase(self.line(silent[0])[:-1]))  # without its full stop
        elif silent:
            parts.append(self.silent(silent))
        if quiet := cast(tuple[str, ...], c["quiet_now"]):
            parts.append(
                self.form(w.quiet_now, len(quiet), sources=_join([Listed(s) for s in quiet]))
            )
        if c.get("removed"):
            parts.append(self.say(w.removed))
        return self.say(w.unwatched, parts=Phrase("; ".join(parts)))

    def silent(self, months: list[SourceMonth]) -> Phrase:
        """Several silent sources grouped by what happened: those that sent nothing all
        month, then the others, said with their day when their silences are the same, else
        with the longest silence, then those whose silence could not be judged, with the
        plain fact (designer and review, PR 913)."""
        w = self.w.risks
        nothing = [m for m in months if m.sent_nothing]
        # A silence that could not be judged keeps the plain fact, as the Sources table does.
        only = [m for m in months if not m.sent_nothing and m.hours_with_events is not None]
        rest = [m for m in months if not m.sent_nothing and m.hours_with_events is None]
        groups: list[tuple[list[SourceMonth], Phrase]] = []
        if nothing:
            groups.append((nothing, self.say(w.what.all_month)))
        if rest:
            said = {self.what(m) for m in rest}
            if len(said) == 1 and None not in said:
                groups.append((rest, cast(Phrase, said.pop())))
            else:
                longest = max(s.hours for m in rest for s in m.silences)
                groups.append((rest, self.say(w.what.longest, hours=self.count(longest, "hour"))))
        if only:
            groups.append((only, self.say(w.what.only)))

        def ids(of: list[SourceMonth]) -> Phrase:
            return Phrase(", ".join(Listed(m.source_id) for m in of))

        if len(groups) == 1:
            ((of, what),) = groups
            return self.say(w.silent, n=len(of), what=what, sources=ids(of))
        said_groups = [
            self.say(w.group, n=len(of), what=what, sources=ids(of)) for of, what in groups
        ]
        return self.say(w.silent_groups, n=len(months), groups=_join(said_groups))

    def what(self, m: SourceMonth) -> Phrase | None:
        """A source's one judged silence in the words a group shares, or None."""
        w = self.w.risks.what
        if m.hours_with_events is not None or len(m.silences) != 1:
            return None
        (s,) = m.silences
        if s.start <= self.f.start:
            return self.say(w.until, day=self.day(s.end))
        if s.end >= self.f.next:
            return self.say(w.from_day, day=self.day(s.start))
        return self.say(w.span, hours=self.count(s.hours, "hour"), days=self.span(s))

    def sources(self) -> Section:
        """The month first (owner, 2026-12-09): every source in one group, the first that
        holds: silent (top risk check 2's sources, said there), not judged, added during
        the month, judged only on silences longer than its quiet days, or sent all month."""
        w, h = self.w.sources, self.f.health
        silent = [m for m in h.months if m.silences]
        unjudged = [m for m in h.months if not m.silences and m.quiet_is_normal]
        added = [m for m in h.months if not m.silences and not m.quiet_is_normal
                 and m.added_in_month]  # fmt: skip
        quiet = [m for m in h.months if not m.silences and not m.quiet_is_normal
                 and not m.added_in_month and m.quiet_ok_days]  # fmt: skip
        steady = len(h.months) - len(silent) - len(unjudged) - len(added) - len(quiet)
        month = [self.form(w.steady, len(h.months), steady=steady)]
        month += [self.form(w.silent, len(silent))] if silent else []
        if unjudged:
            ids = _join([Listed(m.source_id) for m in unjudged])
            month.append(self.form(w.unjudged, len(unjudged), sources=ids))
        month += [self.form(w.added_in, len(added))] if added else []
        if quiet:
            ids = _join([self.say(w.quiet_up_to, source=Listed(m.source_id),
                                  days=self.count(m.quiet_ok_days or 0, "day"))
                         for m in quiet])  # fmt: skip
            month.append(self.form(w.quiet_for, len(quiet), sources=ids))
        out: list[str] = ["; ".join(month) + "."]
        sending = self.form(w.sending, h.total, healthy=h.healthy, as_of=self.day(h.as_of))
        for m in h.months:
            if m.added_in_month and m.source_id in h.added:
                day = self.day(date.fromisoformat(h.added[m.source_id]))
                out.append(self.say(w.added, source=Listed(m.source_id), day=day))
        removed: list[str] = [self.say(w.removed)] if h.removed else []
        return self.section("sources", w, out + removed, [sending])

    # --- a source's silences (numbers row 13) -----------------------------------------------

    def line(self, m: SourceMonth) -> Phrase:
        """The source's silences in one sentence."""
        w, source = self.w.sources, Listed(m.source_id)
        if m.sent_nothing:
            return self.say(w.nothing, source=source)
        if m.hours_with_events is not None:  # a silence that could not be judged
            return self.say(w.only, source=source, hours=self.count(m.hours_with_events, "hour"))
        if len(m.silences) > 1:
            longest = max(m.silences, key=lambda s: s.hours)  # the first of the longest
            hours = self.count(sum(s.hours for s in m.silences), "hour")
            return self.say(w.times, source=source, times=self.count(len(m.silences), "time"),
                            hours=hours, longest=self.count(longest.hours, "hour"),
                            day=self.began(longest))  # fmt: skip
        (s,) = m.silences
        if s.start <= self.f.start:
            return self.say(w.from_start, source=source, day=self.day(s.end))
        if s.end >= self.f.next:
            return self.say(w.to_end, source=source, day=self.day(s.start))
        hours = self.count(s.hours, "hour")
        return self.say(w.for_hours, source=source, hours=hours, days=self.span(s))

    def began(self, s: Silence) -> Phrase:
        return self.say(self.w.dates.start_of) if s.start <= self.f.start else self.day(s.start)

    def span(self, s: Silence) -> Phrase:
        d, first = self.w.dates, self.local(s.start)
        last = self.local(s.end - timedelta(microseconds=1))
        if first == last:
            return self.say(d.on_one, date=self.day(first))
        text = d.on_two if last - first == timedelta(days=1) else d.on_more
        end: Slot = last.day if last.month == first.month else self.day(last)
        return self.say(text, date=self.day(first), last=end)

    def blind(self, ids: Sequence[str]) -> list[str]:
        """One note under numbers these sources feed, naming those silent in the month; the
        silences themselves are said once, in Top risks (owner, 2026-12-09)."""
        read = set(ids)
        silent = [Listed(m.source_id) for m in self.f.health.months
                  if m.source_id in read and m.silences]  # fmt: skip
        return [self.form(self.w.sources.low, len(silent), sources=_join(silent))] if silent else []
