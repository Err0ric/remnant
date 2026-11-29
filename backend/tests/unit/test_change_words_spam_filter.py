"""ADR-0053 row 6: spam filter (hosted content filter) policy and rule wording."""

from app.search.change_words import family_of
from app.search.change_words.base import Facts, phrase, text_of
from app.search.change_words.spam_filter import SPAM_POLICY, SPAM_RULE


def _facts(noun: str, verb: str = "new", **params: str) -> Facts:
    return Facts({k.lower(): (k, v) for k, v in params.items()}, noun, verb, True, [])


def test_the_table_phrases_the_common_parameters() -> None:
    assert phrase(SPAM_POLICY, "HighConfidencePhishAction") == "Action on high confidence phishing"
    assert phrase(SPAM_POLICY, "BulkThreshold") == "Bulk mail threshold"
    assert phrase(SPAM_POLICY, "AllowedSenderDomains") == "Sender domains never filtered"
    assert phrase(SPAM_POLICY, "MarkAsSpamFramesInHtml") == "Marks as spam: Frames in HTML"
    assert (
        phrase(SPAM_POLICY, "MarkAsSpamSpfRecordHardFail") == "Marks as spam: SPF record hard fail"
    )
    assert phrase(SPAM_RULE, "HostedContentFilterPolicy") == "Policy"
    assert phrase(SPAM_POLICY, "InlineSafetyTipsEnabled") == "Inline safety tips enabled"


def test_families_by_noun_and_verbs() -> None:
    assert family_of("hostedcontentfilterpolicy") is SPAM_POLICY
    assert family_of("hostedcontentfilterrule") is SPAM_RULE
    assert "disable" not in SPAM_POLICY.verbs and SPAM_RULE.verbs["enable"] == "turned on"
    assert SPAM_POLICY.titles["hostedcontentfilterpolicy"] == "the spam filter policy"


def test_the_policy_purpose_lists_actions_and_lists() -> None:
    f = _facts("hostedcontentfilterpolicy", SpamAction="MoveToJmf", BulkThreshold="6",
               AllowedSenderDomains="example.net")  # fmt: skip
    p, warnings = SPAM_POLICY.describe(f)
    assert warnings == [] and p is not None
    assert text_of(p) == (
        "Filters spam: spam action MoveToJmf, bulk threshold 6, never filters the domains"
        " example.net"
    )
    assert SPAM_POLICY.describe(_facts("hostedcontentfilterpolicy", "set"))[0] is None


def test_the_rule_purpose_names_its_policy() -> None:
    f = _facts("hostedcontentfilterrule", HostedContentFilterPolicy="Default strict",
               SentTo="bob@example.com")  # fmt: skip
    p, _ = SPAM_RULE.describe(f)
    assert text_of(p or []) == (
        "Applies the spam filter policy Default strict to mail sent to bob@example.com"
    )
    p, _ = SPAM_RULE.describe(_facts("hostedcontentfilterrule", "set", SentTo="bob@example.com"))
    assert text_of(p or []) == "Applies its spam filter policy to mail sent to bob@example.com"
