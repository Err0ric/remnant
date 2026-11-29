"""ADR-0053 rows 1 and 6: Entra admin change wording, from either feed's record."""

import json
from typing import Any

import pytest

from app.search.admin_changes import EntraChange, entra_change, shown
from app.search.change_words import entra
from app.search.change_words.base import text_of


def _graph(op: str, *targets: dict[str, Any]) -> EntraChange:
    c = entra_change(json.dumps({"activityDisplayName": op, "targetResources": list(targets)}))
    assert c is not None
    return c


def _prop(name: str, old: Any, new: Any) -> dict[str, Any]:
    return {"displayName": name, "oldValue": old, "newValue": new}


USER = {"userPrincipalName": "alice@example.com", "type": "User"}
ROLE = {"displayName": "Global Administrator", "type": "Role"}


@pytest.mark.parametrize(
    ("raw", "out"),
    [
        ('"x"', "x"),  # one level of JSON quoting
        ('"\\"x\\""', '"x"'),  # only one level is taken off
        ('["x"]', "x"),  # a one-item list
        ('["x","y"]', '["x","y"]'),  # kept as written
        ('"[\\"x\\"]"', '["x"]'),
        ("plain text", "plain text"),
        ("True", "True"),
        ("[]", ""),
        ("null", ""),
        ('{"a": 1}', '{"a": 1}'),
        ("__import__('os')", "__import__('os')"),  # never evaluated
    ],
)
def test_values_lose_one_level_of_json_quoting(raw: str, out: str) -> None:
    assert shown(raw) == out
    assert shown(None) == ""


def test_both_record_shapes_read_alike() -> None:
    graph = _graph(
        "Add member to role.",
        {**USER, "modifiedProperties": [
            _prop("Role.DisplayName", None, '"Global Administrator"'),
            _prop("Included Updated Properties", None, '"Role.DisplayName"'),
        ]},
        ROLE,
    )  # fmt: skip
    mgmt = entra_change(json.dumps({
        "Operation": "Add member to role.", "Workload": "AzureActiveDirectory",
        "ObjectId": "alice@example.com",
        "ModifiedProperties": [
            {"Name": "Role.DisplayName", "OldValue": "", "NewValue": "Global Administrator"},
            {"Name": "Included Updated Properties", "OldValue": "", "NewValue": "Role.DisplayName"},
        ],
    }))  # fmt: skip
    assert mgmt is not None
    assert graph.operation == mgmt.operation == "Add member to role"
    # The container the Admin tab ignores is left out.
    assert graph.properties == mgmt.properties == [("Role.DisplayName", "", "Global Administrator")]
    assert graph.targets == [("alice@example.com", "User"), ("Global Administrator", "Role")]
    assert mgmt.targets == [("alice@example.com", None)]
    for c in (graph, mgmt):
        assert text_of(entra.sentence("role grant", c)) == (
            " gave alice@example.com the role Global Administrator"
        )


def test_other_records_are_not_read() -> None:
    assert entra_change('{"Operation": "Set-Mailbox", "Workload": "Exchange"}') is None
    assert entra_change("not json") is None
    assert entra_change("[1]") is None


def test_each_kind_has_its_sentence() -> None:
    role = _graph("Add member to role", USER, ROLE)
    grant = entra.sentence("role grant", role)
    assert [s.text for s in grant if s.value] == ["alice@example.com", "Global Administrator"]
    assert text_of(entra.sentence("role removal", role)) == (
        " removed the role Global Administrator from alice@example.com"
    )
    # The role named only by its property, as on a removal.
    gone = _graph("Remove member from role",
                  {**USER, "modifiedProperties": [_prop("Role.DisplayName", '"Reader"', None)]})  # fmt: skip
    assert text_of(entra.sentence("role removal", gone)) == (
        " removed the role Reader from alice@example.com"
    )
    policy = {"displayName": "Require MFA for admins", "type": "Policy"}
    for op, did in (("Add", "added"), ("Update", "changed"), ("Delete", "deleted")):
        c = _graph(f"{op} conditional access policy", policy)
        assert text_of(entra.sentence("conditional access", c)) == (
            f" {did} the Conditional Access policy Require MFA for admins"
        )
    app = {"displayName": "Lab Notes App", "type": "ServicePrincipal"}
    cred = _graph("Add service principal credentials", app)
    assert text_of(entra.sentence("credential", cred)) == (
        " added a credential to the app Lab Notes App"
    )
    upd = _graph("Update application", {"displayName": "Lab Notes App", "type": "Application"})
    assert text_of(entra.sentence("app", upd)) == " changed the app Lab Notes App"
    owner = _graph("Add owner to application", {**USER, "userPrincipalName": "bob@example.com"},
                   {"displayName": "Lab Notes App", "type": "Application"})  # fmt: skip
    assert text_of(entra.sentence("app", owner)) == (
        " added bob@example.com as an owner of Lab Notes App"
    )
    reset = _graph("Reset user password", {**USER, "userPrincipalName": "carol@example.com"})
    assert text_of(entra.sentence("password reset", reset)) == (
        " reset the password of carol@example.com"
    )
    dom = _graph("Update domain", {"displayName": "example.com", "type": "Other"})
    assert text_of(entra.sentence("domain", dom)) == " changed the domain example.com"
    # Names missing: words, never an empty value.
    empty = _graph("Add member to role")
    assert text_of(entra.sentence("role grant", empty)) == " gave a user the role a role"
    assert not [s for s in entra.sentence("role grant", empty) if s.value]


def test_purpose_where_it_is_clear() -> None:
    role = _graph("Add member to role", USER, ROLE)
    assert text_of(entra.purpose("role grant", role) or []) == (
        "Gives alice@example.com the permissions of Global Administrator"
    )
    assert entra.purpose("role grant", _graph("Add member to role", ROLE)) is None
    policy = {"displayName": "Require MFA for admins", "type": "Policy"}
    assert entra.purpose("conditional access", _graph("Update conditional access policy",
                                                      policy)) is not None  # fmt: skip
    assert entra.purpose("conditional access", _graph("Delete conditional access policy",
                                                      policy)) is None  # fmt: skip
    assert entra.purpose("password reset", _graph("Reset user password", USER)) is None
    assert text_of(entra.purpose("role removal", role) or []) == (
        "Takes the permissions of Global Administrator away from alice@example.com"
    )
    assert entra.purpose("role removal", _graph("Remove member from role", USER)) is None
    cred = _graph("Add service principal credentials",
                  {"displayName": "Lab Notes App", "type": "ServicePrincipal"})  # fmt: skip
    assert text_of(entra.purpose("credential", cred) or []) == (
        "Anyone holding the new credential can sign in as the app Lab Notes App"
    )
    assert entra.purpose("credential", _graph("Add service principal credentials")) is None


def test_added_changed_cleared_and_unchanged() -> None:
    c = _graph(
        "Update conditional access policy",
        {"displayName": "Require MFA for admins", "type": "Policy", "modifiedProperties": [
            _prop("State", '"disabled"', '"enabled"'),
            _prop("Role.DisplayName", None, '"Reader"'),
            _prop("ExcludeUsers", '["judy@example.com"]', "[]"),
            _prop("DisplayName", '"Same"', '"Same"'),
            _prop("SomeNewSettingName", None, '"on"'),
        ]},
    )  # fmt: skip
    assert entra.changes(c) == [
        ("changed", "State", "State", "disabled", "enabled"),
        ("added", "Role", "Role.DisplayName", None, "Reader"),
        ("cleared", "Exclude users", "ExcludeUsers", "judy@example.com", None),
        # An unknown property keeps its own name, in words.
        ("added", "Some new setting name", "SomeNewSettingName", None, "on"),
    ]


def test_a_deleted_users_renamed_upn_reads_as_the_upn() -> None:
    gone = "0123456789abcdef0123456789abcdefFrank@example.com"
    c = _graph("Reset user password", {"userPrincipalName": gone, "type": "User"})
    assert c.targets == [("frank@example.com", "User")]
    mgmt = entra_change(json.dumps({"Operation": "Reset user password.", "ObjectId": gone,
                                    "Workload": "AzureActiveDirectory"}))  # fmt: skip
    assert mgmt is not None and mgmt.targets == [("frank@example.com", None)]


def _policy(**x: Any) -> str:
    return json.dumps({"state": "enabled", "conditions": {"users": {"excludeUsers": []}}, **x})


def test_a_json_value_is_compared_setting_by_setting() -> None:
    old = _policy(grantControls={"builtInControls": ["mfa"]}, sessionControls={"a": 1},
                  rules=[{"n": "x"}])  # fmt: skip
    new = json.dumps({
        "state": "disabled",
        "conditions": {"users": {"excludeUsers": ["judy@example.com", "ivan@example.com"]}},
        "grantControls": {"builtInControls": ["mfa", "compliantDevice"]},
        "rules": [{"n": "y"}], "newKey": True,
    })  # fmt: skip
    c = _graph("Update conditional access policy", {"displayName": "P", "type": "Policy",
               "modifiedProperties": [_prop("ConditionalAccessPolicy", old, new)]})  # fmt: skip
    assert [(how, s, o, n) for how, s, _, o, n in entra.changes(c)] == [
        ("changed", "State", "enabled", "disabled"),
        ("added", "Conditions > Users > Exclude users", None,
         "judy@example.com, ivan@example.com"),
        ("changed", "Grant controls > Built in controls", "mfa", "mfa, compliantDevice"),
        ("removed", "Session controls > A", "1", None),
        ("changed", "Rules > 1 > N", "x", "y"),
        ("added", "New key", None, "true"),
    ]  # fmt: skip
    assert entra.changes(c)[0][2] == "ConditionalAccessPolicy.state"
    # An added policy: every setting is added; a deleted one: every setting removed.
    added = _graph("Add conditional access policy", {"modifiedProperties": [
        _prop("ConditionalAccessPolicy", None, json.dumps(_policy()))]})  # fmt: skip
    assert [x[0] for x in entra.changes(added)] == ["added"]  # an empty list adds nothing
    gone = _graph("Delete conditional access policy", {"modifiedProperties": [
        _prop("ConditionalAccessPolicy", json.dumps(_policy()), None)]})  # fmt: skip
    assert [x[:2] for x in entra.changes(gone)] == [("removed", "State")]


def test_the_rows_stop_at_the_cap() -> None:
    old = json.dumps({f"k{i}": "a" for i in range(60)})
    new = json.dumps({f"k{i}": "b" for i in range(60)})
    c = _graph("Update conditional access policy",
               {"modifiedProperties": [_prop("ConditionalAccessPolicy", old, new)]})  # fmt: skip
    rows = entra.changes(c)
    assert len(rows) == entra.MAX_ROWS + 1
    assert rows[-1][:2] == ("more", "and 10 more settings changed")


def test_a_value_nested_past_the_depth_limit_is_shown_as_written() -> None:
    """Second review of 690: about 1,000 levels of nesting must not raise."""
    from app.search.change_words.entra import _tree

    deep = "[" * 1000 + "]" * 1000
    tree = _tree(deep)
    assert tree is not None and len(tree) == 1
