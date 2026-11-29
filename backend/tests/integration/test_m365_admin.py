"""Microsoft 365 > Admin (owner, 2026-11-01): sync and provisioning cycles apart from
changes, apps named instead of ServicePrincipal_<id>, a readable status, an event count,
the properties changed, and real admin changes ranked above routine ones. All names here
are synthetic."""

import copy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.engine.duckdb import QueryScope
from app.ingest.writer import LakeWriter
from app.search import drill
from app.search.admin_changes import ADMIN_SQL
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import make_lab

NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)
SYNC_SP = "11111111-1111-4111-8111-111111111111"
HR_SP = "22222222-2222-4222-8222-222222222222"


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _dir(at: datetime, op: str, result: str = "success", **more: Any) -> dict[str, Any]:
    return _row(
        "m365_directory_audit", "change by an app", "m365_graph",
        activityDisplayName=op, activityDateTime=_iso(at), result=result, **more,
    )  # fmt: skip


def _records() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    sync = {"app": {"displayName": "Example Directory Sync", "servicePrincipalId": SYNC_SP}}
    scim = {"app": {"displayName": "Example SCIM Connector"}}
    t = NOW - timedelta(hours=30)
    while t < NOW:  # a cycle every 10 minutes: an import and an execution each
        for op in ("Import", "Execution"):
            out.append(_dir(t, op, initiatedBy=sync, loggedByService="Account Provisioning"))
        out.append(_dir(t, "Export", initiatedBy=scim, loggedByService="Account Provisioning"))
        t += timedelta(minutes=10)
    out.append(_dir(NOW - timedelta(hours=2), "Execution", "failure", initiatedBy=sync))
    # The directory names the HR connector when it is the target of a change.
    out.append(
        _dir(
            NOW - timedelta(hours=20), "Update service principal",
            initiatedBy={"user": {"userPrincipalName": "admin@example.com"}},
            targetResources=[{"id": HR_SP, "displayName": "Example HR Connector",
                              "type": "ServicePrincipal"}],
        )
    )  # fmt: skip
    # The one real change by an app, from the Management API, as ServicePrincipal_<id>.
    out.append(
        _row(
            "m365_management_activity", "failed Entra logon", "m365_mgmt",
            CreationTime=_iso(NOW - timedelta(hours=5))[:-1], Operation="Update user.",
            ResultStatus="Success", UserId=f"ServicePrincipal_{HR_SP}", ObjectId="grace@example.com",
            Id="6b2f3a10-0000-4000-8000-0000000000aa",
            ModifiedProperties=[{"Name": "Department", "NewValue": "Finance"},
                                {"Name": "JobTitle", "NewValue": "Analyst"}],
        )
    )  # fmt: skip
    out.append(
        _dir(
            NOW - timedelta(hours=3), "Add member to role",
            initiatedBy={"user": {"userPrincipalName": "admin@example.com"}},
            targetResources=[{"displayName": "Helpdesk Administrator", "type": "Role"}],
        )
    )  # fmt: skip
    out.append(
        _dir(
            NOW - timedelta(hours=1), "Update user",
            initiatedBy={"user": {"userPrincipalName": "admin@example.com"}},
            targetResources=[{"userPrincipalName": "erin@example.com", "type": "User",
                              "modifiedProperties": [{"displayName": "MobilePhone"}]}],
        )
    )  # fmt: skip
    # A deleted user, as Entra renames them, and a container in the change details.
    out.append(
        _dir(
            NOW - timedelta(hours=6), "Delete user",
            initiatedBy={"user": {"userPrincipalName": "admin@example.com"}},
            targetResources=[{"userPrincipalName": "0123456789abcdef0123456789abcdefj.doe@example.com",
                              "type": "User",
                              "modifiedProperties": [{"displayName": "Included Updated Properties"},
                                                     {"displayName": "AccountEnabled"}]}],
        )
    )  # fmt: skip
    # A credential removed by an app the window never names.
    out.append(
        _dir(
            NOW - timedelta(hours=7), "Remove service principal credentials",
            initiatedBy={"app": {"servicePrincipalId": "33333333-3333-4333-8333-333333333333"}},
            targetResources=[{"displayName": "Example Reporting App", "type": "ServicePrincipal"}],
        )
    )  # fmt: skip
    return out


def _rows(tmp_path: Path) -> list[dict[str, Any]]:
    engine = make_lab(tmp_path)["app"].state.engine
    LakeWriter(engine._lake).write(_records())
    start = NOW - timedelta(days=7)
    sql = ADMIN_SQL.replace("{from}", start.isoformat()).replace("{to}", NOW.isoformat())
    res = engine.run(sql, QueryScope(None, start, NOW), row_cap=10_000)
    return [dict(zip(res.columns, r, strict=True)) for r in res.rows]


_BUILT: list[list[dict[str, Any]]] = []


@pytest.fixture
def admin_rows(tmp_path: Path) -> list[dict[str, Any]]:
    """The admin query over the same records, built once per test process (by the first
    test that asks, inside its own tmp_path and fixtures) and handed to each test as its
    own deep copy. The tests below only read these rows."""
    if not _BUILT:
        _BUILT.append(_rows(tmp_path))
    return copy.deepcopy(_BUILT[0])


def test_cycles_are_provisioning_and_changes_are_apart(admin_rows: list[dict[str, Any]]) -> None:
    rows = admin_rows
    cycles = [r for r in rows if r["provisioning"]]
    changes = [r for r in rows if not r["provisioning"]]
    assert {r["service"] for r in cycles} == {"Example Directory Sync", "Example SCIM Connector"}
    assert [r["status"] for r in cycles].count("Failure") == 1
    assert {r["operation"] for r in changes} == {
        "add member to role", "update service principal", "update user", "delete user",
        "remove service principal credentials",
    }  # fmt: skip
    assert len(changes) == 6


def test_an_app_is_named_and_its_change_says_what_changed(admin_rows: list[dict[str, Any]]) -> None:
    rows = admin_rows
    hr = next(r for r in rows if r["app_id"] == HR_SP and not r["provisioning"])
    assert hr["actor"] == "Example HR Connector" and hr["app_id"] == HR_SP
    assert hr["operation"] == "update user" and hr["target"] == "grace@example.com"
    assert hr["changed"] == "Department, JobTitle" and hr["status"] == "Success"
    assert hr["events"] == 1 and len(hr["event_ids"]) == 1
    person = next(
        r for r in rows if r["operation"] == "update user" and r["actor_kind"] == "person"
    )
    assert person["changed"] == "MobilePhone" and person["actor_kind"] == "person"


def test_real_admin_changes_rank_above_routine(admin_rows: list[dict[str, Any]]) -> None:
    changes = [r for r in admin_rows if not r["provisioning"]]
    assert changes[0]["operation"] == "add member to role" and changes[0]["rank"] > 0
    routine = sorted(r["operation"] for r in changes if r["rank"] == 0)
    assert routine == ["update service principal", "update user", "update user"]
    areas = {r["operation"]: r["area"] for r in changes}
    assert areas["add member to role"] == "Roles and apps"
    assert areas["remove service principal credentials"] == "Credentials"
    assert areas["delete user"] == areas["update user"] == "Users"


def test_the_events_open_in_search(admin_rows: list[dict[str, Any]]) -> None:
    rows = admin_rows
    ids = rows[0]["event_ids"]
    sql = drill.events(f"list_contains({drill.lits([str(i) for i in ids])}, event_id)")
    assert "event_id" in sql


def test_deleted_users_unnamed_apps_and_containers_read_plainly(
    admin_rows: list[dict[str, Any]],
) -> None:
    rows = admin_rows
    gone = next(r for r in rows if r["operation"] == "delete user")
    assert gone["target"] == "j.doe@example.com" and gone["target_deleted"] is True
    assert gone["changed"] == "AccountEnabled"  # not "Included Updated Properties"
    cred = next(r for r in rows if r["operation"] == "remove service principal credentials")
    assert cred["actor"] == "33333333-3333-4333-8333-333333333333"
    assert cred["actor_kind"] == "app"


def test_one_change_from_both_feeds_is_one_row_marked_synced_from_ad(tmp_path: Path) -> None:
    """Owner, 2026-11-01: an "add user" by the directory sync service showed twice, once
    from Graph and once from the Management API, with no shared correlation id. Same
    operation, target, and second: one row with both events. Two real changes in one
    second from one feed stay two rows."""
    engine = make_lab(tmp_path)["app"].state.engine
    at = NOW - timedelta(hours=4)
    props = [{"displayName": "DirSyncEnabled"}, {"displayName": "OnPremisesObjectIdentifier"},
             {"displayName": "DisplayName"}]  # fmt: skip
    graph = _dir(
        at, "Add user", correlationId="aaaaaaaa-0000-4000-8000-000000000001",
        initiatedBy={"app": {"displayName": "Microsoft.Azure.SyncFabric",
                             "servicePrincipalId": SYNC_SP}},
        targetResources=[{"userPrincipalName": "new.hire@example.com", "type": "User",
                          "modifiedProperties": props}],
    )  # fmt: skip
    mgmt = _row(
        "m365_management_activity", "failed Entra logon", "m365_mgmt",
        CreationTime=_iso(at)[:-1], Operation="Add user.", ResultStatus="Success",
        UserId=f"ServicePrincipal_{SYNC_SP}", ObjectId="new.hire@example.com",
        Id="6b2f3a10-0000-4000-8000-0000000000bb",
        ModifiedProperties=[{"Name": "DirSyncEnabled"}, {"Name": "OnPremisesObjectIdentifier"},
                            {"Name": "DisplayName"}],
    )  # fmt: skip
    twice = [
        _dir(at, "Update user", correlationId=f"bbbbbbbb-0000-4000-8000-00000000000{i}",
             initiatedBy={"user": {"userPrincipalName": "admin@example.com"}},
             targetResources=[{"userPrincipalName": "erin@example.com", "type": "User",
                               "modifiedProperties": [{"displayName": "MobilePhone"}]}])
        for i in (1, 2)
    ]  # fmt: skip
    LakeWriter(engine._lake).write([graph, mgmt, *twice])
    start = NOW - timedelta(days=1)
    sql = ADMIN_SQL.replace("{from}", start.isoformat()).replace("{to}", NOW.isoformat())
    res = engine.run(sql, QueryScope(None, start, NOW), row_cap=10_000)
    rows = [dict(zip(res.columns, r, strict=True)) for r in res.rows]
    added = [r for r in rows if r["operation"] == "add user"]
    assert len(added) == 1
    (one,) = added
    assert one["events"] == 2 and one["target"] == "new.hire@example.com"
    assert one["synced"] is True
    assert one["changed"] == "DirSyncEnabled, DisplayName, OnPremisesObjectIdentifier"
    assert len([r for r in rows if r["operation"] == "update user"]) == 2
    assert not any(r["synced"] for r in rows if r["operation"] == "update user")
