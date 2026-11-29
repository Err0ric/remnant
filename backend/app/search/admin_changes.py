"""Microsoft 365 > Admin, read for what matters (owner, 2026-11-01).

On a tenant with directory sync, nearly every directory record is a sync or provisioning
cycle (an import or an execution every few minutes by a sync service), and the one real
change by an app is buried. Each change here is one row per operation (D122) with:

- who did it: a person, or an app by name. A Management API actor written
  `ServicePrincipal_<id>` is named from the directory audits in the window (the app that
  initiated a change, or a service principal a change targeted). No call to Microsoft:
  the connector's permissions stay as ADR-0002 lists them.
- what changed: the property names in the change details.
- provisioning: a sync or provisioning cycle by an app. The page groups these per service
  and day, and shows a failed cycle on its own.
- routine or not: role, policy, consent, credential, and user create, delete, or disable
  changes rank above routine updates, which the page hides by default.

Consents stay on the Apps tab (D122). Everything is SQL over `events`; no model is called.
Beside it, `entra_change` reads one Entra record's changes in Python for the admin change
view (ADR-0053 row 1), so one module reads Entra change details.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from app.engine.admin_changes import OP
from app.search import drill

TS = drill.TS
DIR = "template_id = 'm365_directory_audit'"
MGMT = (
    "template_id = 'm365_management_activity'"
    " AND json_extract_string(raw, '$.Workload') = 'AzureActiveDirectory'"
)
# Operations a sync or provisioning service runs on a cycle.
CYCLE_OPS = ("import", "export", "execution", "synchronization", "synchronize")
# Higher first; anything not listed is routine (0).
RANKS: tuple[tuple[int, str], ...] = (
    (5, "op LIKE '%role%'"),
    (4, "op LIKE '%policy%'"),
    (4, "op LIKE '%credential%' OR op LIKE '%certificates and secrets%'"),
    (4, "op LIKE 'add owner%' OR op LIKE 'add service principal%' OR op = 'add application'"),
    (3, "op IN ('add user', 'delete user', 'hard delete user', 'disable account',"
        " 'restore user', 'enable account', 'reset user password', 'reset password')"),
    (3, "list_contains(changed, 'AccountEnabled')"),
    (2, "op LIKE 'delete%' OR op LIKE 'remove%'"),
)  # fmt: skip
SP = r"^ServicePrincipal_([0-9A-Fa-f-]{36})$"
# Entra renames a deleted user to "<object id without dashes><original UPN>".
DELETED_UPN = r"^[0-9a-f]{32}(.+@.+)$"
# Containers in the change details, not properties (owner, 2026-11-01).
NOT_PROPERTIES = ("Included Updated Properties",)
# The directory sync service (Microsoft Entra Connect, its cloud sync, and the sync
# account) and the properties only it sets on an object it brought from AD.
SYNC_ACTOR = r"syncfabric|^sync_|on-premises directory synchronization|entra connect|ad connect"
SYNC_PROPERTIES = ("DirSyncEnabled", "OnPremisesObjectIdentifier")
# What a change is about. Matched in this order (an app's secret is a credential, not an
# app change); the page shows the groups in `AREA_ORDER`.
AREAS: tuple[tuple[str, str], ...] = (
    ("Credentials", "op LIKE '%credential%' OR op LIKE '%certificates and secrets%'"
                    " OR op LIKE '%password%' OR op LIKE '%authentication method%'"),
    ("Roles and apps", "op LIKE '%role%' OR op LIKE '%application%'"
                       " OR op LIKE '%service principal%'"
                       " OR op LIKE '%owner%' OR op LIKE '%consent%' OR op LIKE '%oauth%'"),
    ("Policies", "op LIKE '%policy%' OR op LIKE '%setting%'"),
    ("Users", "op LIKE '%user%' OR op LIKE '%account%'"),
    ("Groups", "op LIKE '%group%'"),
)  # fmt: skip
AREA_ORDER = ("Roles and apps", "Credentials", "Policies", "Users", "Groups", "Other")


def _area() -> str:
    cases = " ".join(f"WHEN {cond} THEN '{name}'" for name, cond in AREAS)
    return f"CASE {cases} ELSE 'Other' END"


def _rank() -> str:
    cases = " ".join(f"WHEN {cond} THEN {n}" for n, cond in RANKS)
    return f"CASE {cases} ELSE 0 END"


# An app's name by its service principal id, from the directory audits in the scope: the one
# rule for the Admin tab and the admin change view (review of 690).
NAMES = (
    "names AS (\n"  # noqa: S608  # fixed SQL text
    "  SELECT lower(id) AS id, any_value(name) AS name FROM (\n"
    "    SELECT json_extract_string(raw, '$.initiatedBy.app.servicePrincipalId') AS id,\n"
    "           json_extract_string(raw, '$.initiatedBy.app.displayName') AS name\n"
    f"    FROM events WHERE {DIR}\n"
    "    UNION ALL\n"
    "    SELECT unnest(json_extract_string(raw, '$.targetResources[*].id')),\n"
    "           unnest(json_extract_string(raw, '$.targetResources[*].displayName'))\n"
    f"    FROM events WHERE {DIR}\n"
    "      AND list_contains(json_extract_string(raw, '$.targetResources[*].type'),"
    " 'ServicePrincipal')\n"
    "  ) WHERE nullif(id, '') IS NOT NULL AND nullif(name, '') IS NOT NULL\n"
    "    AND name <> 'Unknown'\n"
    "  GROUP BY 1\n"
    ")"
)
ADMIN_SQL = (
    f"WITH {NAMES},\n"  # noqa: S608  # fixed SQL text
    "r AS (\n"
    f"  SELECT {TS} AS ts, {OP} AS op, actor_user_name AS who, event_id, status_id,\n"
    "         coalesce(resource_name,\n"
    "                  json_extract_string(raw, '$.targetResources[0].userPrincipalName'),\n"
    "                  json_extract_string(raw, '$.targetResources[0].displayName')) AS target,\n"
    "         json_extract_string(raw, '$.initiatedBy.user.userPrincipalName') IS NULL AS by_app,\n"
    "         lower(json_extract_string(raw, '$.initiatedBy.app.servicePrincipalId')) AS app_id,\n"
    "         json_extract_string(raw, '$.loggedByService') AS service,\n"
    "         json_extract_string(raw, '$.targetResources[*].modifiedProperties[*].displayName')\n"
    "           AS changed,\n"
    "         coalesce(metadata_correlation_uid,\n"
    "                  coalesce(lower(actor_user_name), '') || '|'\n"
    f"                    || strftime({TS}, '%Y-%m-%d %H:%M')) AS k,\n"
    "         'graph' AS feed\n"
    f"  FROM events WHERE {DIR}\n"
    "  UNION ALL\n"
    f"  SELECT {TS}, {OP}, actor_user_name, event_id, status_id,\n"
    "         coalesce(resource_name, json_extract_string(raw, '$.ObjectId')),\n"
    "         NOT contains(coalesce(actor_user_name, ''), '@'),\n"
    f"         lower(regexp_extract(actor_user_name, '{SP}', 1)),\n"
    "         NULL,\n"
    "         json_extract_string(raw, '$.ModifiedProperties[*].Name'),\n"
    "         coalesce(metadata_correlation_uid,\n"
    "                  coalesce(lower(actor_user_name), '') || '|'\n"
    f"                    || strftime({TS}, '%Y-%m-%d %H:%M')),\n"
    "         'mgmt'\n"
    f"  FROM events WHERE {MGMT}\n"
    "),\n"
    "g1 AS (\n"
    "  SELECT min(ts) AS time, op, any_value(who) AS who, bool_and(by_app) AS by_app,\n"
    "         any_value(nullif(app_id, '')) AS app_id, any_value(service) AS service,\n"
    "         any_value(target) AS target, max(status_id) AS status_id,\n"
    "         list(event_id) AS event_ids,\n"
    "         list_filter(list_sort(list_distinct(flatten(list(coalesce(changed, []))))),\n"
    f"           c -> NOT list_contains({list(NOT_PROPERTIES)}, c)) AS changed,\n"
    "         CASE WHEN count(DISTINCT feed) > 1 THEN 'both' ELSE any_value(feed) END AS feed\n"
    "  FROM r\n"
    "  WHERE op NOT IN ('userloggedin', 'userloginfailed')\n"
    "    AND op NOT LIKE 'consent to application%'\n"
    "  GROUP BY k, op\n"
    "  HAVING min(ts) >= TIMESTAMPTZ '{from}' AND min(ts) < TIMESTAMPTZ '{to}'\n"
    "),\n"
    # D122 across feeds (owner, 2026-11-01): when Graph and the Management API give one
    # change different keys (no shared correlation id, a different actor name), the copies
    # still agree on the operation, the target, and the second. The n-th copy from one feed
    # pairs with the n-th from the other, so two real changes in one second stay two rows.
    "m AS (\n"
    "  SELECT *, CASE WHEN feed = 'both' THEN event_ids[1] ELSE op || '|'\n"
    "              || lower(coalesce(target, '')) || '|'\n"
    "              || strftime(time, '%Y-%m-%d %H:%M:%S') END AS k2,\n"
    "         row_number() OVER (PARTITION BY feed, op, lower(coalesce(target, '')),\n"
    "           date_trunc('second', time) ORDER BY time, event_ids[1]) AS nth\n"
    "  FROM g1\n"
    "),\n"
    "g AS (\n"
    "  SELECT min(time) AS time, op, coalesce(any_value(who) FILTER (WHERE feed <> 'mgmt'),\n"
    "           any_value(who)) AS who, bool_and(by_app) AS by_app,\n"
    "         any_value(app_id) AS app_id, any_value(service) AS service,\n"
    "         coalesce(any_value(target) FILTER (WHERE feed <> 'mgmt'), any_value(target))\n"
    "           AS target, max(status_id) AS status_id, flatten(list(event_ids)) AS event_ids,\n"
    "         list_sort(list_distinct(flatten(list(changed)))) AS changed\n"
    "  FROM m\n"
    "  GROUP BY k2, op, nth\n"
    "),\n"
    "n AS (\n"
    "  SELECT g.*, names.name AS app_name FROM g LEFT JOIN names ON names.id = g.app_id\n"
    ")\n"
    "SELECT time,\n"
    # An app with no name in the window shows its id rather than nothing (owner).
    "       CASE WHEN regexp_matches(coalesce(who, ''), '" + SP + "')\n"
    "            THEN coalesce(app_name, regexp_extract(who, '" + SP + "', 1))\n"
    "            ELSE coalesce(who, app_name, app_id) END AS actor,\n"
    "       CASE WHEN by_app THEN 'app' ELSE 'person' END AS actor_kind, app_id,\n"
    "       op AS operation,\n"
    "       coalesce(nullif(regexp_extract(lower(target), '" + DELETED_UPN + "', 1), ''), target)\n"
    "         AS target,\n"
    "       regexp_matches(lower(coalesce(target, '')), '" + DELETED_UPN + "') AS target_deleted,\n"
    "       CASE WHEN status_id = 2 THEN 'Failure' ELSE 'Success' END AS status,\n"
    "       len(event_ids) AS events, event_ids,\n"
    "       array_to_string(changed, ', ') AS changed,\n"
    f"       by_app AND list_contains({list(CYCLE_OPS)}, op) AS provisioning,\n"
    "       coalesce(app_name, CASE WHEN regexp_matches(coalesce(who, ''), '"
    + SP
    + "') THEN NULL ELSE who END, service, who) AS service,\n"
    f"       {_rank()} AS rank,\n"
    f"       {_area()} AS area,\n"
    # Created or changed on-premises and synced up: the directory sync service is the
    # actor and the sync properties are among those changed (owner, 2026-11-01).
    "       regexp_matches(lower(coalesce(who, '') || ' ' || coalesce(app_name, '')),\n"
    f"                      '{SYNC_ACTOR}')\n"
    f"         AND list_has_any(changed, {list(SYNC_PROPERTIES)}) AS synced\n"
    "FROM n\n"
    "ORDER BY rank DESC, time DESC"
)


@dataclass(frozen=True, slots=True)
class EntraChange:
    """One Entra record's change details, from either feed."""

    operation: str  # "Add member to role", no trailing period
    targets: list[tuple[str, str | None]]  # name or UPN, and its type when the feed says
    properties: list[tuple[str, str, str]]  # name, old, new, as shown


def shown(x: Any) -> str:
    """An Entra value as shown: Entra writes values as JSON text (`"[\\"x\\"]"`,
    `"\\"x\\""`), so one level of JSON quoting or a one-item list is taken off and any
    other text is kept as written. Only ever read as JSON data, never evaluated."""
    text = "" if x is None else x if isinstance(x, str) else json.dumps(x)
    try:
        inner = json.loads(text)
    except ValueError:
        return text
    if isinstance(inner, list) and len(inner) <= 1:
        inner = inner[0] if inner else None
    return inner if isinstance(inner, str) else "" if inner is None else text


def _list(x: Any) -> list[dict[str, Any]]:
    return [y for y in x if isinstance(y, dict)] if isinstance(x, list) else []


def _named(name: Any) -> str:
    """A target's name, a deleted user's renamed UPN back to the plain UPN, as the Admin tab
    shows it (`DELETED_UPN`)."""
    m = re.match(DELETED_UPN, str(name).lower())
    return m.group(1) if m else str(name)


def entra_change(raw: str) -> EntraChange | None:
    """The record's operation, targets, and modified properties, from a Graph directory
    audit (`targetResources[*].modifiedProperties`) or a Management API record of the
    AzureActiveDirectory workload (`ObjectId`, `ModifiedProperties`); None for anything
    else. The containers the Admin tab ignores (`NOT_PROPERTIES`) are left out here too."""
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    if "Operation" in doc:  # the Management API shape
        if doc.get("Workload") != "AzureActiveDirectory":
            return None
        op, obj = str(doc.get("Operation") or ""), doc.get("ObjectId")
        targets: list[tuple[str, str | None]] = [(_named(obj), None)] if obj else []
        props = [(p.get("Name"), p.get("OldValue"), p.get("NewValue"))
                 for p in _list(doc.get("ModifiedProperties"))]  # fmt: skip
    else:
        op, props = str(doc.get("activityDisplayName") or ""), []
        targets = []
        for t in _list(doc.get("targetResources")):
            name = t.get("userPrincipalName") or t.get("displayName")
            if name and name != "Unknown":  # Entra's "no name" (owner, 2026-11-01)
                targets.append((_named(name), str(t["type"]) if t.get("type") else None))
            props += [(p.get("displayName"), p.get("oldValue"), p.get("newValue"))
                      for p in _list(t.get("modifiedProperties"))]  # fmt: skip
    return EntraChange(
        op.strip().rstrip("."),
        targets,
        [(str(n), shown(o), shown(x)) for n, o, x in props if n and n not in NOT_PROPERTIES],
    )
