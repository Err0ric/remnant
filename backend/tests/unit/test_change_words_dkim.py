"""ADR-0053 rows 3 and 6: DKIM signing wording, a key rotation included."""

from app.search.change_words import family_of
from app.search.change_words.base import Facts, phrase, text_of
from app.search.change_words.dkim import DKIM


def _facts(verb: str = "new", **params: str) -> Facts:
    return Facts({k.lower(): (k, v) for k, v in params.items()}, "dkimsigningconfig", verb, True,
                 [])  # fmt: skip


def test_the_table_and_verbs() -> None:
    assert family_of("DkimSigningConfig") is DKIM and DKIM.folded
    assert phrase(DKIM, "KeySize") == "Key size (bits)"
    assert phrase(DKIM, "BodyCanonicalization") == "Body canonicalization"
    assert phrase(DKIM, "AdminDisplayName") == "Admin display name"
    assert f"{DKIM.verbs['rotate']} {DKIM.titles['dkimsigningconfig']}" == (
        "rotated the key of the DKIM signing for"
    )


def test_purpose() -> None:
    p, warnings = DKIM.describe(_facts(Enabled="True", DomainName="example.com", KeySize="2048"))
    assert warnings == []
    assert text_of(p or []) == "Signs mail with DKIM for example.com, with a key of 2048 bits"
    p, _ = DKIM.describe(_facts("set", Enabled="False"))
    assert text_of(p or []) == "Does not sign mail with DKIM"
    assert DKIM.describe(_facts("rotate"))[0] is None
