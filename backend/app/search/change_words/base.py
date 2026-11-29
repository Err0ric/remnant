"""Shared wording for the admin change view (ADR-0053 rows 6 to 8).

A view is a list of segments: the app's own words, values from the record (log data,
shown apart and never as markup), and times the page formats. Each family module gives
a table of parameter name to phrase, the words for each verb, a purpose line, and its
warnings. A parameter a table does not list keeps its own name, split into words.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

# Exchange parameter names in lower case -> (name as written, value).
Settings = dict[str, tuple[str, str]]
Items = tuple[tuple[str, str], ...]  # lower-case parameter name -> label
SET_VERBS = {"new": "created", "set": "changed", "remove": "removed"}
_ACRONYMS = frozenset({"html", "scl", "smtp", "ip", "url", "dkim", "id", "ids", "spf", "tls"})
_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


@dataclass(frozen=True, slots=True)
class Seg:
    text: str
    value: bool = False  # from the record: log data
    time: bool = False  # an ISO UTC time


def w(text: str) -> Seg:
    return Seg(text)


def v(text: str) -> Seg:
    return Seg(text, value=True)


def text_of(segs: list[Seg]) -> str:
    return "".join(s.text for s in segs)


@dataclass(frozen=True, slots=True)
class Warn:
    code: str
    text: str
    reason: str
    attack: tuple[str, ...]
    action: str | None = None  # what to do next, a page the view links to ("identities")


@dataclass(frozen=True, slots=True)
class Facts:
    """What a family's purpose and warnings read: the object's settings after this change
    (before it, for a removal), the cmdlet's noun and verb, whether the settings go back to
    the object's creation, and the organization domains (D205)."""

    state: Settings
    noun: str
    verb: str
    complete: bool
    domains: list[str]


@dataclass(frozen=True, slots=True)
class Family:
    name: str
    nouns: tuple[str, ...]
    folded: bool  # earlier changes to the object are read and folded (ADR-0053 row 3)
    thing: str  # one object, for "No earlier change to this <thing>"
    verbs: Mapping[str, str]  # verb -> words, e.g. "set" -> "changed"
    titles: Mapping[str, str]  # noun -> "the transport rule"
    phrases: Mapping[str, str]  # lower-case parameter name -> phrase
    describe: Callable[[Facts], tuple[list[Seg] | None, list[Warn]]]
    # The words between who and when, from the verb, the record's settings, and its object,
    # in place of "<verb> <title> <object>": a mailbox permission names a user as well.
    sentence: Callable[[str, Settings, str | None], list[Seg]] | None = None


def words(name: str) -> str:
    """A parameter name in words: ApplyHtmlDisclaimerLocation is "Apply HTML disclaimer
    location"."""
    parts = [p.upper() if p.lower() in _ACRONYMS else p.lower() for p in _PART.findall(name)]
    s = " ".join(parts)
    return s[:1].upper() + s[1:]


def phrase(family: Family | None, name: str) -> str:
    known = family.phrases.get(name.lower()) if family else None
    return known or words(name)


def get(state: Settings, name: str) -> str | None:
    """A setting's value, or None when it is missing or empty."""
    value = state.get(name)
    return value[1].strip() or None if value else None


def true(value: str | None) -> bool:
    return (value or "").strip().lower() in ("true", "$true", "1")


def mentions(text: str, domains: list[str]) -> bool:
    """Whether `text` names one of `domains` (or a name under one), not a longer name.
    Patterns count too: `@example\\.com$` names example.com (review of 682), so a rule
    written as a pattern is read for its domain like one written as words."""
    low = text.lower().replace("\\", "")
    return any(re.search(rf"(?<![a-z0-9-]){re.escape(d)}(?!\.?[a-z0-9-])", low) for d in domains)


def summary(s: Settings, lead: str, flags: Items, values: Items) -> list[Seg] | None:
    """A policy's purpose: `lead`, then each known setting by commas, a flag as "<label> on"
    or "<label> off" and a value as "<label> <value>"; None when none is known."""
    parts = [[w(f"{label} {'on' if true(x) else 'off'}")] for k, label in flags if (x := get(s, k))]
    parts += [[w(f"{label} "), v(x)] for k, label in values if (x := get(s, k))]
    out = [w(lead)] if parts else []
    for i, part in enumerate(parts):
        out += [w(", "), *part] if i else part
    return out or None


_TO = (("sentto", " sent to "), ("senttomemberof", " sent to members of "),
       ("recipientdomainis", " sent to the domains "))  # fmt: skip


def _to(s: Settings, prefix: str) -> list[Seg]:
    parts = [[w(words), v(x)] for k, words in _TO if (x := get(s, prefix + k))]
    return [seg for i, part in enumerate(parts) for seg in ([w(" and"), *part] if i else part)]


def applies(kind: str, s: Settings, policy: str) -> list[Seg] | None:
    """A policy rule's purpose: the policy it applies, to which mail, and the exceptions."""
    name, to, unless = get(s, policy), _to(s, ""), _to(s, "exceptif")
    if not (name or to):
        return None
    out = [w(f"Applies the {kind} policy "), v(name)] if name else [w(f"Applies its {kind} policy")]
    out += [w(" to mail"), *to] if to else []
    return out + ([w(", except mail"), *unless] if unless else [])


def rule_family(name: str, noun: str, policy: str, phrases: Mapping[str, str]) -> Family:
    """The rule half of a policy and rule pair (anti-phishing, spam filter)."""
    return Family(
        name=f"{name} rule", nouns=(noun,), folded=True, thing="rule",
        verbs={**SET_VERBS, "enable": "turned on", "disable": "turned off"},
        titles={noun: f"the {name} rule"}, phrases=phrases,
        describe=lambda f: (applies(name, f.state, policy), []),
    )  # fmt: skip


def policy_family(name: str, noun: str, phrases: Mapping[str, str],
                  describe: Callable[[Facts], list[Seg] | None]) -> Family:  # fmt: skip
    """The policy half of a pair (anti-phishing, spam filter)."""
    return Family(
        name=f"{name} policy", nouns=(noun,), folded=True, thing="policy",
        verbs=SET_VERBS, titles={noun: f"the {name} policy"}, phrases=phrases,
        describe=lambda f: (describe(f), []),
    )  # fmt: skip
