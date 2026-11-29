"""Accepted domains: New, Set, Remove-AcceptedDomain (ADR-0053 rows 3 and 6). Folded; no
warnings."""

from __future__ import annotations

from app.search.change_words.base import SET_VERBS, Facts, Family, Seg, get, true
from app.search.change_words.base import v as val
from app.search.change_words.base import w as txt

PHRASES = {
    "domainname": "Domain",
    "domaintype": "Kind",
    "matchsubdomains": "Includes its subdomains",
    "name": "Name",
}
_TYPES = {
    "authoritative": "the organization's own domain (authoritative)",
    "internalrelay": "a domain shared with another mail system (internal relay)",
    "externalrelay": "a domain relayed to an outside mail system (external relay)",
}


def purpose(f: Facts) -> list[Seg] | None:
    s = f.state
    domain, kind = get(s, "domainname"), get(s, "domaintype")
    if not (domain or kind):
        return None
    out = [txt("Accepts mail for "), val(domain) if domain else txt("this domain")]
    out += [txt(" and its subdomains")] if true(get(s, "matchsubdomains")) else []
    if kind:
        out += [txt(f" as {words}")] if (words := _TYPES.get(kind.lower())) else [
            txt(" as "), val(kind)]  # fmt: skip
    return out


ACCEPTED_DOMAIN = Family(
    name="accepted domain",
    nouns=("accepteddomain",),
    folded=True,
    thing="domain",
    verbs=SET_VERBS,
    titles={"accepteddomain": "the accepted domain"},
    phrases=PHRASES,
    describe=lambda f: (purpose(f), []),
)
