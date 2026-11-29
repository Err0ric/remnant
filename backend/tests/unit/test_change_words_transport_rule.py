"""ADR-0053 rows 6 and 9: transport rule wording, purpose, and warnings (a) to (c)."""

from app.search.change_words.base import Facts, Settings, text_of
from app.search.change_words.transport_rule import RULE

DOMAINS = ["example.com"]
SPOOF_BLOCK = {
    "Name": "Block outside spoofs",
    "FromScope": "NotInOrganization",
    "SenderDomainIs": "example.com",
    "Quarantine": "True",
}


def _s(**params: str) -> Settings:
    return {k.lower(): (k, v) for k, v in params.items()}


def _facts(
    params: dict[str, str], complete: bool = True, domains: list[str] | None = None
) -> Facts:
    return Facts(
        _s(**params), "transportrule", "set", complete, DOMAINS if domains is None else domains
    )


def _codes(f: Facts) -> list[str]:
    return [w.code for w in RULE.describe(f)[1]]


def test_the_table_phrases_conditions_exceptions_and_actions() -> None:
    p = RULE.phrases
    assert p["fromscope"] == "Applies when the sender is"
    assert p["exceptiffromscope"] == "Except when the sender is"
    assert p["exceptifsenderdomainis"] == "Except when the sender's domain is"
    assert p["exceptifheadercontainsmessageheader"].startswith("Except when")
    conditions = (
        "From", "FromScope", "FromAddressContainsWords", "FromAddressMatchesPatterns",
        "SenderDomainIs", "SentToScope", "HeaderContainsMessageHeader", "HeaderContainsWords",
        "HeaderMatchesMessageHeader", "HeaderMatchesPatterns", "SubjectContainsWords",
        "SubjectOrBodyContainsWords", "SubjectOrBodyMatchesPatterns",
    )  # fmt: skip
    for name in conditions:
        assert p[name.lower()].startswith("Applies when"), name
        assert p[f"exceptif{name.lower()}"].startswith("Except when"), name
    for name in (
        "Quarantine", "DeleteMessage", "RejectMessageReasonText",
        "RejectMessageEnhancedStatusCode", "RedirectMessageTo", "SetSCL", "PrependSubject",
        "ApplyHtmlDisclaimerText", "Mode", "Priority", "Enabled", "Name", "Comments",
        "StopRuleProcessing",
    ):  # fmt: skip
        assert name.lower() in p, name


def test_purpose_in_one_line_with_values_apart() -> None:
    purpose, _ = RULE.describe(_facts(SPOOF_BLOCK))
    assert purpose is not None
    assert text_of(purpose) == (
        "Quarantines mail from outside the organization claiming to be from example.com"
    )
    assert [s.text for s in purpose if s.value] == ["example.com"]
    purpose, _ = RULE.describe(_facts({**SPOOF_BLOCK, "ExceptIfFrom": "ceo@example.com"}))
    assert purpose is not None and text_of(purpose).endswith(", except mail from ceo@example.com")
    purpose, _ = RULE.describe(
        _facts({"PrependSubject": "[External]", "FromScope": "NotInOrganization"})
    )
    assert purpose is not None
    assert (
        text_of(purpose) == "Adds [External] to the subject of mail from outside the organization"
    )
    # Nothing known about what the rule acts on or does: no purpose line.
    assert RULE.describe(_facts({"ExceptIfFrom": "a@example.net"}, complete=False))[0] is None


def test_a_from_exception_on_a_spoof_blocking_rule_warns_strongly() -> None:
    _, warns = RULE.describe(_facts({**SPOOF_BLOCK, "ExceptIfFrom": "ceo@example.com"}))
    (w,) = warns
    assert w.code == "from_exception" and w.attack == ("T1656", "T1566")
    assert w.reason == (
        "The From address can be faked, so a spoofed message can use it to get past this rule"
    )


def test_a_from_exception_on_a_rule_older_than_the_lake_warns_with_what_is_known() -> None:
    (w,) = RULE.describe(_facts({"ExceptIfFrom": "partner@example.net"}, complete=False))[1]
    assert w.code == "from_exception"
    assert w.reason.startswith("If this rule blocks outside mail claiming to be from your domains")
    assert "This rule's conditions are not in the logs; check them in Exchange." in w.reason
    assert "Identities" not in w.reason


def test_a_from_exception_without_organization_domains_says_to_set_them() -> None:
    for name in ("ExceptIfFrom", "ExceptIfFromAddressContainsWords",
                 "ExceptIfFromAddressMatchesPatterns", "ExceptIfSenderDomainIs"):  # fmt: skip
        (w,) = RULE.describe(_facts({**SPOOF_BLOCK, name: "x@example.com"}, domains=[]))[1]
        assert w.code == "from_exception"
        assert w.reason.endswith("Set your organization domains in Identities to check this rule.")
        assert "not in the logs" not in w.reason
        assert w.action == "identities"  # the view links to the page (UI gate of 686)
    (w,) = RULE.describe(_facts({**SPOOF_BLOCK, "ExceptIfFrom": "x@example.com"}, complete=False))[
        1
    ]
    assert w.action is None  # domains set: nothing to do there


def test_a_full_history_that_is_not_spoof_blocking_leaves_the_from_warning_out() -> None:
    inside = {**SPOOF_BLOCK, "FromScope": "InOrganization", "ExceptIfFrom": "a@example.com"}
    assert _codes(_facts(inside)) == []
    other_domain = {**SPOOF_BLOCK, "SenderDomainIs": "example.net", "ExceptIfFrom": "a@example.com"}
    assert _codes(_facts(other_domain)) == []
    tags_only = {**SPOOF_BLOCK, "Quarantine": "False", "PrependSubject": "[x]", "ExceptIfFrom": "a"}
    assert _codes(_facts(tags_only)) == []
    # A domain that only ends like ours is not ours.
    # Reserved names only (allowlist): our domain "corp.example" against "badcorp.example".
    near = {**SPOOF_BLOCK, "SenderDomainIs": "badcorp.example", "ExceptIfFrom": "a@corp.example"}
    assert _codes(_facts(near, domains=["corp.example"])) == []


def test_subject_and_body_exceptions_warn() -> None:
    for name in ("ExceptIfSubjectContainsWords", "ExceptIfSubjectOrBodyContainsWords",
                 "ExceptIfSubjectOrBodyMatchesPatterns"):  # fmt: skip
        (w,) = RULE.describe(_facts({**SPOOF_BLOCK, name: "[approved]"}))[1]
        assert (w.code, w.reason, w.attack) == (
            "text_exception",
            "Anyone can put this text in a message",
            ("T1566",),
        )
    assert _codes(_facts({**SPOOF_BLOCK, "SubjectContainsWords": "invoice"})) == []


def test_header_exceptions_warn_only_on_headers_the_sender_writes() -> None:
    for name in ("ExceptIfHeaderContainsMessageHeader", "ExceptIfHeaderMatchesMessageHeader"):
        (w,) = RULE.describe(_facts({**SPOOF_BLOCK, name: "X-Partner-Approved"}))[1]
        assert (w.code, w.reason, w.attack) == (
            "header_exception",
            "The sender writes this header",
            ("T1566",),
        )
        stamped = {**SPOOF_BLOCK, name: "X-MS-Exchange-Organization-AuthAs"}
        assert _codes(_facts(stamped)) == []


def test_a_removed_rule_has_no_warnings() -> None:
    f = _facts({**SPOOF_BLOCK, "ExceptIfFrom": "a@example.com"})
    removed = Facts(f.state, f.noun, "remove", f.complete, f.domains)
    assert RULE.describe(removed)[1] == []


def test_a_spoof_blocking_rule_written_as_patterns_warns_strongly() -> None:
    """Review of 682: the usual form is a pattern, `@example\\.com$`, not the bare domain."""
    for condition in (
        {"FromAddressMatchesPatterns": r"@example\.com$"},
        {"HeaderMatchesMessageHeader": "From", "HeaderMatchesPatterns": r"@example\.com>?$"},
    ):
        rule = {"Name": "r", "FromScope": "NotInOrganization", "Quarantine": "True", **condition}
        _, (w,) = RULE.describe(_facts({**rule, "ExceptIfFrom": "billing@example.net"}))
        assert w.code == "from_exception" and w.reason.startswith("The From address can be faked")
    # A longer name is not the domain, pattern or not.
    rule = {"FromScope": "NotInOrganization", "Quarantine": "True",
            "FromAddressMatchesPatterns": r"@example\.com\.evil\.example$"}  # fmt: skip
    assert _codes(_facts({**rule, "ExceptIfFrom": "x@example.net"})) == []


def test_outside_mail_by_an_inside_exception_is_spoof_blocking_too() -> None:
    """Review of 682: ExceptIfFromScope InOrganization limits a rule to outside mail."""
    rule = {"SenderDomainIs": "example.com", "Quarantine": "True",
            "ExceptIfFromScope": "InOrganization", "ExceptIfFrom": "ceo@example.com"}  # fmt: skip
    _, (w,) = RULE.describe(_facts(rule))
    assert w.code == "from_exception" and w.reason.startswith("The From address can be faked")


def test_each_exception_is_its_own_or_clause() -> None:
    """Review of 682: any one exception lets mail past the rule."""
    rule = {**SPOOF_BLOCK, "ExceptIfFromScope": "InOrganization", "ExceptIfFrom": "ceo@example.com"}
    purpose, _ = RULE.describe(_facts(rule))
    text = text_of(purpose or [])
    assert ", except mail" in text and ", or mail" in text
    assert text.index(", or mail") > text.index(", except mail")
