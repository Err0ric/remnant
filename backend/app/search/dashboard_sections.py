"""The Dashboard's sections for one caller (ADR-0038 edit 10), built from the parts in
`search.dashboard` and the Microsoft 365 facts in `search.m365`, which builds on it."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any

from app.ai import consents, drill
from app.ai.identity import IdentityMap
from app.core.clock import zone
from app.core.windows import Window, bounds, history_of
from app.engine.duckdb import QueryEngine, QueryScope
from app.enrich.networks import Places
from app.meta.db import MetaDB
from app.search import dashboard as d
from app.search import m365 as facts
from app.search.auth_facts import VPN_TEMPLATES
from app.search.dashboard_run import _Run, fact_run, first_events
from app.search.mail_rules import list_sql as mail_rules_list


def _identity(
    run: _Run,
    m365: list[str],
    places: Places,
    geo: d.Lookup,
    window: Window,
    now: datetime,
    first: dict[str, datetime],
    rollup: Any = None,
    tz: str = "UTC",
    ident: IdentityMap | None = None,
    role: str | None = None,
) -> d.Identity:
    """From the Microsoft 365 facts (ADR-0041): closed days from the rollup when it has
    them, the rest from events, with the same definitions as Microsoft 365 > Overview."""
    unit, points = d.trend_points(window, now, tz)
    start, before, _ = bounds(window, now, tz)
    frun, use = fact_run(run, m365, rollup)
    frun.params["tz"] = zone(tz).key
    names = ["signins", "failed_trend", "top_failing", "changes", "consents", "mail", "fed"]
    if places.approved_countries:
        names.append("ok_by_ip")
    got = facts.run_facts(frun, m365, names, use, unit=unit)
    with run._lock:
        run.read |= frun.read
    total, _, failed, failed_before, _, _, apart, _, _, other = (got["signins"] or [[0] * 10])[0]
    trend = d._trend(got["failed_trend"], points, start - before, tz)
    top = d.top_people(got["top_failing"], ident or IdentityMap(), role)
    outside = None
    if places.approved_countries:
        outside, _ = d._outside(got["ok_by_ip"], geo, set(places.approved_countries))
    changes = {str(k): (int(a), int(b)) for k, a, b in got["changes"]}
    granted, granted_before, blocked = (got["consents"] or [[0, 0, 0]])[0][:3]
    # Risky inbox rules, organizing ones apart (D132).
    risky, risky_before, organizing = (got["mail"] or [[0, 0, 0]])[0]
    if outside is not None:
        outside.drill = drill.events(
            d.outside_where(["m365_signin"], places.approved_countries), drill.ADDRESS_COLUMNS
        )

    def change(kind: str) -> d.Kpi:
        return d.Kpi(*changes.get(kind, (0, 0)), drill=d.changes_drill(kind))

    return d.Identity(
        # Real failures only; interrupted, expired, and other are the `extra`, not counted
        # (D158).
        failed=d.Kpi(
            int(failed),
            int(failed_before),
            int(apart) + int(other),
            drill=drill.events(d.FAILED_SIGNIN, drill.ADDRESS_COLUMNS),
            extra_drill=drill.events(
                f"template_id = 'm365_signin' AND {d.NOT_COUNTED}", drill.ADDRESS_COLUMNS
            ),
        ),
        outside=outside,
        inbox_rules=d.Kpi(
            int(risky),
            int(risky_before),
            int(organizing),
            drill=mail_rules_list("risky"),
            extra_drill=mail_rules_list("class = 'organizing'"),
        ),
        consents=d.Kpi(
            int(granted),
            int(granted_before),
            int(blocked),
            drill=consents.drill_sql(blocked=False),
            extra_drill=consents.drill_sql(blocked=True),
        ),
        role_grants=change("role grant"),
        ca_edits=change("conditional access"),
        sign_ins=int(total),
        failed_other=int(other),
        failed_trend=trend,
        top_failing=top,
        history=history_of(first, facts.fed_sources(got["fed"]), start, before),
    )


PARTS = ("identity", "attacks", "detections")


def sections(
    engine: QueryEngine,
    meta: MetaDB,
    allowed: list[str] | None,
    sources: list[tuple[str, str, str | None]],
    places: Places,
    geo: d.Lookup,
    window: Window,
    now: datetime,
    m365_rollup: Any = None,
    parts: Collection[str] = PARTS,
    tz: str = "UTC",
    auth_rollup: Any = None,
    ident: IdentityMap | None = None,
    role: str | None = None,
) -> d.Sections:
    """The sections for the caller (`parts`: any of identity, attacks, detections; each
    loads on its own). `sources` is the install's (id, kind, template); only those the
    caller may read are used. People are counted by Identities key over `ident` as the
    caller's `role` may use it (`identity.page_map`)."""
    ident = ident or IdentityMap()
    start, before, buckets = bounds(window, now, tz)
    mine = [s for s in sources if allowed is None or s[0] in set(allowed)]
    m365 = [sid for sid, kind, tpl in mine if kind == "m365" or (tpl or "").startswith("m365_")]
    vpn = [sid for sid, _, tpl in mine if tpl in VPN_TEMPLATES]
    other = [sid for sid, _, _ in mine if sid not in set(m365)]
    unit = "hour" if window == "24h" else "day"
    run = _Run(
        engine,
        QueryScope(sources=None, start=before, end=now),
        {"start": start, "unit": unit, "tz": zone(tz).key},
    )
    out = d.Sections(
        window=window,
        start=start,
        end=now,
        before=before,
        buckets=buckets,
        approved_set=places.approved_set,
        has_public=places.has_public,
    )
    first = first_events(run, [s[0] for s in mine])
    if m365 and "identity" in parts:
        out.identity = _identity(
            run, m365, places, geo, window, now, first, m365_rollup, tz, ident, role
        )
    if "attacks" in parts:
        out.attacks = d._attacks(
            run, other, vpn, places, geo, buckets, first, start, before, auth_rollup
        )
    if "detections" in parts:
        out.detections = d._detections(
            run, meta, allowed, [s[0] for s in mine], start, before, now, buckets, first,
            ident, role,
        )  # fmt: skip
        out.no_rules = out.detections is None and bool(mine)
    for part in (out.identity, out.attacks, out.detections):
        if part is not None:
            d.settle(part, start, before, now, window, tz)
    out.read = sorted(run.read)
    return out
