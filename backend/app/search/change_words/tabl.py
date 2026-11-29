"""Tenant Allow/Block List items and spoof items (ADR-0053 rows 3, 6 and 9 (d)).

Not folded: each cmdlet is a list of entries (spoof items share the Identity `Default`),
so the view describes the entries this one event adds, changes, or removes."""

from __future__ import annotations

from app.search.change_words.base import Facts, Family, Seg, Settings, Warn, get, true
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt

SPOOF = "tenantallowblocklistspoofitems"
PHRASES = {
    "listtype": "List",
    "listsubtype": "List kind",
    "entries": "Entries",
    "ids": "Entry IDs",
    "block": "Block",
    "allow": "Allow",
    "expirationdate": "Expires",
    "noexpiration": "Never expires",
    "removeafter": "Remove after this many days without use",
    "notes": "Notes",
    "spoofeduser": "Spoofed sender",
    "sendinginfrastructure": "Sending server or domain",
    "spooftype": "Spoof type",
    "action": "Action",
}
_KINDS = {"sender": "senders", "url": "URLs", "filehash": "files with the hashes",
          "ip": "IP addresses"}  # fmt: skip
SPOOF_TEXT = "Allows spoofed mail from any sending server"
SPOOF_REASON = "Allows anyone to send as this address from anywhere"


def _spoof(s: Settings, verb: str) -> list[Seg] | None:
    if verb == "remove":
        return [txt("Removes spoofed sender entries "), val(get(s, "ids") or "")]
    user, action = get(s, "spoofeduser"), (get(s, "action") or "").lower()
    if not user and verb == "set" and action in ("allow", "block") and get(s, "ids"):
        # A Set record names the entries by id only.
        return [
            txt("Sets spoofed sender entries "),
            val(get(s, "ids") or ""),
            txt(f" to {action}"),
        ]
    if not user or action not in ("allow", "block"):
        return None
    out = [txt(f"{action.title()}s mail that spoofs "), val(user)]
    if infra := get(s, "sendinginfrastructure"):
        out += [txt(" when it is sent from "), val(infra)]
    return out


SPOOF_SET_TEXT = "Allows spoofed mail from an existing entry"
SPOOF_SET_REASON = (
    "This record does not say where the entry may send from; if the entry has no sending"
    " infrastructure, anyone can send as that address from anywhere"
)


def _items(s: Settings, verb: str) -> list[Seg] | None:
    kind = _KINDS.get((get(s, "listtype") or "").lower(), "entries")
    what = get(s, "entries") or get(s, "ids")
    if verb == "remove":
        how = "Removes"
    elif true(get(s, "block")):
        how = "Blocks"
    elif true(get(s, "allow")):
        how = "Allows"
    else:
        how = "Changes"
    return [txt(f"{how} {kind} "), val(what)] if what else None


def warnings(f: Facts) -> list[Warn]:
    s = f.state
    infra = get(s, "sendinginfrastructure")
    if f.noun != SPOOF or (get(s, "action") or "").lower() != "allow":
        return []
    if f.verb == "new" and (infra is None or infra == "*"):
        return [Warn("spoof_allow", SPOOF_TEXT, SPOOF_REASON, ("T1656", "T1566"))]
    if f.verb == "set":
        # A Set record names only the entry and its action, never where it may send from
        # (review of 682): say what is known, not that anyone can send from anywhere.
        return [Warn("spoof_allow", SPOOF_SET_TEXT, SPOOF_SET_REASON, ("T1656", "T1566"))]
    return []


def _describe(f: Facts) -> tuple[list[Seg] | None, list[Warn]]:
    p = _spoof(f.state, f.verb) if f.noun == SPOOF else _items(f.state, f.verb)
    return p, warnings(f)


TABL = Family(
    name="Tenant Allow/Block List",
    nouns=("tenantallowblocklist", "tenantallowblocklistitems", SPOOF),
    folded=False,
    thing="list",
    verbs={
        "new": "added entries to",
        "set": "changed entries in",
        "remove": "removed entries from",
    },
    titles={
        "tenantallowblocklist": "the Tenant Allow/Block List",
        "tenantallowblocklistitems": "the Tenant Allow/Block List",
        SPOOF: "the spoofed senders of the Tenant Allow/Block List",
    },
    phrases=PHRASES,
    describe=_describe,
)
