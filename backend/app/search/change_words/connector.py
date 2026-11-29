"""Inbound and outbound connectors: New, Set, Remove (ADR-0053 rows 3 and 6). Folded; an
inbound and an outbound connector may share a name, so each is its own family."""

from __future__ import annotations

from collections.abc import Callable

from app.search.change_words.base import SET_VERBS, Facts, Family, Seg, get, true
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt

PHRASES = {
    "enabled": "Turned on",
    "connectortype": "Connects to",
    "senderdomains": "Sender domains",
    "senderipaddresses": "Sending IP addresses",
    "recipientdomains": "Recipient domains",
    "smarthosts": "Smart hosts",
    "usemxrecord": "Routes by MX record",
    "requiretls": "Requires TLS",
    "restrictdomainstocertificate": "Accepts the sender domains only with this certificate",
    "restrictdomainstoipaddresses": "Accepts the sender domains only from these IP addresses",
    "tlssendercertificatename": "Sender certificate name",
    "tlssettings": "TLS check",
    "tlsdomain": "TLS certificate domain",
    "cloudservicesmailenabled": "Keeps internal mail headers (hybrid)",
    "comment": "Comment",
    "name": "Name",
}


def _inbound(f: Facts) -> list[Seg] | None:
    s, out = f.state, [txt("Accepts mail")]
    for key, words in (("senderdomains", " from the domains "),
                       ("senderipaddresses", " sent from "),
                       ("tlssendercertificatename", " with a certificate for ")):  # fmt: skip
        out += [txt(words), val(x)] if (x := get(s, key)) else []
    if len(out) == 1:
        return None
    return out + ([txt(", and requires TLS")] if true(get(s, "requiretls")) else [])


def _outbound(f: Facts) -> list[Seg] | None:
    s, out = f.state, [txt("Sends mail")]
    out += [txt(" for the domains "), val(x)] if (x := get(s, "recipientdomains")) else []
    if hosts := get(s, "smarthosts"):
        out += [txt(" through "), val(hosts)]
    elif true(get(s, "usemxrecord")):
        out.append(txt(" by MX record"))
    if len(out) == 1:
        return None
    return out + ([txt(", with the TLS check "), val(x)] if (x := get(s, "tlssettings")) else [])


def _connector(kind: str, describe: Callable[[Facts], list[Seg] | None]) -> Family:
    noun = f"{kind}connector"
    return Family(
        name=f"{kind} connector", nouns=(noun,), folded=True, thing="connector", verbs=SET_VERBS,
        titles={noun: f"the {kind} connector"}, phrases=PHRASES,
        describe=lambda f: (describe(f), []),
    )  # fmt: skip


INBOUND = _connector("inbound", _inbound)
OUTBOUND = _connector("outbound", _outbound)
