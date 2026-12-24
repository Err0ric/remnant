"""The Dashboard's Identity card compares with the window before once the sources that
feed its numbers cover it: a source of Copilot interactions alone feeds none of them, so
one that starts later does not hold the comparison back; a sign-in source still does.
Microsoft 365 > Overview picks its sources the same way, over the kinds it counts, which
include Copilot interactions."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.core.windows import bounds
from app.engine.duckdb import QueryScope
from app.enrich.networks import Places
from app.ingest.records import DecodedLine
from app.ingest.writer import LakeWriter
from app.search.dashboard_run import _Run, first_events
from app.search.dashboard_sections import _identity
from app.search.m365 import overview
from app.templates.loader import parse_template
from app.templates.runtime import TemplateNormalizer
from tests.integration.test_m365_consents import STARTER, _row
from tests.integration.test_schedules import make_lab

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
PLACES = Places((), (), False, None)


def _signins(source: str, since: datetime, days: int) -> list[dict[str, Any]]:
    return [
        _row(
            "m365_signin", "successful sign-in", source,
            createdDateTime=(since + timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        for d in range(days)
    ]  # fmt: skip


def _copilot(source: str, since: datetime) -> list[dict[str, Any]]:
    """Copilot interactions as the connector sends them (they parse only from one, D284)."""
    t = parse_template((STARTER / "m365_management_activity.yaml").read_text())
    record = json.loads(next(x.input for x in t.tests if x.name == "Copilot interaction"))
    out = []
    for h in range(3):
        record.update(CreationTime=(since + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S"))
        line = DecodedLine(json.dumps(record), bytes_invalid=False, truncated=False, connector=True)
        out.append(TemplateNormalizer(t, source).normalize(line))
    return out


def coverage(engine: Any, sources: list[str]) -> Any:
    start, before, _ = bounds("7d", NOW)
    run = _Run(engine, QueryScope(None, before, NOW), {"start": start, "unit": "hour"})
    first = first_events(run, sources)
    return _identity(run, sources, PLACES, lambda ips: {}, "7d", NOW, first).history


def _overview(engine: Any, sources: list[str]) -> Any:
    return overview(engine, None, [(s, "m365", None) for s in sources], PLACES, "7d", NOW).history


def test_a_later_copilot_only_source_does_not_hold_back_the_comparison(tmp_path: Path) -> None:
    engine = make_lab(tmp_path)["app"].state.engine
    LakeWriter(engine._lake).write(
        _signins("m365_signin", datetime(2026, 10, 10, 9, tzinfo=UTC), 19)
        + _copilot("m365_copilot", datetime(2026, 10, 27, 6, tzinfo=UTC))
    )
    rows = engine.run(
        "SELECT count(*) FROM events WHERE source_id = 'm365_copilot' AND parse_status = 'ok'",
        QueryScope(None),
    ).rows
    assert rows == [[3]]
    h = coverage(engine, ["m365_signin", "m365_copilot"])
    assert h.compared is True
    # Overview counts Copilot interactions, so it waits for that source.
    o = _overview(engine, ["m365_signin", "m365_copilot"])
    assert o.compared is False and o.since == datetime(2026, 10, 27, 6, tzinfo=UTC)


def test_a_sign_in_source_that_starts_late_still_does(tmp_path: Path) -> None:
    engine = make_lab(tmp_path)["app"].state.engine
    late = datetime(2026, 10, 26, 9, tzinfo=UTC)  # inside the window: Oct 22 to now
    LakeWriter(engine._lake).write(
        _signins("m365_signin", datetime(2026, 10, 10, 9, tzinfo=UTC), 19)
        + _signins("m365_signin_b", late, 3)
    )
    h = coverage(engine, ["m365_signin", "m365_signin_b"])
    assert h.compared is False and h.since == late
    # The two pages agree on a source that feeds both.
    o = _overview(engine, ["m365_signin", "m365_signin_b"])
    assert (o.compared, o.since) == (h.compared, h.since)
