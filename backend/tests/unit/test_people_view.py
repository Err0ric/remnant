"""View people in AI usage: who may see names, the masked value, the audit row (D242)."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.ai.people_view import HIDDEN, audit_ai_view, can_view_people, mask_person
from app.auth.users import User
from app.meta.audit import AuditLog
from app.meta.db import MetaDB


@pytest.mark.parametrize(
    ("role", "flag", "expected"),
    [
        ("admin", False, True),  # admins always have it (G1)
        ("admin", True, True),
        ("analyst", False, False),  # off by default (D242)
        ("analyst", True, True),
        ("auditor", False, False),
        ("auditor", True, True),
    ],
)
def test_can_view_people(role: str, flag: bool, expected: bool) -> None:
    user = User("u1", "ana", role, view_ai_people=flag)  # type: ignore[arg-type]  # parametrized role
    assert can_view_people(user) is expected


@pytest.mark.parametrize(
    ("name", "machine", "expected"),
    [
        ("alice@example.com", "ws-0042.corp.internal", "ws-0042.corp.internal"),
        ("alice@example.com", "10.20.1.5", "10.20.1.5"),
        ("alice@example.com", None, HIDDEN),
        ("alice@example.com", "", HIDDEN),
        (None, "ws-0042.corp.internal", None),  # no person: nothing to hide
        (None, None, None),
    ],
)
def test_mask_person(name: str | None, machine: str | None, expected: str | None) -> None:
    assert mask_person(name, machine) == expected


def _rows(path: Path) -> list[tuple[str, str, dict[str, object]]]:
    with sqlite3.connect(path) as con:
        return [
            (a, u, json.loads(d))
            for a, u, d in con.execute(
                "SELECT action, user_id, detail FROM audit_log ORDER BY audit_id"
            )
        ]


def test_audit_names_the_surface_range_and_sources(tmp_path: Path) -> None:
    meta = MetaDB(tmp_path / "meta.sqlite")
    audit = AuditLog(meta)
    user = User("u1", "ana", "analyst")
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = datetime(2026, 11, 2, tzinfo=UTC)
    audit_ai_view(audit, user, "192.0.2.10", "ai.usage", start, end, ["dns"], named=False)
    audit_ai_view(audit, user, None, "ai.usage", None, None, ["dns", "claude"], named=True, n=3)
    rows = _rows(tmp_path / "meta.sqlite")
    assert rows[0] == (
        "ai.view",
        "u1",
        {
            "surface": "ai.usage",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "sources_in_scope": ["dns"],
        },
    )
    assert rows[1][0] == "ai.view_people"
    assert rows[1][2] == {
        "surface": "ai.usage",
        "start": None,
        "end": None,
        "sources_in_scope": ["dns", "claude"],
        "n": 3,
    }


def test_masked_personal_account_drops_the_domain_from_evidence() -> None:
    from app.api.ai_agents import AccountRowOut, _masked_account

    def acc(email: str | None, tier: str, evidence: str) -> AccountRowOut:
        return AccountRowOut(email=email, tier=tier, account_from="claude_json",
                             devices=["ws-0042"], os_users=["carol"], sessions=2,
                             first_seen=None, last_seen=None, evidence=evidence)  # fmt: skip

    personal = _masked_account(
        acc("carol@carol-family.example", "personal",
            "carol-family.example is not an organization domain"), 0,
    )  # fmt: skip
    assert "carol" not in personal.model_dump_json()
    assert (personal.email, personal.evidence, personal.key) == (
        "ws-0042", "Not an organization domain", "row-0",
    )  # fmt: skip
    none = _masked_account(acc(None, "not_checked", "No Claude account reported"), 1)
    assert (none.email, none.evidence) == (None, "No Claude account reported")


def test_only_the_callers_sources_of_each_kind_are_read() -> None:
    """Accounts, the Inventory, and a person's AI activity query the telemetry and the
    Microsoft 365 sources by id: never one the caller may not read, never the other kind."""
    from types import SimpleNamespace

    from app.api.ai import _readable

    rows = (("otel", "otlp", None), ("m", "m365", None), ("lin", "file", "linux_auth"))
    srcs = [SimpleNamespace(source_id=i, kind=k, template_id=t) for i, k, t in rows]
    state = SimpleNamespace(sources=SimpleNamespace(list=lambda: srcs))
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    assert _readable(request, None) == (["otel"], ["m"])  # type: ignore[arg-type]  # a stub
    assert _readable(request, ["m", "lin"]) == ([], ["m"])  # type: ignore[arg-type]  # a stub
    assert _readable(request, ["otel", "lin"]) == (["otel"], [])  # type: ignore[arg-type]  # a stub
    assert _readable(request, []) == ([], [])  # type: ignore[arg-type]  # a stub
