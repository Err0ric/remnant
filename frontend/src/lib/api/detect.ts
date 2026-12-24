import { patch, post, put, request } from "./core";
import type { Cell } from "./search";

export interface SigmaRule {
  rule_id: string;
  title: string;
  /** "" when the rule names none; shown as "author not stated" (DRL 1.1). */
  author: string;
  level: string;
  status: string;
  product: string | null;
  service: string | null;
  category: string | null;
  tags: string[];
  path: string;
  enabled: boolean;
  sha256: string;
  import_id: string;
  updated_at: string;
}

/** As listed: plus the sources a run would read for this caller (empty: no data). */
export interface SigmaRuleListed extends SigmaRule {
  source_ids: string[];
}

/** A disabled rule that compiles now and would run on a source the caller may read. */
export interface SigmaRuleRecommended extends SigmaRuleListed {
  attack_tags: string[];
}

export interface SigmaRuleDetail extends SigmaRule {
  yaml: string;
}

export interface RuleRefusal {
  path: string;
  reason: string;
}

export interface RuleImportReport {
  import_id: string;
  path: string;
  files: number;
  accepted: number;
  new_rules: number;
  updated: number;
  unchanged: number;
  refused: number;
  /** Not usable rule files: unsafe names, too large, malformed, duplicate ids. */
  skipped?: number;
  /** Rules that do not compile with the current pipeline. */
  not_compiling?: number;
  truncated: boolean;
  refusals: RuleRefusal[];
}

/** The pinned SigmaHQ core release the server can download on an admin's click (D211). */
export interface SigmaHqRelease {
  release: string;
  asset: string;
  sha256: string;
  url: string;
  max_upload_bytes: number;
}

export interface RuleRun {
  run_id: string;
  rule_id: string;
  sha256: string;
  title: string;
  author: string;
  level: string;
  started_by: string;
  started_at: string;
  range_start: string;
  range_end: string;
  status: "ok" | "no_data" | "failed";
  match_count: number;
  matches_stored: number;
  elapsed_ms: number;
  sources_in_scope: string[];
  error: string | null;
}

export interface RuleMatch {
  event_id: string;
  event_time: string | null;
  source_id: string;
}

export type ThresholdKind = "above" | "below" | "change_pct";

export interface ScheduleRunSummary {
  run_id: string;
  started_at: string;
  range_start: string | null;
  range_end: string | null;
  status: "ok" | "failed" | "paused";
  /** The viewer may not read every source this run read: no numbers or rows are shown. */
  restricted: boolean;
  row_count: number | null;
  elapsed_ms: number | null;
  sources_in_scope: string[];
  flagged: boolean;
  flag_reason: string | null;
  error: string | null;
  rule_run_id: string | null;
  /** A drop to zero right after a source this run read changed parser (F36). */
  parser_change?: string | null;
  /** The first run after the schedule's definition changed says what changed (F37). */
  definition_change?: string | null;
  /** The panel's number for this run (ADR-0034); null when its column was not in the result. */
  headline?: string | null;
}

export interface ScheduleRunDetail extends ScheduleRunSummary {
  columns: string[];
  sample: Cell[][];
  truncated: boolean;
}

export interface Schedule {
  schedule_id: string;
  kind: "search" | "rule";
  target_id: string;
  name: string;
  owner_id: string;
  mine: boolean;
  shared: boolean;
  cron: string;
  lookback_minutes: number | null;
  params: Record<string, string | number | boolean>;
  threshold_kind: ThresholdKind | null;
  threshold_value: number | null;
  paused: boolean;
  paused_reason: string | null;
  next_run_at: string | null;
  last_run_at: string | null;
  created_at: string;
  /** Newest first, up to 30. */
  recent: ScheduleRunSummary[];
  target_ids: string[];
  /** Dashboard panel width and view, set by the owner or an admin. */
  panel_width?: "third" | "half" | "full";
  panel_view?: "table" | "bars";
  /** The panel's number (ADR-0034): row count, or sum, count distinct, or first value of a
   * result column, with a label. */
  headline_kind?: HeadlineKind;
  headline_column?: string | null;
  headline_label?: string | null;
}

export type HeadlineKind = "rows" | "sum" | "distinct" | "first";
export type PanelSize = "tile" | "third" | "half" | "full";

export interface DashboardPanel {
  schedule_id: string;
  section: string;
  position: number;
  size: PanelSize;
  view: "table" | "bars";
}

/** One of the viewer's pins for the rail's Pinned region (D259), listed only while the
 * viewer may open its target. */
export interface Pin {
  kind: "search" | "dashboard";
  id: string;
  name: string;
}

/** A named dashboard (ADR-0034): personal or shared, with its panels and the flagged runs
 * that were acknowledged (schedule id to run id). */
export interface Dashboard {
  dashboard_id: string;
  name: string;
  owner_id: string;
  mine: boolean;
  shared: boolean;
  can_edit: boolean;
  panels: DashboardPanel[];
  acks: Record<string, string>;
  /** Section names in their stored order; a panel's section "" is no section. */
  sections: string[];
  updated_at: string;
}

/** The whole arrangement of a dashboard: sections in order, each with its panels in order. */
export type DashboardLayout = { name: string; schedule_ids: string[] }[];

export interface ScheduleInput {
  kind: "search" | "rule";
  target_id: string;
  name?: string;
  cron: string;
  lookback_minutes?: number | null;
  shared?: boolean;
  threshold_kind?: ThresholdKind | null;
  threshold_value?: number | null;
  target_ids?: string[];
  /** The dashboard its panel goes on; by default the creator's first one. */
  dashboard_id?: string;
  panel_size?: PanelSize;
  panel_view?: "table" | "bars";
  /** False: no dashboard panel (many rules scheduled at once, F58). */
  add_panel?: boolean;
}

export interface ScheduleUpdate {
  name?: string;
  cron?: string;
  shared?: boolean;
  paused?: boolean;
  target_ids?: string[];
  panel_width?: "third" | "half" | "full";
  panel_view?: "table" | "bars";
  headline_kind?: HeadlineKind;
  /** "" clears it. */
  headline_column?: string;
  headline_label?: string;
  /** 0 clears the range (since the last run). */
  lookback_minutes?: number;
  /** "none" clears the threshold. */
  threshold_kind?: ThresholdKind | "none";
  threshold_value?: number;
  /** A new definition (F37): history is kept and the next run notes the change. */
  kind?: "search" | "rule";
  target_id?: string;
  params?: Record<string, string | number | boolean>;
}

export default {
  schedules: () => request<Schedule[]>("/api/schedules"),
  createSchedule: (body: ScheduleInput) => request<Schedule>("/api/schedules", post(body)),
  dashboards: () => request<Dashboard[]>("/api/dashboards"),
  pins: () => request<Pin[]>("/api/pins"),
  pin: (kind: Pin["kind"], id: string) =>
    request<Pin[]>(`/api/pins/${kind}/${encodeURIComponent(id)}`, { method: "PUT" }),
  unpin: (kind: Pin["kind"], id: string) =>
    request<void>(`/api/pins/${kind}/${encodeURIComponent(id)}`, { method: "DELETE" }),
  createDashboard: (name: string, shared = false) =>
    request<Dashboard>("/api/dashboards", post({ name, shared })),
  updateDashboard: (id: string, body: { name?: string; shared?: boolean }) =>
    request<Dashboard>(`/api/dashboards/${encodeURIComponent(id)}`, patch(body)),
  deleteDashboard: (id: string) =>
    request<void>(`/api/dashboards/${encodeURIComponent(id)}`, { method: "DELETE" }),
  setPanel: (
    id: string,
    scheduleId: string,
    body: { section?: string; position?: number; size?: PanelSize; view?: "table" | "bars" },
  ) =>
    request<Dashboard>(
      `/api/dashboards/${encodeURIComponent(id)}/panels/${encodeURIComponent(scheduleId)}`,
      put(body),
    ),
  removePanel: (id: string, scheduleId: string) =>
    request<void>(
      `/api/dashboards/${encodeURIComponent(id)}/panels/${encodeURIComponent(scheduleId)}`,
      { method: "DELETE" },
    ),
  setLayout: (id: string, sections: DashboardLayout) =>
    request<Dashboard>(`/api/dashboards/${encodeURIComponent(id)}/layout`, put({ sections })),
  renameSection: (id: string, oldName: string, newName: string) =>
    request<Dashboard>(
      `/api/dashboards/${encodeURIComponent(id)}/sections`,
      patch({ old: oldName, new: newName }),
    ),
  updateSchedule: (id: string, body: ScheduleUpdate) =>
    request<Schedule>(`/api/schedules/${encodeURIComponent(id)}`, patch(body)),
  deleteSchedule: (id: string) =>
    request<void>(`/api/schedules/${encodeURIComponent(id)}`, { method: "DELETE" }),
  runSchedule: (id: string) =>
    request<ScheduleRunDetail>(`/api/schedules/${encodeURIComponent(id)}/run`, { method: "POST" }),
  scheduleRun: (id: string, runId: string) =>
    request<ScheduleRunDetail>(
      `/api/schedules/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}`,
    ),
  rules: () => request<SigmaRuleListed[]>("/api/rules"),
  recommendedRules: () => request<SigmaRuleRecommended[]>("/api/rules/recommended"),
  rule: (id: string) => request<SigmaRuleDetail>(`/api/rules/${encodeURIComponent(id)}`),
  importRules: (path: string) => request<RuleImportReport>("/api/rules/import", post({ path })),
  sigmaHqRelease: () => request<SigmaHqRelease>("/api/rules/sigmahq"),
  importSigmaHq: () => request<RuleImportReport>("/api/rules/import/sigmahq", post({})),
  importRulesZip: (file: Blob) =>
    request<RuleImportReport>("/api/rules/import/upload", { method: "POST", body: file }),
  setRulesEnabled: (ruleIds: string[], enabled: boolean) =>
    request<{ changed: number }>("/api/rules/enabled", post({ rule_ids: ruleIds, enabled })),
  runRule: (id: string, start: string, end: string) =>
    request<RuleRun>(`/api/rules/${encodeURIComponent(id)}/run`, post({ start, end })),
  ruleRuns: () => request<RuleRun[]>("/api/rules/runs"),
  ruleMatches: (runId: string) =>
    request<RuleMatch[]>(`/api/rules/runs/${encodeURIComponent(runId)}/matches`),
  refusalRule: () =>
    request<{ enabled: boolean; threshold: number; window_minutes: number }>(
      "/api/rules/builtin/refusals",
    ),
  setRefusalRule: (body: { enabled: boolean; threshold: number }) =>
    request<{ enabled: boolean; threshold: number; window_minutes: number }>(
      "/api/rules/builtin/refusals",
      { method: "PUT", body: JSON.stringify(body) },
    ),
};
