"""DKIM signing: New, Set, Remove, and Rotate-DkimSigningConfig, a key rotation that changes
no setting (ADR-0053 rows 3 and 6). Folded; no warnings."""

from __future__ import annotations

from app.search.change_words.base import Facts, Family, Seg, get, true
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt

PHRASES = {
    "enabled": "Signs mail",
    "domainname": "Domain",
    "keysize": "Key size (bits)",
    "bodycanonicalization": "Body canonicalization",
    "headercanonicalization": "Header canonicalization",
}


def purpose(f: Facts) -> list[Seg] | None:
    s = f.state
    if (on := get(s, "enabled")) is None:
        return None
    out = [txt("Signs mail with DKIM" if true(on) else "Does not sign mail with DKIM")]
    out += [txt(" for "), val(x)] if (x := get(s, "domainname")) else []
    return out + (
        [txt(", with a key of "), val(x), txt(" bits")] if (x := get(s, "keysize")) else []
    )


DKIM = Family(
    name="DKIM signing",
    nouns=("dkimsigningconfig",),
    folded=True,
    thing="domain's DKIM signing",
    verbs={"new": "set up", "set": "changed", "remove": "removed", "rotate": "rotated the key of"},
    titles={"dkimsigningconfig": "the DKIM signing for"},
    phrases=PHRASES,
    describe=lambda f: (purpose(f), []),
)
