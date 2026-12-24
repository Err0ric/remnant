import { list, request, viewerZone } from "./core";
import type { QueryResult } from "./search";
import type { SourceStatus } from "./sources";

/** GET /api/dashboard/sections (ADR-0038 edit 10). */
export type PageWindow = "24h" | "7d" | "30d";
/** The Dashboard's sections, each loaded on its own request. */
export const DASHBOARD_PARTS = ["identity", "attacks", "detections"] as const;
export type DashboardPart = (typeof DASHBOARD_PARTS)[number];

/** A Dashboard number. `drill`: the Search query behind it, with `{from}` and `{to}` for
 * the window (ADR-0039); `drill_before` when the window before needs another query. */
export interface SectionKpi {
  value: number;
  before: number | null;
  extra: number | null;
  drill?: string | null;
  drill_before?: string | null;
  extra_drill?: string | null;
}

export interface SectionSeries {
  label: string;
  counts: number[];
  level: string | null;
  drill?: string | null;
}

export interface SectionRow {
  label: string;
  count: number;
  kind: string;
  detail: string;
  last: string | null;
  drill?: string | null;
  /** Detections' involved rows: how many rules matched this host or person. */
  rules?: number | null;
}

/** False while the window before is under 90% covered by the section's sources; `starts`:
 * then, when it will be covered (the server's one rule for "comparisons start"). */
export interface SectionHistory {
  compared: boolean;
  since: string | null;
  starts?: string | null;
}

/** The Microsoft 365 area (ADR-0038 section 5). Every query has `{from}` and `{to}`. */
export interface M365Overview {
  window: PageWindow;
  /** When the server computed these numbers (7-day view, refreshed in the background). */
  updated_at?: string | null;
  start: string;
  end: string;
  before: string;
  has_source: boolean;
  approved_set: boolean;
  history: SectionHistory;
  sign_ins: SectionKpi | null;
  /** Real failures only; `extra` is interrupted, expired, and other, not counted (D158). */
  failed: SectionKpi | null;
  /** Blocked by Conditional Access (53003), also in `failed`. */
  blocked?: SectionKpi | null;
  /** Of `failed.extra`, failures whose code is in no class. */
  failed_other?: number;
  outside: SectionKpi | null;
  risky: SectionKpi | null;
  consents: SectionKpi | null;
  admin_changes: SectionKpi | null;
  mail_security: SectionKpi | null;
  counts: { key: string; label: string; kpi: SectionKpi }[];
  outcome: {
    points: string[];
    succeeded: number[];
    interrupted: number[];
    failed: number[];
    expired?: number[];
    other?: number[];
    drill_succeeded: string;
    drill_interrupted: string;
    drill_failed: string;
    drill_expired?: string;
    drill_other?: string;
    /** Per point, the person and app with the most failed or interrupted sign-ins. */
    top_user?: string[];
    top_app?: string[];
  } | null;
  reasons: SectionRow[];
  outside_top: SectionRow[];
  apps: SectionRow[];
  lists: Record<"sign_ins" | "mail" | "dlp" | "consents" | "registrations" | "admin", string>;
  /** Microsoft 365 > Sign-ins by class and by who signed in (D158). */
  sign_in_lists?: Partial<Record<SignInClassFilter, Partial<Record<SignInMode, string>>>>;
}

export type SignInClassFilter = "failed" | "interrupted" | "expired" | "other" | "all";
export type SignInMode = "all" | "interactive" | "noninteractive";

export interface SignInCode {
  code: number;
  cls: string;
  label: string;
  /** The class in the shipped file; null when added on this install. */
  shipped: string | null;
}

/** How failed Entra sign-ins are counted on this install (D158). */
export interface SignInClasses {
  classes: string[];
  blocked_code: number;
  codes: SignInCode[];
  adjusted: SignInCode[];
}

export interface DashboardSections {
  window: PageWindow;
  start: string;
  end: string;
  /** Start of the window before. */
  before: string;
  buckets: string[];
  approved_set: boolean;
  has_public: boolean;
  /** When the GeoIP country file was installed; null without one. */
  geoip_date: string | null;
  /** Detections is absent because no rule is enabled: the page offers Enable rules. */
  no_rules?: boolean;
  /** When the server computed these numbers (7-day view, refreshed in the background). */
  updated_at?: string | null;
  identity: {
    failed: SectionKpi;
    outside: SectionKpi | null;
    inbox_rules: SectionKpi;
    consents: SectionKpi;
    role_grants: SectionKpi;
    ca_edits: SectionKpi;
    sign_ins: number;
    failed_trend: { points: string[]; counts: number[]; before: number[] };
    top_failing: SectionRow[];
    history: SectionHistory;
    /** Of `failed.extra`, failures whose code is in no class (D158). */
    failed_other?: number;
  } | null;
  attacks: {
    failures: SectionKpi;
    addresses: SectionKpi;
    countries: SectionKpi | null;
    vpn_outside: SectionKpi | null;
    has_vpn: boolean;
    by_host: SectionSeries[];
    top_sources: SectionRow[];
    history: SectionHistory;
  } | null;
  detections: {
    matches: SectionKpi;
    rules_matched: SectionKpi;
    hosts: SectionKpi;
    users: SectionKpi;
    by_rule: SectionSeries[];
    involved: SectionRow[];
    history: SectionHistory;
    /** Matched events by the highest rule level that matched each (critical to
     * informational, and "none"); they add up to `matches.value`. */
    by_top_level: Record<string, number>;
    /** Matches with no event time, in no count. */
    undated: number;
    /** The rules a run of which in the window kept only its first `kept_per_run` matches:
     * the card's counts are lower bounds (ADR-0058 question 17). */
    capped: string[];
    /** The same for the window before, which the changes compare against. */
    capped_before: string[];
    /** How many matches a rule run keeps (the server's `MAX_STORED_MATCHES`). */
    kept_per_run: number;
  } | null;
}

/** GET /api/overview (ADR-0008): read as the viewer, cached for a minute server side. */
export interface OverviewSourceHealth {
  source_id: string;
  state: SourceStatus["state"];
  /** When a record last arrived ("Last received"). */
  last_event_at: string | null;
  /** The newest time its events are dated, at most when they arrived: what "Quiet", "Idle",
   * and "No events for" count from. */
  newest_event_at?: string | null;
  files_waiting: number;
  records_skipped: number;
  error: string | null;
  /** Set while the source's quiet-source alert is firing (ADR-0014). */
  quiet_since?: string | null;
  /** The open source gap alert on this source: what the footer and Health count. */
  gap_alert?: string | null;
  /** Events received in the last 15 minutes, per minute (F55). */
  rate_per_min: number;
  /** server_events: events only when the server is used or probed; never quiet. */
  quiet_expected?: boolean;
  /** "Quiet is normal for up to N days" (D260), and whether the newest event is inside. */
  quiet_ok_days?: number | null;
  quiet_ok?: boolean;
  /** Healthy and silent now inside those days: Health says "Idle". */
  idle?: boolean;
  /** The one state Health and the Dashboard footer show (server-side, handoff item 4). */
  condition: SourceCondition;
  /** The source's problem as every page draws it (server-side), or none. */
  problem?: SourceProblem | null;
  /** Every file it lists is read by this other source: condition "shared". */
  read_by?: string | null;
}

export type SourceCondition =
  "healthy" | "quiet" | "gap" | "attention" | "error" | "paused" | "shared";
/** Unhealthy (an error, or a quiet watch firing) or needs attention: one server rule. */
export type SourceProblem = "unhealthy" | "attention";

/** A source and when it last sent; null when it never did. */
export interface SourceWait {
  source_id: string;
  /** In the quiet list: the newest dated event; as the longest wait: last received. */
  last_event_at: string | null;
}

/** "N of M healthy", counted once on the server for Health and the Dashboard. */
export interface SourceSummary {
  /** Every source; a paused one is in the total and never healthy, as Health counts. */
  total: number;
  healthy: number;
  /** Longest quiet first. */
  quiet: SourceWait[];
  /** Gaps in 24 hours on sources that are not quiet. */
  gaps: number;
  /** Over sources that are not quiet, leaving out sources with events only on a refusal. */
  longest_wait: SourceWait | null;
  /** Healthy sources silent inside their "Quiet is normal" days (D260). */
  idle?: number;
  /** Sources whose every file another source reads: not in the total, never a problem. */
  shared?: number;
}

/** Hours with nothing from a source that normally sends every hour (F55). */
export interface SourceGap {
  start: string;
  /** End of the last empty hour; null while the silence continues. */
  end: string | null;
  hours: number;
  ongoing: boolean;
  /** Every other readable source sent events in each of those hours. */
  others_flowing: boolean;
}

export interface OverviewDetection {
  kind: "rule" | "search";
  name: string;
  level: string | null;
  count: number;
  reason: string | null;
  started_at: string;
  run_id: string;
  schedule_id: string | null;
}

export interface OverviewTargetHealth {
  target_id: string;
  name: string;
  kind: string;
  consecutive_failures: number;
  failing: boolean;
  last_error: string | null;
}

export interface Overview {
  generated_at: string;
  hours: string[];
  volume: {
    source_id: string;
    counts: number[];
    /** Median of the same hour on up to 7 earlier days; null before 3 days of history. */
    typical: (number | null)[];
    marks: ("" | "busy" | "quiet")[];
    total: number;
    gaps: SourceGap[];
  }[];
  sources: OverviewSourceHealth[];
  detections: OverviewDetection[];
  paused: {
    schedule_id: string;
    name: string;
    kind: string;
    reason: string | null;
    /** Someone paused it themselves; otherwise the system did (D236). */
    by_person?: boolean;
  }[];
  alerts: { targets: OverviewTargetHealth[]; failed_deliveries: number } | null;
  events_24h: number;
  /** Full days of history before the window, at most 7 (F60). */
  history_days: number;
  /** The last 24 hours of the sources that have 7 full days. */
  events_compared_24h: number;
  /** Their average on the 7 earlier days; null until 7 full days exist. */
  events_usual_24h: number | null;
  /** Sources with under 7 days of data, left out of the comparison. */
  new_sources: string[];
  source_summary: SourceSummary;
  /** Damaged lake files moved aside: Health's notice row, a problem the rail's dot shows. */
  damaged_files?: number;
  /** How many rules are enabled: none, and the Dashboard's Detections says so at once. */
  rules_enabled?: number;
  /** With no rule enabled, the newest rule match kept on the viewer's sources (UTC). */
  rules_last_match?: string | null;
  /** A company egress is listed in Internal networks (else Attacks and access asks). */
  egress_listed?: boolean;
  /** Approved countries are set (else the strip's outside tile says Not set at once). */
  approved_set?: boolean;
}

function shapeHistory(h: unknown): SectionHistory {
  const x = (h ?? {}) as Partial<SectionHistory>;
  return { compared: Boolean(x.compared), since: x.since ?? null, starts: x.starts ?? null };
}

function shapeSeries(v: unknown): SectionSeries[] {
  return list<SectionSeries>(v).map((s) => ({ ...s, counts: list<number>(s.counts) }));
}

function shapeSections(d: DashboardSections): DashboardSections {
  const x = (d ?? {}) as Partial<DashboardSections>;
  const id = x.identity;
  const at = x.attacks;
  const det = x.detections;
  return {
    ...(x as DashboardSections),
    buckets: list<string>(x.buckets),
    identity: id
      ? {
          ...id,
          failed_trend: {
            points: list<string>(id.failed_trend?.points),
            counts: list<number>(id.failed_trend?.counts),
            before: list<number>(id.failed_trend?.before),
          },
          top_failing: list<SectionRow>(id.top_failing),
          history: shapeHistory(id.history),
        }
      : null,
    attacks: at
      ? {
          ...at,
          by_host: shapeSeries(at.by_host),
          top_sources: list<SectionRow>(at.top_sources),
          history: shapeHistory(at.history),
        }
      : null,
    detections: det
      ? {
          ...det,
          by_rule: shapeSeries(det.by_rule),
          involved: list<SectionRow>(det.involved),
          capped: list<string>(det.capped),
          capped_before: list<string>(det.capped_before),
          history: shapeHistory(det.history),
        }
      : null,
  };
}

function shapeOverview(o: Overview): Overview {
  const x = (o ?? {}) as Partial<Overview>;
  return {
    ...(x as Overview),
    hours: list(x.hours),
    volume: list<Overview["volume"][number]>(x.volume).map((v) => ({
      ...v,
      counts: list(v.counts),
      typical: list(v.typical),
      marks: list(v.marks),
      gaps: list(v.gaps),
    })),
    sources: list(x.sources),
    detections: list(x.detections),
    paused: list(x.paused),
  };
}

export default {
  overview: () => request<Overview>("/api/overview").then(shapeOverview),
  m365SignInClasses: () => request<SignInClasses>("/api/m365/signin-classes"),
  m365Overview: (window: PageWindow) =>
    request<M365Overview>(`/api/m365/overview?window=${window}&tz=${viewerZone()}`),
  dashboardSections: (window: PageWindow, part?: DashboardPart) =>
    request<DashboardSections>(
      `/api/dashboard/sections?window=${window}${part ? `&part=${part}` : ""}&tz=${viewerZone()}`,
    ).then(shapeSections),
  m365List: (
    name: keyof M365Overview["lists"],
    start: string,
    end: string,
    filter?: { cls: string; mode: string },
  ) => {
    const p = new URLSearchParams({ name, start, end, ...(filter ?? {}) });
    return request<QueryResult>(`/api/m365/list?${p.toString()}`);
  },
};
