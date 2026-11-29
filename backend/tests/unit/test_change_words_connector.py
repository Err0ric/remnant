"""ADR-0053 row 6: inbound and outbound connector wording."""

from app.search.change_words import family_of
from app.search.change_words.base import Facts, phrase, text_of
from app.search.change_words.connector import INBOUND, OUTBOUND


def _facts(noun: str, verb: str = "new", **params: str) -> Facts:
    return Facts({k.lower(): (k, v) for k, v in params.items()}, noun, verb, True, [])


def test_the_table_phrases_the_common_parameters() -> None:
    assert phrase(INBOUND, "SenderIPAddresses") == "Sending IP addresses"
    assert phrase(INBOUND, "RestrictDomainsToIPAddresses").startswith("Accepts the sender")
    assert phrase(OUTBOUND, "SmartHosts") == "Smart hosts"
    assert phrase(OUTBOUND, "UseMXRecord") == "Routes by MX record"
    assert phrase(OUTBOUND, "TlsSettings") == "TLS check"
    assert phrase(OUTBOUND, "IsTransportRuleScoped") == "Is transport rule scoped"


def test_each_direction_is_its_own_family() -> None:
    assert family_of("inboundconnector") is INBOUND and family_of("outboundconnector") is OUTBOUND
    assert INBOUND.folded and "enable" not in INBOUND.verbs
    assert OUTBOUND.titles["outboundconnector"] == "the outbound connector"


def test_purpose_of_each_direction() -> None:
    f = _facts("inboundconnector", SenderDomains="example.net", SenderIPAddresses="192.0.2.10",
               RequireTls="True")  # fmt: skip
    p, warnings = INBOUND.describe(f)
    assert warnings == []
    assert text_of(p or []) == (
        "Accepts mail from the domains example.net sent from 192.0.2.10, and requires TLS"
    )
    f = _facts("outboundconnector", RecipientDomains="example.org", SmartHosts="mx.example.org",
               TlsSettings="DomainValidation")  # fmt: skip
    p, _ = OUTBOUND.describe(f)
    assert text_of(p or []) == (
        "Sends mail for the domains example.org through mx.example.org,"
        " with the TLS check DomainValidation"
    )
    p, _ = OUTBOUND.describe(_facts("outboundconnector", UseMXRecord="True"))
    assert text_of(p or []) == "Sends mail by MX record"
    assert INBOUND.describe(_facts("inboundconnector", "set", Comment="x"))[0] is None
