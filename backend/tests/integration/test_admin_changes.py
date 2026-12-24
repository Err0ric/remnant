"""Owner, 2026-11-18: one admin change rule, `admin_change`, for the library query, the
Microsoft 365 page, and the Dashboard tiles, with Exchange's admin cmdlets counted as mail
security changes. Every number here is the same set of changes."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.engine.duckdb import QueryScope
from app.enrich.networks import Places
from app.search.dashboard import changes_drill
from app.search.dashboard_run import _Run
from app.search.dashboard_sections import _identity
from app.search.library import LIBRARY_DIR, load
from app.search.m365 import overview
from app.search.params import bind, compile_sql
from tests.integration.test_m365_area import SOURCES, _op
from tests.integration.test_m365_consents import _row, _write
from tests.integration.test_schedules import make_lab

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
START = datetime(2026, 9, 30, tzinfo=UTC)

# Exchange admin cmdlets, one record each: (Operation, parameters, kind or None).
EXCHANGE: list[tuple[str, dict[str, str], str | None]] = [
    ("New-TransportRule", {"Name": "Block outside spoofs"}, "mail security"),
    ("Set-TransportRule", {"Identity": "Block outside spoofs"}, "mail security"),
    ("Remove-TransportRule", {"Identity": "Old rule"}, "mail security"),
    ("Enable-TransportRule", {"Identity": "Old rule"}, "mail security"),
    ("Disable-TransportRule", {"Identity": "Old rule"}, "mail security"),
    ("New-TenantAllowBlockListItems", {"ListType": "Sender"}, "mail security"),
    ("New-TenantAllowBlockListSpoofItems", {"SpoofedUser": "example.net"}, "mail security"),
    ("Remove-TenantAllowBlockListSpoofItems", {"Ids": "1"}, "mail security"),
    ("Set-AntiPhishPolicy", {"Identity": "Office365 AntiPhish Default"}, "mail security"),
    ("New-AntiPhishRule", {"Name": "Strict"}, "mail security"),
    ("Set-HostedContentFilterPolicy", {"Identity": "Default"}, "mail security"),
    ("Disable-HostedContentFilterRule", {"Identity": "Strict"}, "mail security"),
    ("New-InboundConnector", {"Name": "Partner"}, "mail security"),
    ("Set-OutboundConnector", {"Identity": "Relay"}, "mail security"),
    ("Set-DkimSigningConfig", {"Identity": "example.com"}, "mail security"),
    ("Rotate-DkimSigningConfig", {"Identity": "example.com"}, "mail security"),
    ("New-AcceptedDomain", {"DomainName": "example.org"}, "mail security"),
    ("Set-Mailbox", {"ForwardingSmtpAddress": "smtp:out@example.net"}, "mail security"),
    ("Add-MailboxPermission", {"AccessRights": "FullAccess", "User": "mallory"}, "mail security"),
    # D282: removing a permission counts too.
    ("Remove-MailboxPermission", {"AccessRights": "FullAccess", "User": "ivan"}, "mail security"),
    # Not admin changes: a person's own inbox rule, a mailbox setting that is not
    # forwarding, a read-only cmdlet, and a similar name that is not a listed family.
    ("New-InboxRule", {"Name": "a", "MoveToFolder": "Junk Email"}, None),
    ("Set-Mailbox", {"RetainDeletedItemsFor": "30"}, None),
    ("Get-TransportRule", {}, None),
    ("Set-TransportConfig", {"MaxSendSize": "35MB"}, None),
]
MAIL_SECURITY = sum(1 for _, _, kind in EXCHANGE if kind)


def _directory(test: str, i: int, **change: Any) -> dict[str, Any]:
    return _row(
        "m365_directory_audit", test, "m365_graph",
        id=f"Directory_9{i:03d}", correlationId=f"c0000000-0000-4000-8000-00000000090{i}",
        activityDateTime=f"2026-10-28T10:0{i}:00Z", **change,
    )  # fmt: skip


@pytest.fixture(scope="module")
def lab(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    tmp: Path = tmp_path_factory.mktemp("admin_changes")
    lab = make_lab(tmp)
    rows = [_op(name, 900 + i, **params) for i, (name, params, _) in enumerate(EXCHANGE)]
    rows[0]["raw"] = rows[0]["raw"].replace(
        '"Workload"', '"ObjectId": "Block outside spoofs", "Workload"'
    )
    rows += [
        _directory("role assignment by a user", 1),
        _directory("conditional access policy deleted", 2),
        # Microsoft's own tenant granting a role: left out everywhere.
        _directory(
            "role assignment by a user", 3,
            initiatedBy={"app": {"displayName": "x",
                                 "servicePrincipalId": "f8cdef31-a31e-4b4a-93e4-5f571e91255a"}},
        ),
        _directory("role assignment by a user", 4, activityDisplayName="Reset user password"),
    ]  # fmt: skip
    _write(lab["app"].state.engine, rows)
    return lab


def _kinds(engine: Any) -> dict[str, str | None]:
    res = engine.run(
        "SELECT message, raw, admin_change(message, raw) FROM events"
        " WHERE template_id IN ('m365_directory_audit', 'm365_management_activity')",
        QueryScope(None),
    )
    return {str(raw): kind for _, raw, kind in res.rows}


def test_each_cmdlet_family_is_a_mail_security_change_and_nothing_else_is(
    lab: dict[str, Any],
) -> None:
    kinds = _kinds(lab["app"].state.engine)
    for name, params, want in EXCHANGE:
        got = [
            k for raw, k in kinds.items()
            if f'"Operation": "{name}"' in raw
            and all(f'"Value": "{v}"' in raw for v in params.values())
        ]  # fmt: skip
        assert got == [want], name
    directory = sorted(str(k) for raw, k in kinds.items() if "Directory_9" in raw)
    assert directory == ["None", "conditional access", "password reset", "role grant"]


def test_the_library_the_page_and_the_dashboard_count_the_same_changes(
    lab: dict[str, Any],
) -> None:
    engine = lab["app"].state.engine
    q = next(
        x for x in load(LIBRARY_DIR / "m365" / "pack.yaml").queries if x.id == "m365_admin_changes"
    )
    end = NOW
    res = engine.run(
        compile_sql(q.sql), QueryScope(None, START, end), bind(q.params, {}, START, end, q.sql)
    )
    rows = [dict(zip(res.columns, r, strict=True)) for r in res.rows]
    by_kind: dict[str, int] = {}
    for r in rows:
        by_kind[r["change"]] = by_kind.get(r["change"], 0) + 1
    assert by_kind == {
        "mail security": MAIL_SECURITY, "role grant": 1, "conditional access": 1,
        "password reset": 1,
    }  # fmt: skip
    # An Exchange change names the object it changed (its ObjectId).
    rule = next(r for r in rows if r["operation"] == "new-transportrule")
    assert rule["target"] == "Block outside spoofs"

    m = overview(engine, None, SOURCES, Places((), (), False, None), "30d", NOW)
    assert m.admin_changes is not None and m.mail_security is not None
    assert m.admin_changes.value == len(rows)
    assert m.mail_security.value == MAIL_SECURITY
    # Each tile opens exactly the changes it counts.
    fill = {"{from}": (NOW - (NOW - START)).isoformat(), "{to}": NOW.isoformat()}
    for kpi, n in ((m.admin_changes, len(rows)), (m.mail_security, MAIL_SECURITY)):
        sql = str(kpi.drill)
        for k, v in fill.items():
            sql = sql.replace(k, v)
        assert len(engine.run(sql, QueryScope(None, START, NOW)).rows) == n

    run = _Run(engine, QueryScope(None, START, NOW), {"start": m.start})
    ident = _identity(
        run, ["m365_graph", "m365_mgmt"], Places((), (), False, None), lambda ips: {}, "30d",
        NOW, {},
    )  # fmt: skip
    assert (ident.role_grants.value, ident.ca_edits.value) == (1, 1)
    assert ident.role_grants.drill == changes_drill("role grant")
