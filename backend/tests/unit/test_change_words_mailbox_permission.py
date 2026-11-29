"""ADR-0053 rows 3 and 6: mailbox permission wording."""

from app.search.change_words import family_of
from app.search.change_words.base import Facts, phrase, text_of
from app.search.change_words.mailbox_permission import MAILBOX_PERMISSION as PERM


def _s(**params: str) -> dict[str, tuple[str, str]]:
    return {k.lower(): (k, v) for k, v in params.items()}


def test_the_table_and_verbs() -> None:
    assert family_of("mailboxpermission") is PERM and not PERM.folded
    assert set(PERM.verbs) == {"add", "remove"}
    assert phrase(PERM, "AccessRights") == "Rights"
    assert phrase(PERM, "InheritanceType") == "Applies to"
    assert phrase(PERM, "IgnoreDefaultScope") == "Ignore default scope"


def test_the_sentence_through_each_verb() -> None:
    assert PERM.sentence is not None
    s = _s(User="bob@example.com", AccessRights="FullAccess")
    add = PERM.sentence("add", s, "carol@example.com")
    assert text_of(add) == " gave bob@example.com FullAccess on mailbox carol@example.com"
    assert [x.text for x in add if x.value] == ["bob@example.com", "FullAccess",
                                                "carol@example.com"]  # fmt: skip
    rm = PERM.sentence("remove", s, "carol@example.com")
    assert text_of(rm) == " removed FullAccess for bob@example.com on mailbox carol@example.com"
    assert text_of(PERM.sentence("add", {}, None)) == " gave a user rights on mailbox a mailbox"


def test_purpose() -> None:
    s = _s(User="bob@example.com", AccessRights="FullAccess, ChangePermission")
    p, warnings = PERM.describe(Facts(s, "mailboxpermission", "add", True, []))
    assert warnings == []
    assert text_of(p or []) == (
        "bob@example.com can open the mailbox and read all its mail or change who can use the"
        " mailbox"
    )
    p, _ = PERM.describe(Facts(s, "mailboxpermission", "remove", True, []))
    assert text_of(p or []).startswith("bob@example.com can no longer open")
    s = _s(User="bob@example.com", AccessRights="FullAccess", Deny="True")
    p, _ = PERM.describe(Facts(s, "mailboxpermission", "add", True, []))
    assert text_of(p or []).startswith("bob@example.com cannot open")
    unknown = _s(User="bob@example.com", AccessRights="SomethingNew")
    assert PERM.describe(Facts(unknown, "mailboxpermission", "add", True, []))[0] is None


def test_a_deny_entry_reads_as_denied_and_its_removal_as_lifted() -> None:
    """Review of 688: a Deny entry takes rights away; removing it gives them back."""
    assert PERM.sentence is not None
    s = _s(User="bob@example.com", AccessRights="FullAccess", Deny="True")
    assert text_of(PERM.sentence("add", s, "carol@example.com")) == (
        " denied bob@example.com FullAccess on mailbox carol@example.com"
    )
    assert text_of(PERM.sentence("remove", s, "carol@example.com")) == (
        " lifted the denial of FullAccess for bob@example.com on mailbox carol@example.com"
    )
    p, _ = PERM.describe(Facts(s, "mailboxpermission", "add", True, []))
    assert text_of(p or []).startswith("bob@example.com cannot open the mailbox")
    p, _ = PERM.describe(Facts(s, "mailboxpermission", "remove", True, []))
    assert text_of(p or []).startswith("bob@example.com is no longer denied the right to open")
