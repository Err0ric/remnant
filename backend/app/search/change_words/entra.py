"""Entra admin changes (ADR-0053 rows 1 and 6): the sentence by D281's kind and the record's
own old and new values, read by `entra_change` in `search/admin_changes.py` from either
feed. Not folded: each record carries its own before and after, so nothing is looked up.
No warnings (row 9 names none for Entra)."""

from __future__ import annotations

import json
from typing import Any

from app.search.admin_changes import EntraChange
from app.search.change_words.base import Seg, words
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt

NAME = "Entra"
PHRASES = {
    "role.displayname": "Role",
    "conditionalaccesspolicy": "The policy's settings",
    "keydescription": "Credential",
    "accountenabled": "Account turned on",
    "displayname": "Name",
}
_ROLE_NAME = "role.displayname"


def phrase(name: str) -> str:
    return PHRASES.get(name.lower()) or words(name)


def _target(c: EntraChange, *types: str, untyped: bool = True) -> str | None:
    """The first target of one of `types`, else (with `untyped`) the first that is not a
    role or a policy: the Management API names only its object, with no type."""
    found = [n for n, t in c.targets if t in types]
    rest = [n for n, t in c.targets if t not in ("Role", "Policy")] if untyped else []
    return next(iter(found or rest), None)


def _role(c: EntraChange) -> str | None:
    named = [n for n, t in c.targets if t == "Role"]
    values = [new or old for n, old, new in c.properties if n.lower() == _ROLE_NAME]
    return next(iter(named + [x for x in values if x]), None)


def _or(x: str | None, words: str) -> Seg:
    return val(x) if x else txt(words)


def subject(c: EntraChange) -> str | None:
    """The object the change is about, for the view's `object`."""
    return c.targets[0][0] if c.targets else None


def sentence(kind: str, c: EntraChange) -> list[Seg]:
    """The words between who and when."""
    op = c.operation.lower()
    user = _or(_target(c, "User", "ServicePrincipal", "Group"), "a user")
    role = _or(_role(c), "a role")
    if kind == "role grant":
        return [txt(" gave "), user, txt(" the role "), role]
    if kind == "role removal":
        return [txt(" removed the role "), role, txt(" from "), user]
    if kind == "conditional access":
        did = {"add": "added", "delete": "deleted"}.get(op.partition(" ")[0], "changed")
        policy = _or(subject(c), "a policy")
        return [txt(f" {did} the Conditional Access policy "), policy]
    app = _or(_target(c, "Application", "ServicePrincipal"), "an app")
    if kind == "credential":
        return [txt(" added a credential to the app "), app]
    if kind == "app" and op.startswith("add owner"):
        owner = _or(_target(c, "User", untyped=False), "an owner")
        return [txt(" added "), owner, txt(" as an owner of "), app]
    if kind == "app":
        return [txt(" changed the app "), app]
    if kind == "password reset":
        return [txt(" reset the password of "), _or(_target(c, "User"), "a user")]
    if kind == "domain":
        return [txt(" changed the domain "), _or(subject(c), "a domain")]
    return [txt(" ran "), val(c.operation), *([txt(" on "), val(x)] if (x := subject(c)) else [])]


def purpose(kind: str, c: EntraChange) -> list[Seg] | None:
    """One line where what the change does is clear, else None."""
    user, role = _target(c, "User", "ServicePrincipal", "Group"), _role(c)
    if kind == "role grant" and user and role:
        return [txt("Gives "), val(user), txt(" the permissions of "), val(role)]
    if kind == "role removal" and user and role:
        return [txt("Takes the permissions of "), val(role), txt(" away from "), val(user)]
    if kind == "conditional access" and not c.operation.lower().startswith("delete"):
        return [txt("Decides when sign-ins need extra checks, such as MFA, or are blocked")]
    if kind == "credential" and (app := _target(c, "Application", "ServicePrincipal")):
        return [txt("Anyone holding the new credential can sign in as the app "), val(app)]
    return None


Row = tuple[str, str, str, str | None, str | None]  # change, setting, name, old, new
MAX_ROWS = 50


MAX_DEPTH = 20  # levels of a JSON value walked setting by setting


def _tree(text: str) -> dict[tuple[str, ...], str] | None:
    """A value's leaf settings by path when it is a JSON object or list (an empty value is
    none), else None. Read with `json.loads` only."""
    if not text.strip():
        return {}
    try:
        x = json.loads(text)
    except ValueError:
        return None
    if not isinstance(x, dict | list):
        return None
    out: dict[tuple[str, ...], str] = {}

    def walk(y: Any, path: tuple[str, ...]) -> None:
        # Deeper than any real policy: shown as written, never a recursion error (review 690).
        if len(path) >= MAX_DEPTH and isinstance(y, dict | list):
            out[path] = json.dumps(y)
            return
        if isinstance(y, dict) and y:
            for k, z in y.items():
                walk(z, (*path, str(k)))
        elif isinstance(y, list) and any(isinstance(z, dict | list) for z in y):
            for i, z in enumerate(y, 1):
                walk(z, (*path, str(i)))
        elif isinstance(y, list):
            out[path] = ", ".join(z if isinstance(z, str) else json.dumps(z) for z in y)
        else:
            out[path] = "" if y is None or y == {} else y if isinstance(y, str) else json.dumps(y)

    walk(x, ())
    return out


def _row(setting: str, name: str, old: str | None, new: str | None) -> Row | None:
    if old == new or not (old or new):
        return None
    if old is None or new is None:
        how = "added" if old is None else "removed"
    else:
        how = "added" if not old.strip() else "cleared" if not new.strip() else "changed"
    return (how, setting, name, old or None, new or None)


def changes(c: EntraChange) -> list[Row]:
    """Each modified property: added (no old value), removed, cleared (no new value), or
    changed old to new; one whose value did not change is left out. A value that is a JSON
    object or list (a Conditional Access policy is one property holding the whole policy)
    is compared setting by setting, by path ("Conditions > Users > Exclude users"). At most
    MAX_ROWS rows, then one saying how many more. Values whole: the page cuts them."""
    rows: list[Row | None] = []
    for name, old, new in c.properties:
        a, b = _tree(old), _tree(new)
        if a is None or b is None or not (a or b):
            rows.append(_row(phrase(name), name, old, new))
            continue
        for p in dict.fromkeys([*a, *b]):
            setting = " > ".join(words(x) for x in p) or phrase(name)
            rows.append(_row(setting, ".".join((name, *p)), a.get(p), b.get(p)))
    out = [x for x in rows if x]
    if len(out) > MAX_ROWS:
        more = len(out) - MAX_ROWS
        out = [*out[:MAX_ROWS], ("more", f"and {more} more settings changed", "", None, None)]
    return out
