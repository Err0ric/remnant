"""ADR-0053 rows 3, 6 and 9 (d): Tenant Allow/Block List items and spoof items."""

from app.search.change_words.base import Facts, text_of
from app.search.change_words.tabl import TABL

SPOOF = "tenantallowblocklistspoofitems"
ITEMS = "tenantallowblocklistitems"


def _facts(noun: str, verb: str = "new", **params: str) -> Facts:
    return Facts({k.lower(): (k, v) for k, v in params.items()}, noun, verb, True, ["example.com"])


def test_the_list_is_not_folded_and_its_table_reads_its_parameters() -> None:
    assert TABL.folded is False
    assert TABL.phrases["spoofeduser"] == "Spoofed sender"
    assert TABL.phrases["sendinginfrastructure"] == "Sending server or domain"
    assert TABL.phrases["entries"] == "Entries"
    assert TABL.verbs["new"] == "added entries to"
    assert TABL.titles[SPOOF].startswith("the spoofed senders")


def test_purpose_of_items_and_spoof_items() -> None:
    p, _ = TABL.describe(_facts(ITEMS, ListType="Sender", Block="True", Entries="bad@example.net"))
    assert p is not None and text_of(p) == "Blocks senders bad@example.net"
    p, _ = TABL.describe(_facts(ITEMS, ListType="Url", Allow="True", Entries="example.org/x"))
    assert p is not None and text_of(p) == "Allows URLs example.org/x"
    p, _ = TABL.describe(_facts(ITEMS, "remove", ListType="Sender", Ids="RgAAAA"))
    assert p is not None and text_of(p) == "Removes senders RgAAAA"
    p, _ = TABL.describe(
        _facts(SPOOF, Action="Block", SpoofedUser="example.com", SendingInfrastructure="192.0.2.1")
    )
    assert p is not None
    assert text_of(p) == "Blocks mail that spoofs example.com when it is sent from 192.0.2.1"
    assert [s.text for s in p if s.value] == ["example.com", "192.0.2.1"]


def test_a_spoof_allow_with_no_sending_infrastructure_warns() -> None:
    for infra in ({}, {"SendingInfrastructure": ""}, {"SendingInfrastructure": "*"}):
        _, (w,) = TABL.describe(
            _facts(SPOOF, Action="Allow", SpoofedUser="ceo@example.com", **infra)
        )
        assert (w.code, w.reason, w.attack) == (
            "spoof_allow",
            "Allows anyone to send as this address from anywhere",
            ("T1656", "T1566"),
        )


def test_no_spoof_warning_with_infrastructure_a_block_or_a_removal() -> None:
    allowed = {"Action": "Allow", "SpoofedUser": "example.com"}
    assert TABL.describe(_facts(SPOOF, SendingInfrastructure="198.51.100.0/24", **allowed))[1] == []
    assert TABL.describe(_facts(SPOOF, Action="Block", SpoofedUser="example.com"))[1] == []
    assert TABL.describe(_facts(SPOOF, "remove", Ids="1"))[1] == []
    assert TABL.describe(_facts(ITEMS, ListType="Sender", Allow="True", Entries="x"))[1] == []


def test_a_set_to_allow_says_what_the_record_does_not_hold() -> None:
    """Review of 682: a Set record names the entry by id and its action only."""
    purpose, (w,) = TABL.describe(
        _facts(SPOOF, "set", Identity="Default", Ids="RjAx", Action="Allow")
    )
    assert text_of(purpose or []) == "Sets spoofed sender entries RjAx to allow"
    assert w.code == "spoof_allow" and w.reason.startswith("This record does not say")
    assert "from anywhere" in w.reason and w.text == "Allows spoofed mail from an existing entry"
