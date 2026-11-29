"""ADR-0053 rows 6 and 7: shared wording for admin change views."""

from app.search.change_words import family_of
from app.search.change_words.base import Seg, phrase, text_of, words


def test_a_parameter_name_reads_as_words() -> None:
    assert words("ApplyHtmlDisclaimerLocation") == "Apply HTML disclaimer location"
    assert words("ExceptIfFrom") == "Except if from"
    assert words("SetSCL") == "Set SCL"
    assert words("RemoveAfter") == "Remove after"
    assert words("") == ""


def test_an_unknown_parameter_in_a_known_family_keeps_its_own_name_in_words() -> None:
    rule = family_of("transportrule")
    assert rule is not None
    assert phrase(rule, "ApplyHtmlDisclaimerLocation") == "Apply HTML disclaimer location"
    assert phrase(rule, "exceptiffrom") == "Except when the From address is"


def test_families_by_noun() -> None:
    assert family_of("transportrule") is not None
    assert family_of("tenantallowblocklistspoofitems") is not None
    assert family_of("antiphishpolicy") is not None
    assert text_of([Seg("a "), Seg("<b>", value=True)]) == "a <b>"
