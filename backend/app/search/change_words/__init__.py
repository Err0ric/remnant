"""Wording tables for the admin change view, one module per cmdlet family (ADR-0053 row 6).
A cmdlet whose noun no family lists gets the unknown-cmdlet wording of row 7, written by the
admin change view itself. A policy and its rule, or an inbound and an outbound connector,
are families of their own: each is a separate object that may share the other's name."""

from __future__ import annotations

from app.search.change_words.accepted_domain import ACCEPTED_DOMAIN
from app.search.change_words.anti_phish import ANTI_PHISH_POLICY, ANTI_PHISH_RULE
from app.search.change_words.base import Family
from app.search.change_words.connector import INBOUND, OUTBOUND
from app.search.change_words.dkim import DKIM
from app.search.change_words.mailbox import MAILBOX
from app.search.change_words.mailbox_permission import MAILBOX_PERMISSION
from app.search.change_words.spam_filter import SPAM_POLICY, SPAM_RULE
from app.search.change_words.tabl import TABL
from app.search.change_words.transport_rule import RULE

FAMILIES: tuple[Family, ...] = (
    RULE, TABL, ANTI_PHISH_POLICY, ANTI_PHISH_RULE, SPAM_POLICY, SPAM_RULE, INBOUND, OUTBOUND,
    DKIM, ACCEPTED_DOMAIN, MAILBOX, MAILBOX_PERMISSION,
)  # fmt: skip
_BY_NOUN = {noun: f for f in FAMILIES for noun in f.nouns}


def family_of(noun: str) -> Family | None:
    return _BY_NOUN.get(noun.lower())
