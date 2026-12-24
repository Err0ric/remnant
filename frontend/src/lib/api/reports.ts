import type { AiStatus, FailingJob } from "./ai";
import { request } from "./core";

/** One section's words as the server renders them from the stored figures (ADR-0058 row 9). */
export interface ReportSection {
  key: string;
  title: string;
  sentences: string[];
  /** What may make its numbers low, and how far back the flags look. */
  notes: string[];
  /** "How this is counted". */
  counted: string;
  /** The funnel's month before, by figure key. */
  changes: Record<string, string>;
}

export interface ReportSourceMonth {
  source_id: string;
  events: number;
  silences: { start: string; end: string; hours: number; judged: boolean }[];
  sent_nothing: boolean;
  hours_with_events: number | null;
  added_in_month: boolean;
  quiet_is_normal: boolean;
  /** Marked "Quiet is normal for up to N days" (D260); absent in reports made before it. */
  quiet_ok_days?: number | null;
}

export interface ReportSession {
  service_id: string;
  service: string;
  kind: string;
  /** Each scored flag with its points. */
  flags: Record<string, number>;
  score: number;
  /** Its last active day in the install's zone. */
  day: string;
}

/** The stored figures (`search/report.py::Figures`), the parts the document draws. */
export interface ReportFigures {
  start: string;
  next: string;
  timezone: string;
  generated_at: string;
  sources: string[];
  restricted: boolean;
  detections: {
    events: number;
    matches: number;
    rules: number;
    by_top_level: Record<string, number>;
    busiest: [string, number][];
    undated: number;
    /** Rules a run of which kept only part: the counts are floors ("at least"). */
    capped: string[];
    kept_per_run: number;
    rules_on: number;
    sources: string[];
  };
  alerts: {
    opened: number;
    opened_by_kind: Record<string, number>;
    opened_open: number;
    closed: number;
    open: number;
    overdue: number;
  };
  ai: {
    people: number;
    devices: number;
    services: {
      service_id: string | null;
      name: string;
      status: AiStatus | null;
      events: number;
      people: number;
      devices: number;
    }[];
    approval: Record<string, { services: number; people: number; devices: number }>;
    days: { day: string; events: number; people: number; flagged: number }[];
    sensitive: number;
    sessions: ReportSession[];
    cut: boolean;
    total_rows: number;
    newest: number;
    /** The counts may be low: "at least". */
    panels_cut: boolean;
    sources: string[];
  };
  health: {
    months: ReportSourceMonth[];
    events: number;
    /** When "sending normally" was read: the generation time, not the month. */
    as_of: string;
    total: number;
    healthy: number;
    removed: boolean | null;
    sources: string[];
  };
}

/** One stored Monthly report as the list gives it (`ReportRow`). */
export interface ReportRow {
  report_id: string;
  /** YYYY-MM in `timezone`, the install's zone. */
  month: string;
  timezone: string;
  author: string | null;
  generated_at: string;
  sources: string[];
  template_version: number;
}

/** Why last month's report cannot be generated now (`why_off`), in the server's words. */
export interface ReportOff {
  reason: "zone" | "not_open" | "busy" | "recalculating" | "no_source" | "not_whole";
  detail: string;
  opens_at: string | null;
  not_whole: {
    source_id: string;
    reason: string;
    days: number;
    kept_from: string | null;
    raised_on: string | null;
  }[];
}

/** "Make the report each month" (ADR-0058 row 19): who it runs as and how last month's run
 * stands. `failure` is the record Health lists under "Background checks failing". */
export interface MonthlyRun {
  /** The Admin it runs as; null when off or when that account is gone. */
  owner: string | null;
  /** Last month, YYYY-MM. */
  month: string;
  state: "off" | "waiting" | "made" | "failing";
  /** Waiting: why, in the server's words. */
  detail: string | null;
  report_id: string | null;
  failure: FailingJob | null;
  /** When the run makes last month's report, and the install's zone it is said in. */
  opens_at: string | null;
  timezone: string;
}

/** GET /api/reports: the reports the caller may read, newest month first (ADR-0058 row 12). */
export interface ReportList {
  reports: ReportRow[];
  /** Another report read a source the caller may not read (D243: never a count). */
  restricted: boolean;
  /** The caller's sources that keep fewer than 38 days (decision row 3). */
  keeps_fewer: string[];
  /** The caller's sources set up now, which `keeps_fewer` is judged over. */
  sources: string[];
  generate: {
    /** Last month, the one Generate offers. */
    month: string;
    /** The caller's role generates (Admin, Analyst). */
    allowed: boolean;
    off: ReportOff | null;
  };
  /** Admins only. */
  monthly_run: MonthlyRun | null;
}

/** GET /api/reports/{id}: one stored Monthly report, read from its row (ADR-0058 row 13). */
export interface Report extends ReportRow {
  figures: ReportFigures;
  text: { version: number; header: string[]; sections: ReportSection[] };
  sha256: string;
  hash_prefix: string;
  /** The fewest days a source it read keeps now (null: none is set up now). */
  keep_days: number | null;
  flag_labels: Record<string, string>;
}

export default {
  report: (id: string) => request<Report>(`/api/reports/${encodeURIComponent(id)}`),
  reports: () => request<ReportList>("/api/reports"),
  /** One `report.print` audit row (ADR-0058 row 16), posted from the page's `beforeprint`. */
  printReport: (id: string) =>
    request<void>(`/api/reports/${encodeURIComponent(id)}/print`, { method: "POST" }),
  /** Admins: switch the monthly run on (as the caller) or off; audited. */
  switchMonthlyRun: (on: boolean) =>
    request<MonthlyRun>("/api/reports/monthly-run", {
      method: "PUT",
      body: JSON.stringify({ on }),
    }),
  /** The request names a month only; the server reads the caller's own view (rule 13). */
  generateReport: (month: string) =>
    request<ReportRow>("/api/reports", { method: "POST", body: JSON.stringify({ month }) }),
};
