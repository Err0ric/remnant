"""ADR-0053 row 6: anti-phishing policy and rule wording."""

from app.search.change_words import family_of
from app.search.change_words.anti_phish import ANTI_PHISH_POLICY, ANTI_PHISH_RULE
from app.search.change_words.base import Facts, phrase, text_of


def _facts(noun: str, verb: str = "new", **params: str) -> Facts:
    return Facts({k.lower(): (k, v) for k, v in params.items()}, noun, verb, True, [])


def test_the_table_phrases_the_common_parameters() -> None:
    p = ANTI_PHISH_POLICY.phrases
    assert p["enablespoofintelligence"] == "Spoof intelligence"
    assert p["targeteduserstoprotect"] == "Users protected from impersonation"
    assert p["phishthresholdlevel"] == "Phishing threshold"
    assert p["exceptifrecipientdomainis"] == "Except recipients in the domains"
    assert phrase(ANTI_PHISH_RULE, "SentToMemberOf") == "Applies to members of the groups"
    assert phrase(ANTI_PHISH_POLICY, "HonorDmarcPolicy") == "Honor dmarc policy"


def test_a_policy_and_its_rule_are_separate_folded_families() -> None:
    assert family_of("AntiPhishPolicy") is ANTI_PHISH_POLICY
    assert family_of("antiphishrule") is ANTI_PHISH_RULE
    assert ANTI_PHISH_POLICY.folded and ANTI_PHISH_RULE.folded
    assert "enable" not in ANTI_PHISH_POLICY.verbs
    assert ANTI_PHISH_RULE.verbs["disable"] == "turned off"
    assert ANTI_PHISH_RULE.titles["antiphishrule"] == "the anti-phishing rule"


def test_the_policy_purpose_lists_what_is_known() -> None:
    f = _facts("antiphishpolicy", EnableSpoofIntelligence="False",
               TargetedUsersToProtect="alice;alice@example.com", PhishThresholdLevel="2")  # fmt: skip
    p, warnings = ANTI_PHISH_POLICY.describe(f)
    assert warnings == [] and p is not None
    assert text_of(p) == (
        "Checks mail for phishing: spoof intelligence off,"
        " protects the users alice;alice@example.com, phishing threshold 2"
    )
    assert [s.text for s in p if s.value] == ["alice;alice@example.com", "2"]
    assert ANTI_PHISH_POLICY.describe(_facts("antiphishpolicy", "set", Priority="1"))[0] is None


def test_the_rule_purpose_names_its_policy_and_recipients() -> None:
    f = _facts("antiphishrule", AntiPhishPolicy="Strict", RecipientDomainIs="example.com",
               ExceptIfRecipientDomainIs="example.org")  # fmt: skip
    p, warnings = ANTI_PHISH_RULE.describe(f)
    assert warnings == [] and p is not None
    assert text_of(p) == (
        "Applies the anti-phishing policy Strict to mail sent to the domains example.com,"
        " except mail sent to the domains example.org"
    )
    assert ANTI_PHISH_RULE.describe(_facts("antiphishrule", "enable"))[0] is None
