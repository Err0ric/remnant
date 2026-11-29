"""ADR-0053 rows 3 and 6: mailbox forwarding wording."""

from app.search.change_words import family_of
from app.search.change_words.base import Facts, phrase, text_of
from app.search.change_words.mailbox import MAILBOX


def _facts(**params: str) -> Facts:
    return Facts({k.lower(): (k, v) for k, v in params.items()}, "mailbox", "set", False, [])


def test_the_table_and_verbs() -> None:
    assert family_of("mailbox") is MAILBOX and MAILBOX.folded
    assert MAILBOX.verbs == {"set": "changed"}
    assert phrase(MAILBOX, "ForwardingSmtpAddress") == "Forwards mail to the address"
    assert phrase(MAILBOX, "DeliverToMailboxAndForward") == "Keeps a copy in the mailbox"
    assert phrase(MAILBOX, "HiddenFromAddressListsEnabled") == ("Hidden from address lists enabled")


def test_purpose() -> None:
    f = _facts(ForwardingSmtpAddress="smtp:mallory@example.net", DeliverToMailboxAndForward="False")
    p, warnings = MAILBOX.describe(f)
    assert warnings == [] and p is not None
    assert text_of(p) == "Forwards this mailbox's mail to smtp:mallory@example.net, keeping no copy"
    assert [s.text for s in p if s.value] == ["smtp:mallory@example.net"]
    p, _ = MAILBOX.describe(_facts(ForwardingSmtpAddress="", ForwardingAddress="carol"))
    assert text_of(p or []) == "Forwards this mailbox's mail to carol"
    p, _ = MAILBOX.describe(_facts(ForwardingSmtpAddress=""))
    assert text_of(p or []) == "Does not forward mail"
    assert MAILBOX.describe(_facts(DeliverToMailboxAndForward="True"))[0] is None


def test_with_both_set_mail_goes_to_the_forwarding_address() -> None:
    """Review of 688: Exchange ignores ForwardingSmtpAddress when ForwardingAddress is set."""
    f = _facts(ForwardingSmtpAddress="smtp:mallory@example.net", ForwardingAddress="carol")
    p, _ = MAILBOX.describe(f)
    assert text_of(p or []) == "Forwards this mailbox's mail to carol"
