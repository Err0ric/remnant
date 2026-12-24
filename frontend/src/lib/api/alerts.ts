import type { AiStatus } from "./ai";
import { post, queryString, request } from "./core";

/** One thing that fired and needs a decision (ADR-0037): a flagged schedule run, a rule run
 * with matches, an AI Watch item, or a gap on a source with Alert if quiet on. */
export type AlertKind = "schedule" | "rule" | "ai_watch" | "gap";

export interface AlertIds {
  count: number;
  ids: { product: string; alert_id: string }[];
}

export interface AlertEvents {
  columns: string[];
  rows: unknown[][];
  elapsed_ms: number;
}
/** ADR-0043 row 16. Stored reasons from before keep their value; `close_reason_label`
 * says how they read now. */
export type CloseReason = "expected" | "approved" | "false_positive" | "resolved";

export interface AlertEvent {
  at: string;
  user: string | null;
  action: "close" | "reopen";
  reason: string | null;
  /** How the reason reads now (stored reasons from before included). */
  reason_label?: string | null;
  note: string | null;
}

export interface AlertItem {
  item_id: string;
  kind: AlertKind;
  /** Schedule id, rule id, or source id, by kind. */
  subject: string;
  /** The run that fired (schedule and rule kinds). */
  ref_id: string | null;
  title: string;
  detail: string;
  why: string | null;
  count: number | null;
  sources: string[];
  range_start: string | null;
  range_end: string | null;
  created_at: string;
  state: "open" | "closed";
  closed_at: string | null;
  closed_by: string | null;
  close_reason: CloseReason | "muted" | "merged" | string | null;
  close_reason_label: string | null;
  note: string | null;
  /** The condition ended (a quiet source sending again); the item stays open. */
  resolved: string | null;
  /** The schedule whose run fired: its rows are that run's sample. */
  schedule_id: string | null;
  /** The one severity stored on the alert; every surface shows this field as given. */
  severity: "high" | "medium" | null;
  /** Who and which devices the rows that fired are about (ADR-0038 row 28). */
  people?: string[];
  devices?: string[];
  /** How many devices and addresses there were when `devices` was cut at 20; else null. */
  devices_total?: number | null;
  /** An AI Watch alert for a viewer without View people in AI usage (D242): its text
   * names no one, `people` is empty, and `people_hidden` is how many it is about. */
  masked?: boolean;
  people_hidden?: number;
  muted_until: string | null;
  history: AlertEvent[];
  /** The group (ADR-0043): one open alert per entity, rule, and day, with its repeats. */
  entity?: string | null;
  rule?: string | null;
  day?: string | null;
  last_seen?: string | null;
  changes?: string[];
  more_changes?: number;
  /** The closed alert this one follows: a vendor alert that rose after it was closed. */
  follows?: string | null;
  /** Raised or grown by a rule re-run over reparsed events (D241), with their time range. */
  late?: boolean;
  late_start?: string | null;
  late_end?: string | null;
  /** Server-built Logs SQL with {from} and {to} for a paste-site detection (ADR-0055 rule
   * 7): its contacts from the addresses and machines matched; else the page builds one. */
  drill?: string | null;
  /** AI service and MCP server alerts: the catalog status now; "unknown" for a service
   * the catalog does not list. */
  review_status?: AiStatus | "unknown" | null;
  /** Who used a device the alert names, from the hooks plugin records the viewer reads. */
  device_people?: DevicePerson[];
}

export interface DevicePerson {
  device: string;
  /** One person is attributed; several are possible, and none of them is picked. */
  level: "attributed" | "possible";
  /** Empty without View people in AI usage (D242); `count` stays. */
  people: string[];
  count: number;
  /** hooks_identities: two names on the host are one person in Identities. */
  how: "hooks" | "hooks_identities";
}

export interface AlertList {
  items: AlertItem[];
  open: number;
  /** Some open item read a source the viewer may not read: never counted or described
   * (owner, 2026-11-12). Always false for an admin. */
  restricted: boolean;
  muted: number;
  reasons: Record<CloseReason, string>;
  /** Open readable items by their stored severity; what the strip shows. */
  by_severity?: { high: number; medium: number; other: number };
  /** A Closed list: more alerts were closed in the window than the list holds. */
  capped?: boolean;
}

/** Open alerts as numbers only (the alert badge, the Dashboard's count). */
export type AlertCount = Pick<AlertList, "open" | "restricted" | "by_severity">;

/** The few open alerts a summary shows (Dashboard "Needs you", Health's newest): one item
 * per kind and subject, its newest. Only these lines are read, so only a line that names
 * someone is recorded as an AI view (owner, 2026-11-11). */
export interface AlertLines extends AlertCount {
  items: AlertItem[];
  /** item_id: open items of its kind and subject. */
  runs: Record<string, number>;
  /** Every kind and subject open and readable, shown or not. */
  groups: number;
  /** Sources with an open gap alert. */
  gap_sources: string[];
  /** Of `items`, the AI Watch ones still not reviewed: review tasks, after other alerts. */
  review?: string[];
}

/** Alert severity as the Queue counts it: "other" is no severity (shown as None). */
export type AlertSeverityKey = "high" | "medium" | "other";

export interface AlertSpread {
  /** Closes by a person in the range. */
  count: number;
  median_s: number | null;
  p90_s: number | null;
}

/** How alerts are handled (D261): numbers only, never an item, so not audited. */
export interface AlertMetrics {
  start: string;
  end: string;
  /** The install's zone, which the days are drawn in. */
  timezone: string;
  /** Overdue after this many days; alerts with no severity use `low`. */
  thresholds: { critical: number; high: number; medium: number; low: number };
  time_to_close: AlertSpread;
  time_to_close_by_severity: Record<AlertSeverityKey, AlertSpread>;
  /** Closed in the range by the server or with no close time kept: not in time to close. */
  closed_not_timed: number;
  days: { day: string; opened: number; closed: number }[];
  opened: number;
  /** `opened` by kind and by severity, each adding up to it (ADR-0058; not shown yet). */
  opened_by_kind: Record<AlertKind, number>;
  opened_by_severity: Record<AlertSeverityKey, number>;
  /** Of `opened`, the alerts open now. */
  opened_open: number;
  closed: number;
  open: number;
  open_by_severity: Record<AlertSeverityKey, number>;
  open_by_kind: Record<AlertKind, number>;
  overdue: number;
  overdue_by_severity: Record<AlertSeverityKey, number>;
  /** As AlertList.restricted: a flag, never a count (D243). */
  restricted: boolean;
}

export interface AlertMute {
  mute_id: string;
  kind: AlertKind;
  subject: string;
  title: string;
  until: string;
  created_by: string | null;
  created_at: string;
  /** False for a mute listed because it ended in the asked window. */
  active?: boolean;
  ended_at?: string | null;
}

export type AlertTargetKind = "email" | "slack" | "teams" | "webhook";

export interface EmailSettings {
  host: string;
  port: number;
  security: "starttls" | "tls" | "none";
  username?: string | null;
  from_addr: string;
  to_addrs: string[];
}

export interface AlertTarget {
  target_id: string;
  name: string;
  kind: AlertTargetKind;
  /** Host only, for recognition; never the URL or its token. */
  display: string;
  recipients: string[];
  failing: boolean;
  consecutive_failures: number;
  last_error: string | null;
  last_sent_at: string | null;
}

export interface AlertTargetInput {
  name: string;
  kind: AlertTargetKind;
  url?: string;
  email?: EmailSettings;
  password?: string;
}

export interface AlertDelivery {
  delivery_id: string;
  target_name: string | null;
  kind: string;
  status: "pending" | "sent" | "failed";
  attempts: number;
  next_attempt_at: string | null;
  last_error: string | null;
  created_at: string;
  sent_at: string | null;
}

export default {
  /** `closed`: only with state "closed", the window they were closed in (either side open). */
  alerts: (
    state: "open" | "closed" | "all" = "open",
    closed?: { from: Date | null; to: Date | null },
  ) =>
    request<AlertList>(
      `/api/alerts${queryString({
        state,
        closed_from: closed?.from?.toISOString(),
        closed_to: closed?.to?.toISOString(),
      })}`,
    ),
  /** Open alerts as numbers only, for counts: no item, so no AI view is recorded (D242). */
  alertCount: () => request<AlertCount>("/api/alerts/count"),
  /** Alerts > Handling (D261): numbers only, so no AI view is recorded. */
  alertMetrics: (bounds: { start?: string; end?: string }) =>
    request<AlertMetrics>(`/api/alerts/metrics${queryString(bounds)}`),
  /** Only the open alert lines a summary shows, most severe or newest first. */
  alertLines: (limit: number, by: "severity" | "newest" = "severity") =>
    request<AlertLines>(`/api/alerts/lines?limit=${limit}&by=${by}`),
  /** AI Watch alerts whose service or MCP server is still not reviewed, closed included. */
  unreviewedAlerts: () => request<AlertList>("/api/alerts?state=all&unreviewed=true"),
  alert: (id: string) => request<AlertItem>(`/api/alerts/${encodeURIComponent(id)}`),
  /** An external alert item's vendor alert IDs, oldest first, a page at a time (D228). */
  alertIds: (id: string, offset = 0, limit = 50) =>
    request<AlertIds>(
      `/api/alerts/${encodeURIComponent(id)}/alert-ids?offset=${offset}&limit=${limit}`,
    ),
  /** An external alert item's own events, newest first: a server-built query (rule 13). */
  alertEvents: (id: string, offset = 0, limit = 100) =>
    request<AlertEvents>(
      `/api/alerts/${encodeURIComponent(id)}/events?offset=${offset}&limit=${limit}`,
    ),
  closeAlert: (
    id: string,
    reason: CloseReason,
    note: string | null,
    reviewStatus: "approved" | "not_approved" | null = null,
  ) =>
    request<AlertItem>(
      `/api/alerts/${encodeURIComponent(id)}/close`,
      post(reviewStatus ? { reason, note, review_status: reviewStatus } : { reason, note }),
    ),
  reopenAlert: (id: string) =>
    request<AlertItem>(`/api/alerts/${encodeURIComponent(id)}/reopen`, post({})),
  closeAlerts: (ids: string[], reason: CloseReason, note: string | null) =>
    request<{ closed: string[]; skipped: Record<string, string> }>(
      "/api/alerts/close",
      post({ item_ids: ids, reason, note }),
    ),
  muteAlert: (id: string, days: 7 | 30) =>
    request<AlertItem>(`/api/alerts/${encodeURIComponent(id)}/mute`, post({ days })),
  /** Mutes in force; with a window, also those that ended in it (`active` false). */
  alertMutes: (span?: { from: Date | null; to: Date | null }) =>
    request<AlertMute[]>(
      `/api/alerts/mutes${queryString({
        // With a window (even one open on both sides): the mutes that ended in it too.
        ended: span ? "true" : undefined,
        from: span?.from?.toISOString(),
        to: span?.to?.toISOString(),
      })}`,
    ),
  unmuteAlert: (muteId: string) =>
    request<void>(`/api/alerts/mutes/${encodeURIComponent(muteId)}`, { method: "DELETE" }),
  alertTargets: () => request<AlertTarget[]>("/api/alert-targets"),
  createAlertTarget: (body: AlertTargetInput) =>
    request<AlertTarget & { signing_key: string | null }>("/api/alert-targets", post(body)),
  deleteAlertTarget: (id: string) =>
    request<void>(`/api/alert-targets/${encodeURIComponent(id)}`, { method: "DELETE" }),
  testAlertTarget: (id: string) =>
    request<{ ok: boolean; detail: string }>(`/api/alert-targets/${encodeURIComponent(id)}/test`, {
      method: "POST",
    }),
  scheduleDeliveries: (id: string) =>
    request<AlertDelivery[]>(`/api/schedules/${encodeURIComponent(id)}/deliveries`),
  personAlerts: (person: string) =>
    request<AlertList>(`/api/alerts?state=all&person=${encodeURIComponent(person)}`),
};
