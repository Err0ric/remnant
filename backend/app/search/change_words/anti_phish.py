"""Anti-phishing policies (New, Set, Remove-AntiPhishPolicy) and rules (also Enable and
Disable-AntiPhishRule), ADR-0053 rows 3 and 6. Folded; no warnings (row 9 names none)."""

from __future__ import annotations

from app.search.change_words.base import policy_family, rule_family, summary

PHRASES = {
    "enabled": "Turned on",
    "enablespoofintelligence": "Spoof intelligence",
    "enableunauthenticatedsender": "Marks senders that fail authentication",
    "enableviatag": "Shows the via tag",
    "authenticationfailaction": "Action on spoofed mail",
    "enabletargeteduserprotection": "Protects the listed users from impersonation",
    "targeteduserstoprotect": "Users protected from impersonation",
    "enabletargeteddomainsprotection": "Protects the listed domains from impersonation",
    "targeteddomainstoprotect": "Domains protected from impersonation",
    "enableorganizationdomainsprotection": "Protects the organization's domains from impersonation",
    "enablemailboxintelligence": "Mailbox intelligence",
    "enablemailboxintelligenceprotection": "Acts on impersonation mailbox intelligence finds",
    "targeteduserprotectionaction": "Action on mail impersonating a protected user",
    "targeteddomainprotectionaction": "Action on mail impersonating a protected domain",
    "mailboxintelligenceprotectionaction": "Action on impersonation mailbox intelligence finds",
    "phishthresholdlevel": "Phishing threshold",
    "excludedsenders": "Senders never treated as impersonation",
    "excludeddomains": "Domains never treated as impersonation",
    "antiphishpolicy": "Policy",
    "recipientdomainis": "Applies to recipients in the domains",
    "sentto": "Applies to the recipients",
    "senttomemberof": "Applies to members of the groups",
    "exceptifrecipientdomainis": "Except recipients in the domains",
    "priority": "Priority",
    "name": "Name",
}
_FLAGS = (
    ("enablespoofintelligence", "spoof intelligence"),
    ("enabletargeteduserprotection", "user impersonation protection"),
    ("enabletargeteddomainsprotection", "domain impersonation protection"),
    ("enableorganizationdomainsprotection", "organization domain protection"),
    ("enablemailboxintelligence", "mailbox intelligence"),
)
_VALUES = (
    ("targeteduserstoprotect", "protects the users"),
    ("targeteddomainstoprotect", "protects the domains"),
    ("authenticationfailaction", "action on spoofed mail"),
    ("phishthresholdlevel", "phishing threshold"),
    ("excludedsenders", "never for the senders"),
    ("excludeddomains", "never for the domains"),
)

ANTI_PHISH_POLICY = policy_family(
    "anti-phishing", "antiphishpolicy", PHRASES,
    lambda f: summary(f.state, "Checks mail for phishing: ", _FLAGS, _VALUES),
)  # fmt: skip
ANTI_PHISH_RULE = rule_family("anti-phishing", "antiphishrule", "antiphishpolicy", PHRASES)
