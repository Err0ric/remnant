"""Microsoft 365 admin changes, one rule (owner, 2026-11-18).

The SQL macro `admin_change(message, raw)` is defined on every query connection, beside
`access_outcome`. It gives an admin change's kind, or NULL for anything else, and is the
only list of what counts: the library query `m365_admin_changes`, the Microsoft 365 page's
Admin changes and Mail security changes tiles, and the Dashboard's Admin role grants and
Conditional Access edits tiles all call it.

`admin_change_key(kind, event_id, correlation, actor, ts)` is how one change is counted
once (D122): Entra changes by correlation id, or by actor and minute when there is none;
Exchange cmdlets one per record (two rules made in one minute are two changes).
Microsoft's own first-party tenants are left out of every kind.
"""

from __future__ import annotations

from typing import Final

# An operation's name as every admin change caller compares it: lower case, no trailing
# period ("Add application." and "Add application" are one). `admin_op(message)` in SQL.
OP: Final[str] = "lower(rtrim(trim(message), '.'))"
# Exchange's own words for a forwarding change, also a risky mail rule (D132).
FORWARDING_OP: Final[str] = "set-mailbox"


def forwarding(op: str = "op") -> str:
    return f"{op} = '{FORWARDING_OP}' AND raw ILIKE '%Forwarding%'"


# Audit.Exchange admin cmdlets that change how mail is filtered, routed, or trusted.
_VERBS = "new|set|remove|enable|disable|rotate"
_NOUNS = (
    "transportrule",
    "tenantallowblocklist(items|spoofitems)?",
    "antiphish(policy|rule)",
    "hostedcontentfilter(policy|rule)",
    "(inbound|outbound)connector",
    "dkimsigningconfig",
    "accepteddomain",
)
EXCHANGE_CMDLETS: Final[str] = f"^({_VERBS})-({'|'.join(_NOUNS)})$"
FIRST_PARTY_TENANTS: Final[tuple[str, ...]] = (
    "f8cdef31-a31e-4b4a-93e4-5f571e91255a",
    "72f988bf-86f1-41af-91ab-2d7cd011db47",
)
# Kinds in order; the first that matches names the change.
KINDS: Final[tuple[tuple[str, str], ...]] = (
    ("role grant", "{op} IN ('add member to role', 'add eligible member to role')"),
    ("role removal", "{op} IN ('remove member from role', 'remove eligible member from role')"),
    ("conditional access", "{op} LIKE '%conditional access policy'"),
    ("credential", "{op} = 'add service principal credentials'"),
    ("app", "{op} IN ('update application', 'add owner to application')"),
    ("password reset", "{op} = 'reset user password'"),
    ("domain", "{op} IN ('set domain authentication', 'update domain')"),
    (
        "mail security",
        f"regexp_matches({{op}}, '{EXCHANGE_CMDLETS}')"
        " OR {op} IN ('add-mailboxpermission', 'remove-mailboxpermission')"
        f" OR ({forwarding('{op}')})",
    ),
)
MAIL_SECURITY: Final[str] = "mail security"

ADMIN_CHANGE: Final[str] = "admin_change(message, raw)"


def _macro() -> str:
    # The tenant check runs only on a row that matched a kind, so other rows never scan raw
    # for it.
    first_party = " OR ".join(f"raw LIKE '%{t}%'" for t in FIRST_PARTY_TENANTS)
    whens = " ".join(
        f"WHEN ({cond.replace('{op}', OP)}) AND NOT ({first_party}) THEN '{kind}'"
        for kind, cond in KINDS
    )
    return f"CREATE OR REPLACE TEMP MACRO {ADMIN_CHANGE} AS CASE {whens} END"


_KEY_MACRO: Final[str] = (
    "CREATE OR REPLACE TEMP MACRO admin_change_key(kind, event_id, correlation, actor, ts) AS"
    f" CASE WHEN kind = '{MAIL_SECURITY}' THEN event_id ELSE coalesce(correlation,"
    " coalesce(lower(actor), '') || '|' || strftime(ts, '%Y-%m-%d %H:%M')) END"
)


def admin_change_key(kind: str, ts: str) -> str:
    """The key one change is counted by, on `events` columns."""
    return f"admin_change_key({kind}, event_id, metadata_correlation_uid, actor_user_name, {ts})"


def macro_sql() -> str:
    return f"CREATE OR REPLACE TEMP MACRO admin_op(message) AS {OP};\n{_macro()};\n{_KEY_MACRO}"
