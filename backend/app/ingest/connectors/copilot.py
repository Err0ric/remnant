"""Microsoft 365 Copilot interactions as metadata only (D284 (4)).

A CopilotInteraction audit record is stored with an allowlist of fields: the audit
record's own fields at the top level, and in `CopilotEventData` the app, the thread, the
messages' ids and flags, what Copilot read (ids, names, types, labels, flags), its plugins,
and its model. Everything else is dropped before the record becomes a line, so no prompt,
answer, or other text Microsoft adds now or later reaches the lake. A kept key whose value
is not of the expected shape (an object where a scalar belongs) is dropped, never searched.
Other records pass unchanged: the connector stores them as Microsoft sent them.
"""

from __future__ import annotations

from typing import Any

# Allowed scalar fields, and for each list of objects the scalar fields of its items.
TOP = frozenset({
    "CreationTime", "Id", "Operation", "OrganizationId", "RecordType", "UserKey", "UserType",
    "Version", "Workload", "UserId", "ClientIP", "ResultStatus", "ObjectId", "CopilotEventData",
})  # fmt: skip
SCALARS = frozenset({"AppHost", "AppIdentity", "ThreadId"})
ALLOWED: dict[str, Any] = {
    **{k: None for k in SCALARS},
    "Contexts": {"Id": None, "Type": None},
    "Messages": {"Id": None, "isPrompt": None, "JailbreakDetected": None},
    "AccessedResources": {
        "Id": None, "Name": None, "Type": None, "Action": None, "SiteUrl": None,
        "SensitivityLabelId": None, "XPIADetected": None, "Status": None,
    },
    "AISystemPlugin": {"Id": None, "Name": None, "Version": None},
    "ModelTransparencyDetails": {
        "ModelName": None, "ModelProviderName": None, "ModelVersion": None,
    },
}  # fmt: skip


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def _items(value: Any, fields: dict[str, None]) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        {k: v for k, v in item.items() if k in fields and _scalar(v)}
        for item in value
        if isinstance(item, dict)
    ]


def metadata_only(item: dict[str, Any]) -> dict[str, Any]:
    """The record as stored: a Copilot interaction cut to its allowlist, any other record
    as it came."""
    if item.get("Operation") != "CopilotInteraction" and "CopilotEventData" not in item:
        return item
    # In the order Microsoft sent the keys, top level and inside `CopilotEventData`: the
    # stored line is this record serialized, and `raw` must not differ between starts.
    out: dict[str, Any] = {}
    for key, value in item.items():
        if key == "CopilotEventData":
            if isinstance(value, dict):
                out[key] = _event_data(value)
        elif key in TOP and _scalar(value):
            out[key] = value
    return out


def _event_data(data: dict[str, Any]) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for key, value in data.items():
        if key not in ALLOWED:
            continue
        fields = ALLOWED[key]
        if fields is not None:
            kept[key] = _items(value, fields)
        elif _scalar(value):
            kept[key] = value
    return kept
