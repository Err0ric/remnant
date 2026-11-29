"""Mailbox permissions: Add- and Remove-MailboxPermission (ADR-0053 rows 3 and 6). Not
folded: each record names the user and the rights it gives or takes away. No warnings."""

from __future__ import annotations

import re

from app.search.change_words.base import Facts, Family, Seg, Settings, get, true
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt

PHRASES = {
    "accessrights": "Rights",
    "user": "User",
    "inheritancetype": "Applies to",
    "deny": "Denies the rights",
    "automapping": "Opens the mailbox in the user's Outlook",
}
_RIGHTS = {
    "fullaccess": "open the mailbox and read all its mail",
    "readpermission": "read who can use the mailbox",
    "changepermission": "change who can use the mailbox",
    "changeowner": "change the mailbox's owner",
    "deleteitem": "delete the mailbox",
    "externalaccount": "use the mailbox as an outside account",
}


def _or(x: str | None, words: str) -> Seg:
    return val(x) if x else txt(words)


def sentence(verb: str, s: Settings, mailbox: str | None) -> list[Seg]:
    user, rights = _or(get(s, "user"), "a user"), _or(get(s, "accessrights"), "rights")
    on = [txt(" on mailbox "), _or(mailbox, "a mailbox")]
    deny = true(get(s, "deny"))  # a Deny entry takes rights away (review of 688)
    if verb == "add":
        return [txt(" denied " if deny else " gave "), user, txt(" "), rights, *on]
    if deny:
        return [txt(" lifted the denial of "), rights, txt(" for "), user, *on]
    return [txt(" removed "), rights, txt(" for "), user, *on]


def purpose(f: Facts) -> list[Seg] | None:
    s = f.state
    found = re.findall(r"[a-z]+", (get(s, "accessrights") or "").lower())
    known = [_RIGHTS[r] for r in found if r in _RIGHTS]
    if not known or not (user := get(s, "user")):
        return None
    deny = true(get(s, "deny"))
    if f.verb == "remove":
        can = "is no longer denied the right to" if deny else "can no longer"
    else:
        can = "cannot" if deny else "can"
    return [val(user), txt(f" {can} {' or '.join(known)}")]


MAILBOX_PERMISSION = Family(
    name="mailbox permission",
    nouns=("mailboxpermission",),
    folded=False,
    thing="mailbox",
    verbs={"add": "gave a permission on", "remove": "removed a permission on"},
    titles={"mailboxpermission": "a mailbox"},
    phrases=PHRASES,
    describe=lambda f: (purpose(f), []),
    sentence=sentence,
)
