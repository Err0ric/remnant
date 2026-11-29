"""Spam filter (hosted content filter) policies and rules: New, Set, Remove for both, and
Enable and Disable-HostedContentFilterRule (ADR-0053 rows 3 and 6). Folded; no warnings."""

from __future__ import annotations

from app.search.change_words.base import policy_family, rule_family, summary, words

_MARKS = ("BulkMail", "EmbedTagsInHtml", "EmptyMessages", "FormTagsInHtml", "FramesInHtml",
          "FromAddressAuthFail", "JavaScriptInHtml", "NdrBackscatter", "ObjectTagsInHtml",
          "SensitiveWordList", "SpfRecordHardFail", "WebBugsInHtml")  # fmt: skip
PHRASES = {
    "spamaction": "Action on spam",
    "highconfidencespamaction": "Action on high confidence spam",
    "phishspamaction": "Action on phishing",
    "highconfidencephishaction": "Action on high confidence phishing",
    "bulkspamaction": "Action on bulk mail",
    "bulkthreshold": "Bulk mail threshold",
    "quarantineretentionperiod": "Days kept in quarantine",
    "allowedsenders": "Senders never filtered",
    "allowedsenderdomains": "Sender domains never filtered",
    "blockedsenders": "Senders always blocked",
    "blockedsenderdomains": "Sender domains always blocked",
    # The MarkAsSpam options, one entry each: "Marks as spam: Frames in HTML".
    **{f"markasspam{m.lower()}": f"Marks as spam: {words(m)}" for m in _MARKS},
    "hostedcontentfilterpolicy": "Policy",
    "recipientdomainis": "Applies to recipients in the domains",
    "sentto": "Applies to the recipients",
    "priority": "Priority",
    "name": "Name",
}
_VALUES = (
    ("spamaction", "spam action"),
    ("highconfidencespamaction", "high confidence spam action"),
    ("phishspamaction", "phishing action"),
    ("highconfidencephishaction", "high confidence phishing action"),
    ("bulkspamaction", "bulk mail action"),
    ("bulkthreshold", "bulk threshold"),
    ("allowedsenders", "never filters the senders"),
    ("allowedsenderdomains", "never filters the domains"),
    ("blockedsenders", "blocks the senders"),
    ("blockedsenderdomains", "blocks the domains"),
)

SPAM_POLICY = policy_family(
    "spam filter", "hostedcontentfilterpolicy", PHRASES,
    lambda f: summary(f.state, "Filters spam: ", (), _VALUES),
)  # fmt: skip
SPAM_RULE = rule_family("spam filter", "hostedcontentfilterrule", "hostedcontentfilterpolicy",
                        PHRASES)  # fmt: skip
