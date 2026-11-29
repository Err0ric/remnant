"""ADR-0053 row 6: accepted domain wording."""

from app.search.change_words import family_of
from app.search.change_words.accepted_domain import ACCEPTED_DOMAIN
from app.search.change_words.base import Facts, phrase, text_of


def _facts(verb: str = "new", **params: str) -> Facts:
    return Facts({k.lower(): (k, v) for k, v in params.items()}, "accepteddomain", verb, True, [])


def test_the_table_and_verbs() -> None:
    assert family_of("accepteddomain") is ACCEPTED_DOMAIN and ACCEPTED_DOMAIN.folded
    assert phrase(ACCEPTED_DOMAIN, "DomainType") == "Kind"
    assert phrase(ACCEPTED_DOMAIN, "MatchSubDomains") == "Includes its subdomains"
    assert phrase(ACCEPTED_DOMAIN, "OutboundOnly") == "Outbound only"
    assert ACCEPTED_DOMAIN.verbs == {"new": "created", "set": "changed", "remove": "removed"}


def test_purpose() -> None:
    f = _facts(DomainName="example.org", DomainType="InternalRelay", MatchSubDomains="True")
    p, warnings = ACCEPTED_DOMAIN.describe(f)
    assert warnings == [] and p is not None
    assert text_of(p) == (
        "Accepts mail for example.org and its subdomains as a domain shared with another mail"
        " system (internal relay)"
    )
    assert [s.text for s in p if s.value] == ["example.org"]
    p, _ = ACCEPTED_DOMAIN.describe(_facts("set", DomainType="Odd"))
    assert text_of(p or []) == "Accepts mail for this domain as Odd"
    assert ACCEPTED_DOMAIN.describe(_facts("set", Name="x"))[0] is None
