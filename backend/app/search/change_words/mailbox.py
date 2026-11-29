"""Mailbox forwarding: Set-Mailbox, an admin change by D281 only when it sets forwarding
(ADR-0053 rows 3 and 6). Folded, so a later change that clears forwarding reads as
Cleared; any other parameter keeps its own name in words. No warnings."""

from __future__ import annotations

from app.search.change_words.base import Facts, Family, Seg, get, true
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt

PHRASES = {
    "forwardingsmtpaddress": "Forwards mail to the address",
    "forwardingaddress": "Forwards mail to the recipient",
    "delivertomailboxandforward": "Keeps a copy in the mailbox",
}
_KEYS = tuple(PHRASES)


def purpose(f: Facts) -> list[Seg] | None:
    s = f.state
    # With both set, Exchange ignores ForwardingSmtpAddress and forwards to the
    # ForwardingAddress recipient (Set-Mailbox reference; review of 688).
    to = get(s, "forwardingaddress") or get(s, "forwardingsmtpaddress")
    if not to:
        return [txt("Does not forward mail")] if any(k in s for k in _KEYS[:2]) else None
    out = [txt("Forwards this mailbox's mail to "), val(to)]
    if (keep := get(s, "delivertomailboxandforward")) is not None:
        out.append(txt(", keeping a copy" if true(keep) else ", keeping no copy"))
    return out


MAILBOX = Family(
    name="mailbox forwarding",
    nouns=("mailbox",),
    folded=True,
    thing="mailbox",
    verbs={"set": "changed"},
    titles={"mailbox": "the mailbox"},
    phrases=PHRASES,
    describe=lambda f: (purpose(f), []),
)
