"""ADR-0053 (D282): one admin change in plain English, from the caller's own sources, with
the object's earlier records folded, and one audit row per call."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.errors import QueryTimeoutError
from app.ingest.writer import LakeWriter
from app.search import admin_change_view as acv
from app.search.change_words.transport_rule import NOT_IN_LOGS, STRONG
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import make_lab

N = iter(range(1, 10_000))


def _op(
    name: str,
    when: str,
    obj: str = "",
    source: str = "m365_mgmt",
    org: str = "00000000-0000-4000-8000-0000000000aa",
    **params: str,
) -> Any:
    return _row(
        "m365_management_activity", "SharePoint file download", source, OrganizationId=org,
        Operation=name, Id=f"6b2f3a10-0000-4000-8000-{next(N):012d}", CreationTime=when,
        Workload="Exchange", UserId="dana@example.com", ObjectId=obj,
        Parameters=[{"Name": k, "Value": v} for k, v in params.items()],
    )  # fmt: skip


def _dp(name: str, old: str | None, new: str) -> dict[str, Any]:
    return {"displayName": name, "oldValue": old, "newValue": new}


def _policy(state: str, exclude: list[str]) -> str:
    """A Conditional Access policy as Entra writes it: one property holding the whole policy
    as JSON (review of 690; `scripts/demo/generate.py`)."""
    return json.dumps({
        "id": "ca-01", "displayName": "Require MFA for admins", "state": state,
        "conditions": {"users": {"includeUsers": ["All"], "excludeUsers": exclude}},
        "grantControls": {"operator": "OR", "builtInControls": ["mfa"]},
    })  # fmt: skip


CA = [("ConditionalAccessPolicy", _policy("disabled", []),
       _policy("enabled", ["judy@example.com"])),
      ("Included Updated Properties", None, '"ConditionalAccessPolicy"')]  # fmt: skip
SP_ID = "9c1a0000-0000-4000-8000-0000000000e1"
SPOOF = {"FromScope": "NotInOrganization", "SenderDomainIs": "example.com", "Quarantine": "True"}
NOT_SPOOF = {"FromScope": "NotInOrganization", "PrependSubject": "[ext]"}
ROWS: dict[str, Any] = {
    "new": _op("New-TransportRule", "2026-10-01T09:00:00", "Block outside spoofs",
               Name="Block outside spoofs", Priority="0", **SPOOF),
    "set": _op("Set-TransportRule", "2026-10-20T10:00:00", Identity="Block outside spoofs",
               ExceptIfFrom="ceo@example.com", Priority="2"),
    # The owner's case: a rule older than the lake, later given a From exception.
    "old": _op("Set-TransportRule", "2026-10-21T10:00:00", Identity="Outside claiming us",
               ExceptIfFrom="partner@example.net"),
    "p1": _op("Set-TransportRule", "2026-10-02T10:00:00", Identity="Tagged", Priority="1"),
    "p2": _op("Set-TransportRule", "2026-10-03T10:00:00", Identity="Tagged", Priority="2"),
    "p3": _op("Set-TransportRule", "2026-10-04T10:00:00", Identity="Tagged", Priority="3"),
    "markup": _op("Set-TransportRule", "2026-10-05T10:00:00", Identity="<img src=x onerror=1>",
                  Comments="<script>alert(1)</script>"),
    "mk": _op("New-TransportRule", "2026-10-06T10:00:00", Name="First name", Mode="Enforce"),
    "rename": _op("Set-TransportRule", "2026-10-07T10:00:00", Identity="First name",
                  Name="Second name"),
    "renamed": _op("Set-TransportRule", "2026-10-08T10:00:00", Identity="Second name",
                   Mode="Audit"),
    "spoof": _op("New-TenantAllowBlockListSpoofItems", "2026-10-09T10:00:00", Identity="Default",
                 SpoofedUser="ceo@example.com", Action="Allow"),
    "inbox": _op("New-InboxRule", "2026-10-10T10:00:00", Name="a", MoveToFolder="Junk Email"),
    # D281 counts any of its verbs on its nouns; a policy has no Enable cmdlet to word.
    "unknown": _op("Enable-AntiPhishPolicy", "2026-10-11T10:00:00", Identity="Strict",
                   EnableSpoofIntelligence="False"),
    "role": _row("m365_directory_audit", "role assignment by a user", "m365_graph",
                 activityDateTime="2026-10-11T10:00:30Z"),
    # Readable only by a viewer of the second source.
    "hidden_new": _op("New-TransportRule", "2026-10-12T10:00:00", "Split", Name="Split",
                      source="m365_mgmt_b", **SPOOF),
    "split": _op("Set-TransportRule", "2026-10-13T10:00:00", Identity="Split", Priority="4"),
    # Review of 684: a rule renamed onto the name of a removed rule is another object.
    "r_old": _op("New-TransportRule", "2026-10-14T10:00:00", Name="Reused", **SPOOF),
    "r_v2": _op("New-TransportRule", "2026-10-14T11:00:00", Name="Reused v2", **SPOOF),
    "r_rm": _op("Remove-TransportRule", "2026-10-14T12:00:00", Identity="Reused"),
    "r_ren": _op("Set-TransportRule", "2026-10-14T13:00:00", Identity="Reused v2",
                 Name="Reused"),
    "r_exc": _op("Set-TransportRule", "2026-10-14T14:00:00", Identity="Reused",
                 ExceptIfFrom="ceo@example.com"),
    # Four renames, the most followed back: the creation record is still read.
    "c0": _op("New-TransportRule", "2026-10-15T10:00:00", Name="C0", Mode="Enforce"),
    **{f"c{i}": _op("Set-TransportRule", f"2026-10-15T1{i}:00:00", Identity=f"C{i - 1}",
                    Name=f"C{i}") for i in range(1, 5)},
    "c_end": _op("Set-TransportRule", "2026-10-15T16:00:00", Identity="C4", Mode="Audit"),
    # Second review of 684: (a) two rules renamed onto one name at different times.
    "a_draft": _op("New-TransportRule", "2026-10-16T09:00:00", Name="Z draft", **SPOOF),
    "a_tag": _op("New-TransportRule", "2026-10-16T10:00:00", Name="Z tagger", **NOT_SPOOF),
    "a_tag_ren": _op("Set-TransportRule", "2026-10-16T11:00:00", Identity="Z tagger",
                     Name="Z block"),
    "a_rm": _op("Remove-TransportRule", "2026-10-16T12:00:00", Identity="Z block"),
    "a_ren": _op("Set-TransportRule", "2026-10-16T13:00:00", Identity="Z draft",
                 Name="Z block"),
    "a_exc": _op("Set-TransportRule", "2026-10-16T14:00:00", Identity="Z block",
                 ExceptIfFrom="ceo@example.com"),
    # (b) a later rule renamed onto a name this rule had before its own rename.
    "b_new": _op("New-TransportRule", "2026-10-17T09:00:00", Name="Z old", **SPOOF),
    "b_ren": _op("Set-TransportRule", "2026-10-17T10:00:00", Identity="Z old",
                 Name="Z newer"),
    "b_other": _op("New-TransportRule", "2026-10-17T11:00:00", Name="Z other", **NOT_SPOOF),
    "b_other_ren": _op("Set-TransportRule", "2026-10-17T12:00:00", Identity="Z other",
                       Name="Z old"),
    "b_exc": _op("Set-TransportRule", "2026-10-17T13:00:00", Identity="Z newer",
                 ExceptIfFrom="ceo@example.com"),
    # Third review of 684: a rename away ends a name's window.
    "q_new": _op("New-TransportRule", "2026-10-18T09:00:00", Name="Q rule", **NOT_SPOOF),
    "q_away": _op("Set-TransportRule", "2026-10-18T10:00:00", Identity="Q rule",
                  Name="Q archived"),
    "q_new2": _op("New-TransportRule", "2026-10-18T11:00:00", Name="Q rule", **SPOOF),
    "q_exc": _op("Set-TransportRule", "2026-10-18T12:00:00", Identity="Q rule",
                 ExceptIfFrom="ceo@example.com"),
    # Two tenants each with a rule of one name.
    "t_other": _op("New-TransportRule", "2026-10-19T09:00:00", Name="T block",
                   org="00000000-0000-4000-8000-0000000000bb", **NOT_SPOOF),
    "t_new": _op("New-TransportRule", "2026-10-19T08:00:00", Name="T block", **SPOOF),
    "t_exc": _op("Set-TransportRule", "2026-10-19T10:00:00", Identity="T block",
                 ExceptIfFrom="ceo@example.com"),
    # Fourth review of 684: within one second the Set was stored before the New.
    "s_exc": _op("Set-TransportRule", "2026-10-20T09:00:00", Identity="S rule",
                 ExceptIfFrom="ceo@example.com"),
    "s_new": _op("New-TransportRule", "2026-10-20T09:00:00", Name="S rule", **SPOOF),
    "s_later": _op("Set-TransportRule", "2026-10-20T10:00:00", Identity="S rule", Priority="3"),
    # Five renames, one past the limit, onto a name an earlier, removed rule had.
    "m1_old": _op("New-TransportRule", "2026-10-21T08:00:00", Name="M1", **NOT_SPOOF),
    "m1_rm": _op("Remove-TransportRule", "2026-10-21T08:30:00", Identity="M1"),
    # Review of 686: a rule older than the lake, removed.
    "lone_rm": _op("Remove-TransportRule", "2026-10-22T08:00:00", Identity="Lone rule"),
    "m0": _op("New-TransportRule", "2026-10-21T09:00:00", Name="M0", **SPOOF),
    **{f"m_ren{i}": _op("Set-TransportRule", f"2026-10-21T1{i}:00:00", Identity=f"M{i - 1}",
                        Name=f"M{i}") for i in range(1, 6)},
    "m_exc": _op("Set-TransportRule", "2026-10-21T17:00:00", Identity="M5",
                 ExceptIfFrom="ceo@example.com"),
    # PR 3 of ADR-0053: the other Exchange families. A rule named like its policy is another
    # object.
    "ap_new": _op("New-AntiPhishPolicy", "2026-10-23T09:00:00", Name="Strict guard",
                  EnableSpoofIntelligence="True", PhishThresholdLevel="2"),
    "ap_rule": _op("New-AntiPhishRule", "2026-10-23T09:30:00", Name="Strict guard",
                   AntiPhishPolicy="Strict guard", SentTo="bob@example.com"),
    "ap_set": _op("Set-AntiPhishPolicy", "2026-10-23T10:00:00", Identity="Strict guard",
                  EnableSpoofIntelligence="False"),
    "dkim_new": _op("New-DkimSigningConfig", "2026-10-24T09:00:00", "example.com",
                    DomainName="example.com", Enabled="True"),
    "dkim_rot": _op("Rotate-DkimSigningConfig", "2026-10-24T10:00:00", "example.com",
                    Identity="example.com", KeySize="2048"),
    "perm_add": _op("Add-MailboxPermission", "2026-10-25T09:00:00", Identity="carol@example.com",
                    User="bob@example.com", AccessRights="FullAccess"),
    "perm_rm": _op("Remove-MailboxPermission", "2026-10-25T10:00:00",
                   Identity="carol@example.com", User="bob@example.com", AccessRights="FullAccess"),
    "fw_set": _op("Set-Mailbox", "2026-10-26T09:00:00", Identity="erin@example.com",
                  ForwardingSmtpAddress="smtp:mallory@example.net"),
    "fw_clear": _op("Set-Mailbox", "2026-10-26T10:00:00", Identity="erin@example.com",
                    ForwardingSmtpAddress=""),
    # Build PR 3b of ADR-0053: Entra changes, from either feed, worded from the record alone.
    "e_role": _row("m365_directory_audit", "role assignment by a user", "m365_graph",
                   activityDateTime="2026-10-27T09:00:00Z", targetResources=[
                       {"userPrincipalName": "alice@example.com", "type": "User",
                        "modifiedProperties": [_dp("Role.DisplayName", None,
                                                   '"Global Administrator"')]},
                       {"displayName": "Global Administrator", "type": "Role"}]),
    "e_ca": _row("m365_directory_audit", "conditional access policy deleted", "m365_graph",
                 activityDisplayName="Update conditional access policy",
                 activityDateTime="2026-10-27T10:00:00Z", targetResources=[
                     {"displayName": "Require MFA for admins", "type": "Policy",
                      "modifiedProperties": [_dp(n, o, x) for n, o, x in CA]}]),
    "e_ca_mgmt": _row("m365_management_activity",
                      "the same blocked consent from the Management API", "m365_mgmt",
                      Operation="Update conditional access policy.", ResultStatus="Success",
                      CreationTime="2026-10-27T10:00:01", UserId="carol@example.com",
                      Id="6b2f3a10-0000-4000-8000-00000000e001",
                      InterSystemsId="7f1c2e4a-0000-4000-8000-00000000e001",
                      ObjectId="Require MFA for admins", ModifiedProperties=[
                          {"Name": n, "OldValue": o or "", "NewValue": x} for n, o, x in CA]),
    # Review of 690: a Management API change by an app names the app, as the Admin tab does,
    # from a directory audit the app started; one with no such audit keeps its id.
    "e_sp_graph": _row("m365_directory_audit", "change by an app", "m365_graph",
                       activityDateTime="2026-10-27T11:00:00Z", initiatedBy={"app": {
                           "displayName": "Lab Sync", "servicePrincipalId": SP_ID.upper()}}),
    **{k: _row("m365_management_activity", "the same blocked consent from the Management API",
               "m365_mgmt", Operation="Update application.", ResultStatus="Success",
               CreationTime="2026-10-27T12:00:00", UserId=f"ServicePrincipal_{sp}",
               Id=f"6b2f3a10-0000-4000-8000-00000000e00{i}", ObjectId="Lab Notes App",
               InterSystemsId=f"7f1c2e4a-0000-4000-8000-00000000e00{i}", ModifiedProperties=[])
       for i, (k, sp) in enumerate([("e_sp", SP_ID),
                                    ("e_sp_none", "9c1a0000-0000-4000-8000-0000000000e9")], 2)},
}  # fmt: skip


@pytest.fixture(scope="module")
def lab(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    tmp: Path = tmp_path_factory.mktemp("admin_change_view")
    lab = make_lab(tmp)
    LakeWriter(lab["app"].state.engine._lake).write(list(ROWS.values()))
    lab["app"].state.identities.set_domains(["example.com"], "admin")
    return lab


def _get(lab: dict[str, Any], name: str, who: str = "admin", **query: Any) -> Any:
    row = ROWS[name]
    at = row["time"].isoformat()
    return lab[who].get(f"/api/events/{row['event_id']}/admin-change", params={"at": at, **query})


def _text(segs: list[dict[str, Any]]) -> str:
    return "".join(s["text"] for s in segs)


def test_a_new_then_set_history_folds_to_what_this_change_did(lab: dict[str, Any]) -> None:
    res = _get(lab, "set")
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["kind"], body["family"], body["cmdlet"]) == (
        "mail security", "transport rule", "Set-TransportRule"
    )  # fmt: skip
    assert _text(body["sentence"]).startswith(
        "dana@example.com changed the transport rule Block outside spoofs at 2026-10-20"
    )
    assert [s["text"] for s in body["sentence"] if s["value"]] == [
        "dana@example.com", "Block outside spoofs"
    ]  # fmt: skip
    changes = {c["name"]: (c["change"], c["old"], c["new"]) for c in body["changes"]}
    assert changes == {"ExceptIfFrom": ("added", None, "ceo@example.com"),
                       "Priority": ("changed", "0", "2")}  # fmt: skip
    assert body["history"]["complete"] and body["history"]["read"] == 1
    assert _text(body["history"]["note"]).startswith("Compared with every change since this rule")
    assert _text(body["purpose"]) == (
        "Quarantines mail from outside the organization claiming to be from example.com,"
        " except mail from ceo@example.com"
    )
    (w,) = body["warnings"]
    assert (w["code"], w["reason"], w["attack"]) == ("from_exception", STRONG, ["T1656", "T1566"])
    names = {s["name"] for s in body["settings"]}
    assert {"Name", "FromScope", "Quarantine", "ExceptIfFrom", "Priority"} <= names


def test_a_rule_older_than_the_lake_still_warns_on_its_from_exception(
    lab: dict[str, Any],
) -> None:
    body = _get(lab, "old").json()
    assert [(c["change"], c["name"]) for c in body["changes"]] == [("set", "ExceptIfFrom")]
    h = body["history"]
    assert (h["complete"], h["read"], h["cut"]) == (False, 0, False)
    assert _text(h["note"]).startswith("No earlier change to this rule in the days searched (")
    assert h["since"].startswith("2025-09-16")  # 400 days back
    assert body["purpose"] is None
    (w,) = body["warnings"]
    assert w["code"] == "from_exception" and w["reason"].endswith(NOT_IN_LOGS)


def test_a_cut_read_says_how_many_changes_were_read(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acv, "MAX_RECORDS", 2)
    body = _get(lab, "p3").json()
    h = body["history"]
    assert (h["complete"], h["read"], h["cut"]) == (False, 1, True)
    assert _text(h["note"]).startswith("Only the last 2 changes were read. Settings from ")
    assert "No earlier change" not in _text(h["note"])
    assert [(c["change"], c["old"], c["new"]) for c in body["changes"]] == [("changed", "2", "3")]


def test_values_holding_markup_come_back_whole_as_values(lab: dict[str, Any]) -> None:
    body = _get(lab, "markup").json()
    assert {"text": "<img src=x onerror=1>", "value": True, "time": False} in body["sentence"]
    assert not any("<" in s["text"] for s in body["sentence"] if not s["value"])
    (c,) = body["changes"]
    assert c["new"] == "<script>alert(1)</script>"


def test_a_rename_carries_the_history_to_the_new_name(lab: dict[str, Any]) -> None:
    body = _get(lab, "renamed").json()
    assert body["history"]["complete"] and body["history"]["read"] == 2
    assert [(c["change"], c["old"], c["new"]) for c in body["changes"]] == [
        ("changed", "Enforce", "Audit")
    ]


def test_a_spoof_allow_is_described_from_the_event_alone(lab: dict[str, Any]) -> None:
    body = _get(lab, "spoof").json()
    assert body["history"] is None and body["family"] == "Tenant Allow/Block List"
    assert _text(body["sentence"]).startswith(
        "dana@example.com added entries to the spoofed senders of the Tenant Allow/Block List at "
    )
    assert _text(body["purpose"]) == "Allows mail that spoofs ceo@example.com"
    assert [w["code"] for w in body["warnings"]] == ["spoof_allow"]
    assert {c["change"] for c in body["changes"]} == {"added"}


def test_an_unknown_cmdlet_reads_as_ran_with_its_parameters(lab: dict[str, Any]) -> None:
    body = _get(lab, "unknown").json()
    assert body["family"] is None and body["history"] is None and body["changes"] == []
    assert _text(body["sentence"]).startswith(
        "dana@example.com ran Enable-AntiPhishPolicy on Strict at "
    )
    assert body["parameters"] == [
        {"name": "Identity", "value": "Strict"},
        {"name": "EnableSpoofIntelligence", "value": "False"},
    ]


def test_a_group_shows_its_graph_record(lab: dict[str, Any]) -> None:
    body = _get(lab, "unknown", ids=[ROWS["unknown"]["event_id"], ROWS["role"]["event_id"]]).json()
    assert (body["event_id"], body["kind"]) == (ROWS["role"]["event_id"], "role grant")


def test_not_an_admin_change_and_not_readable_are_404(lab: dict[str, Any]) -> None:
    assert _get(lab, "inbox").status_code == 404
    # ana reads only the Linux source: the event is not found and nothing is looked up.
    assert _get(lab, "set", "ana").status_code == 404


def test_the_lookup_reads_only_the_callers_sources(lab: dict[str, Any]) -> None:
    engine = lab["app"].state.engine
    row = ROWS["split"]
    both = acv.admin_change_view(
        engine, ["m365_mgmt", "m365_mgmt_b"], row["event_id"], row["time"], [], ["example.com"]
    )
    assert both.history is not None and both.history.complete and both.history.read == 1
    one = acv.admin_change_view(engine, ["m365_mgmt"], row["event_id"], row["time"], [], [])
    assert one.history is not None and not one.history.complete and one.history.read == 0
    assert one.purpose is None  # the hidden record's conditions are not shown


def test_each_call_writes_one_audit_row(lab: dict[str, Any]) -> None:
    def count() -> int:
        with sqlite3.connect(lab["db"]) as db:
            q = "SELECT count(*) FROM audit_log WHERE action = 'search.admin_change'"
            return int(db.execute(q).fetchone()[0])

    before = count()
    assert _get(lab, "set").status_code == 200
    assert count() == before + 1
    with sqlite3.connect(lab["db"]) as db:
        (detail,) = db.execute(
            "SELECT detail FROM audit_log WHERE action = 'search.admin_change'"
            " ORDER BY audit_id DESC LIMIT 1"
        ).fetchone()
    assert ROWS["set"]["event_id"] in detail and json.loads(detail)["earlier"] == 1


def test_too_many_ids_is_refused(lab: dict[str, Any]) -> None:
    ids = [f"id{i}" for i in range(acv.MAX_IDS + 1)]
    assert _get(lab, "set", ids=ids).status_code == 400


def test_a_rename_onto_a_removed_rules_name_starts_from_the_rename(lab: dict[str, Any]) -> None:
    """Review of 684: the removed rule's records are not this rule's; the renamed rule's
    whole history shows it blocks spoofs, so its new From exception warns strongly."""
    body = _get(lab, "r_exc").json()
    assert body["history"]["complete"]
    (w,) = body["warnings"]
    assert w["code"] == "from_exception" and w["reason"] == STRONG
    assert body["purpose"] is not None


def test_four_renames_are_followed_back_to_the_creation(lab: dict[str, Any]) -> None:
    body = _get(lab, "c_end").json()
    assert body["history"]["complete"] and not body["history"]["cut"]
    assert [(c["change"], c["old"], c["new"]) for c in body["changes"]] == [
        ("changed", "Enforce", "Audit")
    ]


def test_a_lookup_that_hits_its_time_limit_says_so(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = lab["app"].state.engine
    run = engine.run

    def slow(sql: str, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") == "admin_change.history":
            raise QueryTimeoutError("query timed out")
        return run(sql, *args, **kwargs)

    monkeypatch.setattr(engine, "run", slow)
    h = _get(lab, "set").json()["history"]
    assert (h["complete"], h["cut"]) == (False, True)
    assert _text(h["note"]).startswith("The search for earlier changes stopped at its time limit.")
    assert "No earlier change" not in _text(h["note"])


def test_the_fold_removes_enables_and_disables() -> None:
    def rec(verb: str, **params: str) -> acv.Record:
        return acv.Record("e", datetime(2026, 10, 1, tzinfo=UTC), "a", f"{verb}-TransportRule",
                          verb, "transportrule", "r", list(params.items()))  # fmt: skip

    before, after, complete = acv._fold([rec("new", Name="r", Mode="Enforce"), rec("disable")])
    assert complete and after["enabled"] == ("Enabled", "False") and "enabled" not in before
    _, after, complete = acv._fold([rec("new", Name="r"), rec("disable"), rec("enable")])
    assert after["enabled"] == ("Enabled", "True") and complete
    _, after, complete = acv._fold([rec("new", Name="r", Mode="Enforce"), rec("remove")])
    assert after == {} and not complete
    _, after, complete = acv._fold([rec("new", Name="r"), rec("remove"), rec("set", Mode="Audit")])
    assert not complete and after == {"mode": ("Mode", "Audit")}


@pytest.mark.parametrize("name", ["a_exc", "b_exc", "q_exc", "t_exc"])
def test_only_this_rules_own_names_are_followed(lab: dict[str, Any], name: str) -> None:
    """Second review of 684: another rule renamed onto one of this rule's names, before or
    after, is another object; this spoof-blocking rule's From exception warns strongly."""
    body = _get(lab, name).json()
    assert body["history"]["complete"]
    (w,) = body["warnings"]
    assert w["code"] == "from_exception" and w["reason"] == STRONG
    assert "[ext]" not in json.dumps(body["settings"])


def test_the_time_limit_covers_every_pass_together(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = lab["app"].state.engine
    run, given = engine.run, []

    def spy(sql: str, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") == "admin_change.history":
            given.append(kwargs["timeout_s"])
        return run(sql, *args, **kwargs)

    monkeypatch.setattr(engine, "run", spy)
    _get(lab, "c_end")
    assert len(given) > 1 and all(t <= acv.TIMEOUT_S for t in given)
    assert given == sorted(given, reverse=True)


def test_a_new_comes_first_within_its_second(lab: dict[str, Any]) -> None:
    """Fourth review of 684: CreationTime is whole seconds; storage order is not run order."""
    body = _get(lab, "s_later").json()
    assert body["history"]["complete"]
    assert "ExceptIfFrom" in [x["name"] for x in body["settings"]]
    (w,) = body["warnings"]
    assert w["code"] == "from_exception" and w["reason"] == STRONG


def test_past_the_rename_limit_an_earlier_rule_of_the_oldest_name_is_not_read(
    lab: dict[str, Any],
) -> None:
    body = _get(lab, "m_exc").json()
    assert not body["history"]["complete"]
    assert "[ext]" not in json.dumps(body)
    (w,) = body["warnings"]
    assert w["code"] == "from_exception" and w["reason"].endswith(NOT_IN_LOGS)


def test_a_removal_with_no_earlier_record_promises_no_settings(lab: dict[str, Any]) -> None:
    body = _get(lab, "lone_rm").json()
    note = _text(body["history"]["note"])
    assert note.startswith("No earlier change to this rule") and note.endswith(").")
    assert "Its settings" not in note and body["settings"] == [] and body["changes"] == []


def test_an_anti_phishing_policy_folds_apart_from_its_rule(lab: dict[str, Any]) -> None:
    body = _get(lab, "ap_set").json()
    assert body["family"] == "anti-phishing policy"
    assert _text(body["sentence"]).startswith(
        "dana@example.com changed the anti-phishing policy Strict guard at "
    )
    assert body["history"]["complete"] and body["history"]["read"] == 1
    assert [(c["change"], c["setting"], c["old"], c["new"]) for c in body["changes"]] == [
        ("changed", "Spoof intelligence", "True", "False")
    ]
    assert _text(body["purpose"]) == (
        "Checks mail for phishing: spoof intelligence off, phishing threshold 2"
    )
    assert body["warnings"] == []


def test_a_dkim_key_rotation_shows_its_new_key_size(lab: dict[str, Any]) -> None:
    """Review of 688: Rotate-DkimSigningConfig -KeySize 2048 is how a key grows."""
    body = _get(lab, "dkim_rot").json()
    assert body["family"] == "DKIM signing"
    assert [(c["name"], c["new"]) for c in body["changes"]] == [("KeySize", "2048")]
    assert _text(body["sentence"]).startswith(
        "dana@example.com rotated the key of the DKIM signing for example.com at "
    )
    assert body["history"]["complete"] and body["history"]["read"] == 1
    assert _text(body["purpose"]) == "Signs mail with DKIM for example.com, with a key of 2048 bits"


def test_a_mailbox_permission_reads_as_given_and_removed(lab: dict[str, Any]) -> None:
    add, rm = _get(lab, "perm_add").json(), _get(lab, "perm_rm").json()
    assert (add["kind"], add["family"], add["history"]) == (
        "mail security", "mailbox permission", None
    )  # fmt: skip
    assert _text(add["sentence"]).startswith(
        "dana@example.com gave bob@example.com FullAccess on mailbox carol@example.com at "
    )
    assert _text(rm["sentence"]).startswith(
        "dana@example.com removed FullAccess for bob@example.com on mailbox carol@example.com at "
    )
    assert {c["change"] for c in add["changes"]} == {"added"}
    assert {c["change"] for c in rm["changes"]} == {"removed"}
    assert _text(rm["purpose"]) == (
        "bob@example.com can no longer open the mailbox and read all its mail"
    )


def test_mailbox_forwarding_set_then_cleared(lab: dict[str, Any]) -> None:
    first = _get(lab, "fw_set").json()
    assert first["family"] == "mailbox forwarding"
    assert [(c["change"], c["new"]) for c in first["changes"]] == [
        ("set", "smtp:mallory@example.net")
    ]
    body = _get(lab, "fw_clear").json()
    assert _text(body["sentence"]).startswith(
        "dana@example.com changed the mailbox erin@example.com at "
    )
    assert [(c["change"], c["old"], c["new"]) for c in body["changes"]] == [
        ("cleared", "smtp:mallory@example.net", "")
    ]
    assert _text(body["purpose"]) == "Does not forward mail"


def test_an_entra_role_grant_reads_as_given(lab: dict[str, Any]) -> None:
    body = _get(lab, "e_role").json()
    assert (body["family"], body["kind"], body["history"]) == ("Entra", "role grant", None)
    assert _text(body["sentence"]).startswith(
        "admin@example.com gave alice@example.com the role Global Administrator at "
    )
    assert _text(body["purpose"]) == (
        "Gives alice@example.com the permissions of Global Administrator"
    )
    assert body["changes"] == [{"change": "added", "setting": "Role", "name": "Role.DisplayName",
                                "old": None, "new": "Global Administrator"}]  # fmt: skip
    assert body["warnings"] == [] and body["parameters"] == []


def _ca(body: dict[str, Any]) -> list[tuple[str, str, str | None, str | None]]:
    return [(c["change"], c["setting"], c["old"], c["new"]) for c in body["changes"]]


def test_a_conditional_access_update_lists_its_old_and_new_values(lab: dict[str, Any]) -> None:
    body = _get(lab, "e_ca").json()
    assert _text(body["sentence"]).startswith(
        "carol@example.com changed the Conditional Access policy Require MFA for admins at "
    )
    # The container the Admin tab ignores is left out.
    # One property holding the whole policy, compared setting by setting.
    assert _ca(body) == [("changed", "State", "disabled", "enabled"),
                         ("added", "Conditions > Users > Exclude users", None,
                          "judy@example.com")]  # fmt: skip
    # The Management API copy of the same change reads the same.
    mgmt = _get(lab, "e_ca_mgmt").json()
    assert mgmt["event_id"] == ROWS["e_ca_mgmt"]["event_id"] and mgmt["family"] == "Entra"
    assert _text(mgmt["sentence"]).split(" at ")[0] == _text(body["sentence"]).split(" at ")[0]
    assert _ca(mgmt) == _ca(body) and mgmt["purpose"] == body["purpose"]


def test_a_grouped_entra_change_shows_its_graph_record(lab: dict[str, Any]) -> None:
    ids = [ROWS["e_ca_mgmt"]["event_id"], ROWS["e_ca"]["event_id"]]
    body = _get(lab, "e_ca_mgmt", ids=ids).json()
    assert body["event_id"] == ROWS["e_ca"]["event_id"] and body["family"] == "Entra"


def test_an_app_id_actor_is_named_as_the_app(lab: dict[str, Any]) -> None:
    body = _get(lab, "e_sp").json()
    assert body["actor"] == "Lab Sync"
    assert _text(body["sentence"]).startswith("Lab Sync changed the app Lab Notes App at ")
    unnamed = _get(lab, "e_sp_none").json()
    assert unnamed["actor"] == "ServicePrincipal_9c1a0000-0000-4000-8000-0000000000e9"


def test_an_app_name_lookup_that_times_out_keeps_the_id(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Second review of 690: the view stays a view, with the id as the actor."""
    engine = lab["app"].state.engine
    run = engine.run

    def slow(sql: str, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") == "admin_change.app":
            raise QueryTimeoutError("query timed out")
        return run(sql, *args, **kwargs)

    monkeypatch.setattr(engine, "run", slow)
    res = _get(lab, "e_sp")
    assert res.status_code == 200 and res.json()["actor"].startswith("ServicePrincipal_")
