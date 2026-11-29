"""Transport (mail flow) rules: New, Set, Remove, Enable, Disable-TransportRule (ADR-0053
rows 6 and 9 (a) to (c))."""

from __future__ import annotations

from app.search.change_words.base import Facts, Family, Seg, Settings, Warn, get, mentions, true
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt

# Conditions, each also an exception as ExceptIf<name>.
_WHEN = {
    "fromscope": "the sender is",
    "senttoscope": "the recipient is",
    "from": "the From address is",
    "fromaddresscontainswords": "the From address contains",
    "fromaddressmatchespatterns": "the From address matches",
    "senderdomainis": "the sender's domain is",
    "headercontainsmessageheader": "this header contains the listed words",
    "headercontainswords": "that header contains",
    "headermatchesmessageheader": "this header matches the listed patterns",
    "headermatchespatterns": "that header matches",
    "subjectcontainswords": "the subject contains",
    "subjectorbodycontainswords": "the subject or body contains",
    "subjectorbodymatchespatterns": "the subject or body matches",
}
PHRASES = {
    **{k: f"Applies when {p}" for k, p in _WHEN.items()},
    **{f"exceptif{k}": f"Except when {p}" for k, p in _WHEN.items()},
    "quarantine": "Quarantines the message",
    "deletemessage": "Deletes the message",
    "rejectmessagereasontext": "Rejects the message with this reason",
    "rejectmessageenhancedstatuscode": "Rejects the message with this status code",
    "redirectmessageto": "Redirects the message to",
    "setscl": "Sets the spam confidence level to",
    "prependsubject": "Adds this to the start of the subject",
    "applyhtmldisclaimertext": "Adds this disclaimer",
    "mode": "Mode",
    "priority": "Priority",
    "enabled": "Turned on",
    "name": "Name",
    "comments": "Comments",
    "stopruleprocessing": "Stops processing later rules",
}
# Conditions in the purpose line: setting -> words before its value.
_CLAUSES = (
    ("from", " from "),
    ("senderdomainis", " claiming to be from "),
    ("fromaddresscontainswords", " whose From address contains "),
    ("fromaddressmatchespatterns", " whose From address matches "),
    ("subjectcontainswords", " whose subject contains "),
    ("subjectorbodycontainswords", " whose subject or body contains "),
    ("subjectorbodymatchespatterns", " whose subject or body matches "),
)
_SCOPES = {
    ("fromscope", "notinorganization"): " from outside the organization",
    ("fromscope", "inorganization"): " from inside the organization",
    ("senttoscope", "inorganization"): " sent to people inside the organization",
    ("senttoscope", "notinorganization"): " sent outside the organization",
}
FROM_EXCEPTIONS = (
    "exceptiffrom",
    "exceptiffromaddresscontainswords",
    "exceptiffromaddressmatchespatterns",
    "exceptifsenderdomainis",
)
TEXT_EXCEPTIONS = (
    "exceptifsubjectcontainswords",
    "exceptifsubjectorbodycontainswords",
    "exceptifsubjectorbodymatchespatterns",
)
HEADER_EXCEPTIONS = ("exceptifheadercontainsmessageheader", "exceptifheadermatchesmessageheader")
STAMPED = "x-ms-exchange-organization-"  # Exchange stamps these and strips them from outside
FROM_TEXT = "Lets mail through by its From address or sender domain"
STRONG = "The From address can be faked, so a spoofed message can use it to get past this rule"
MAYBE = (
    "If this rule blocks outside mail claiming to be from your domains, the From address can"
    " be faked to get past it."
)
NOT_IN_LOGS = " This rule's conditions are not in the logs; check them in Exchange."
NO_DOMAINS = " Set your organization domains in Identities to check this rule."


def _action(s: Settings) -> list[Seg] | None:
    if true(get(s, "quarantine")):
        return [txt("Quarantines mail")]
    if true(get(s, "deletemessage")):
        return [txt("Deletes mail")]
    if get(s, "rejectmessagereasontext") or get(s, "rejectmessageenhancedstatuscode"):
        return [txt("Rejects mail")]
    if get(s, "redirectmessageto"):
        return [txt("Redirects mail")]
    if scl := get(s, "setscl"):
        return [txt("Sets the spam confidence level to "), val(scl), txt(" on mail")]
    if tag := get(s, "prependsubject"):
        return [txt("Adds "), val(tag), txt(" to the subject of mail")]
    if get(s, "applyhtmldisclaimertext"):
        return [txt("Adds a disclaimer to mail")]
    return None


def _clauses(s: Settings, prefix: str = "") -> list[list[Seg]]:
    """Each condition (or exception, with `exceptif`) as its own clause."""
    out: list[list[Seg]] = []
    for scope in ("fromscope", "senttoscope"):
        value = get(s, prefix + scope)
        if value and (words := _SCOPES.get((scope, value.lower()))):
            out.append([txt(words)])
        elif value:
            out.append([txt(f" where {_WHEN[scope]} "), val(value)])
    for name, words in _CLAUSES:
        if value := get(s, prefix + name):
            out.append([txt(words), val(value)])
    for header, test, how in (("headercontains", "words", "contains"),
                              ("headermatches", "patterns", "matches")):  # fmt: skip
        if h := get(s, f"{prefix}{header}messageheader"):
            out.append([txt(" whose "), val(h), txt(f" header {how} "),
                        val(get(s, f"{prefix}{header}{test}") or "")])  # fmt: skip
    return out


def _conditions(s: Settings, prefix: str = "") -> list[Seg]:
    return [seg for clause in _clauses(s, prefix) for seg in clause]


def purpose(s: Settings) -> list[Seg] | None:
    action, conditions = _action(s), _conditions(s)
    if action is None and not conditions:
        return None
    out = (action or [txt("Acts on mail")]) + conditions
    # Exchange skips the rule when ANY one exception matches (review of 682), so each
    # exception is its own "or" clause, never one clause that reads as all of them.
    exceptions = _clauses(s, "exceptif")
    for i, clause in enumerate(exceptions):
        out = [*out, txt(", except mail" if i == 0 else ", or mail"), *clause]
    return out


def spoof_blocking(s: Settings, domains: list[str]) -> bool:
    """Acts on mail from outside the organization whose From or sender domain is one of
    the organization's domains, and quarantines, deletes, rejects, or redirects it."""
    claims = [get(s, n) or "" for n in ("from", "senderdomainis", "fromaddresscontainswords",
                                        "fromaddressmatchespatterns")]  # fmt: skip
    for header, test in (("headercontains", "words"), ("headermatches", "patterns")):
        if (get(s, f"{header}messageheader") or "").lower() == "from":
            claims.append(get(s, f"{header}{test}") or "")
    stops = any(get(s, n) for n in ("rejectmessagereasontext", "rejectmessageenhancedstatuscode",
                                    "redirectmessageto"))  # fmt: skip
    # Outside mail: FromScope NotInOrganization, or the same through an exception for mail
    # from inside the organization (review of 682).
    outside = (get(s, "fromscope") or "").lower() == "notinorganization" or (
        get(s, "exceptiffromscope") or ""
    ).lower() == "inorganization"
    return (
        outside
        and mentions(" ".join(claims), domains)
        and (stops or true(get(s, "quarantine")) or true(get(s, "deletemessage")))
    )


def warnings(f: Facts) -> list[Warn]:
    s, out = f.state, []
    if f.verb == "remove":
        return []
    if any(get(s, n) for n in FROM_EXCEPTIONS):
        if f.complete and f.domains:
            if spoof_blocking(s, f.domains):
                out.append(Warn("from_exception", FROM_TEXT, STRONG, ("T1656", "T1566")))
        else:
            reason = MAYBE + ("" if f.complete else NOT_IN_LOGS) + ("" if f.domains else NO_DOMAINS)
            fix = None if f.domains else "identities"
            out.append(Warn("from_exception", FROM_TEXT, reason, ("T1656", "T1566"), fix))
    if any(get(s, n) for n in TEXT_EXCEPTIONS):
        text = "Lets mail through by words in its subject or body"
        out.append(
            Warn("text_exception", text, "Anyone can put this text in a message", ("T1566",))
        )
    if any(not h.lower().startswith(STAMPED) for n in HEADER_EXCEPTIONS if (h := get(s, n))):
        text = "Lets mail through by a message header"
        out.append(Warn("header_exception", text, "The sender writes this header", ("T1566",)))
    return out


RULE = Family(
    name="transport rule",
    nouns=("transportrule",),
    folded=True,
    thing="rule",
    verbs={
        "new": "created",
        "set": "changed",
        "remove": "removed",
        "enable": "turned on",
        "disable": "turned off",
    },
    titles={"transportrule": "the transport rule"},
    phrases=PHRASES,
    describe=lambda f: (purpose(f.state), warnings(f)),
)
