import { list, post, put, queryString, request, requestText, viewerZone } from "./core";

/** AI usage (ADR-0015). */
export type AiStatus = "approved" | "not_approved" | "unreviewed";

export interface AiService {
  id: string;
  name: string;
  vendor: string;
  kind: string;
  domains: string[];
  status: AiStatus;
  custom: boolean;
  note: string;
  /** The most sensitive data allowed to the service (ADR-0020 row 4). */
  data_level?: DataLevel | null;
}

/** One row of AI usage Activity (ADR-0054, D283): a Claude Code session, or Activity by
 * hour (one service, one person or device, split where 30 minutes pass with none). */
export interface AiActivityRow {
  /** A Claude Code session, Activity by hour (D283), a Copilot conversation (D284), or a
   * Browser row, the browser extension's own report (ADR-0056 row 6). */
  kind: "session" | "hourly" | "copilot" | "browser";
  key: string;
  /** The machine, or "Hidden", when `masked` (D242). */
  person: string | null;
  device: string | null;
  service_id: string;
  service: string;
  status: AiStatus;
  /** Events, or tool calls for a session. */
  activity: number;
  first: string;
  last: string;
  sources: string[];
  /** Scored flags, in the server's order; their labels and points are in the answer. */
  flags: string[];
  /** Shown, not scored: "personal_account", "blocked", "jailbreak", "xpia". */
  chips: string[];
  score: number;
  session_id: string | null;
  /** Where an Activity by hour row's hours were read from, for its events in Logs. */
  addresses: string[];
  machines: string[];
  /** More addresses or machines than the drill names: Logs shows the first 50 of each. */
  seen_cut: boolean;
  /** A Copilot conversation's app (Word, Teams), its thread, and the resources it read. */
  app_host?: string | null;
  thread_id?: string | null;
  resources?: number | null;
  /** A Browser row's counts: active seconds, prompts, uploads, and pastes with their
   * characters or bytes; never text or file names. */
  active_seconds?: number | null;
  prompts?: number | null;
  prompt_chars?: number | null;
  uploads?: number | null;
  upload_bytes?: number | null;
  pastes?: number | null;
  paste_chars?: number | null;
  /** How an Activity by hour row's person was found (ADR-0048 C1, L1 to L5); null on the
   * other kinds. `how` firewall or log: the row's own user; else the kind of the match,
   * from `at` (its start) in `source`. Without View people in AI usage `possible` is empty
   * and `possible_count` stays. */
  level?: "attributed" | "possible" | "none" | null;
  how?: "firewall" | "log" | "vpn" | "userid" | "logon" | "signin" | null;
  at?: string | null;
  source?: string | null;
  /** No end was seen: held until `assumed_until` by its cap (T3). */
  assumed?: boolean;
  assumed_until?: string | null;
  /** A User-ID mapping more than an hour old at the row's first event (T4). */
  older?: boolean;
  possible?: string[];
  possible_count?: number | null;
  reason?: "handover" | "partial" | "several" | null;
  /** The address the match was made for, to look up from `lookup_from` to `last`. */
  lookup_ip?: string | null;
  /** The first event of the hour the match was made for (ADR-0048 B8). */
  lookup_from?: string | null;
  masked: boolean;
}

export interface AiActivity {
  start: string;
  end: string;
  days: { day: string; events: number; people: number; flagged: number; before: number }[];
  services: {
    service_id: string | null;
    name: string;
    status: AiStatus | null;
    events: number;
    people: number;
    devices: number;
  }[];
  approval: Record<AiStatus, { services: number; people: number; devices: number }>;
  rows: AiActivityRow[];
  /** More rows than the table lists: it lists the newest. */
  cut: boolean;
  /** Every row of the range, listed or not: the cut note's "of N" (owner, 2026-12-06). */
  total_rows: number;
  /** The working hours in force ("Mon, Tue, Wed, Thu, Fri, 08:00 to 18:00 (UTC)"). */
  hours: string;
  labels: Record<string, string>;
  points: Record<string, number>;
  sources: string[];
  /** The panels reached their row limit and may undercount. */
  panels_cut: boolean;
  /** Sensitive-data signals sent to Claude Code in the window (the AI Watch card's rule). */
  sensitive: number;
  /** Activity by hour rows of the range whose person is only possible, listed or not,
   * counted apart from people (ADR-0048 C6). */
  possible_rows?: number;
  recalculating?: boolean;
  /** People over every service in the window, one person on two services once (ADR-0058). */
  people: number;
  /** Devices seen with no person matched, never added to `people`. */
  devices: number;
}

export interface AiMcpRule {
  pattern: string;
  status: "approved" | "not_approved";
  note: string;
  updated_at: string;
  updated_by: string | null;
}

export interface AiWatch {
  enabled: boolean;
  include_unreviewed: boolean;
  sensitive: boolean;
  target_ids: string[];
  updated_at: string | null;
  updated_by: string | null;
  /** Alert when an AI agent changes (ADR-0020 row 3). */
  agents?: boolean;
  /** Working hours for AI usage's After hours flag (D283): days (0 is Monday), "HH:MM". */
  work_days: number[];
  work_start: string;
  work_end: string;
  /** The install's time zone, which the working hours are in. */
  timezone: string;
  /** Each detection's switch and settings (ADR-0055). */
  detections: AiDetections;
}

/** AI Watch's detections (ADR-0055 rules 5 to 7): on or off, and each one's settings. */
export interface AiDetections {
  mcp_failures: boolean;
  failures: number;
  minutes: number;
  session_tokens: boolean;
  /** Input and output tokens in one session, without cache reads and writes. */
  tokens: number;
  paste_site: boolean;
  paste_domains: string[];
  copilot_jailbreak: boolean;
  copilot_xpia: boolean;
  copilot_label: boolean;
  /** Sensitivity label ids that raise rule 3; none chosen keeps it off. */
  labels: string[];
  copilot_connector: boolean;
  /** Allowed plugin and agent ids: Microsoft's own (BingWebSearch) and approved ones. */
  connectors: string[];
}

export type DataLevel = "public" | "internal" | "confidential";

/** A background job failing right now (owner, 2026-11-03); `detail` for admins only. */
export interface FailingJob {
  job: string;
  since: string;
  last_at: string;
  count: number;
  detail: string | null;
  /** The safe message alone, without the error class (admins). */
  message?: string | null;
  /** The job's own fields; the monthly run: month, reason (a code), stopped ("true"). */
  extra?: Record<string, string>;
}

export interface WatchStep {
  step: "events" | "agents" | "detections" | "review";
  ok: boolean;
  detail: string | null;
}

/** An agent session from the hooks plugin (ADR-0026). */
export interface AgentSession {
  /** The same on every row: the window's sessions, and those with a step, before the cap
   * of 100, so the list can say "100 of 300" (PR 639 review). */
  total?: number;
  with_steps?: number;
  session_id: string;
  person: string | null;
  machine: string | null;
  started: string;
  last: string;
  prompts: number;
  tool_calls: number;
  tools: string[];
  hosts: string[];
  stopped: boolean;
  failed?: number;
  /** ended: a stop record; idle: no record for the idle time and no stop; open. */
  state?: "ended" | "idle" | "open";
  /** The three most used tools, most first. */
  top_tools?: string[];
  /** Distinct paths the session's tools touched. */
  files?: number;
  /** Tool calls with no result (blocked, interrupted, or still running). */
  unanswered?: number;
  /** "Blocked or failed call" (D188): failed calls, plus calls with no result once the
   * session is not open. Counted by the server, one rule for every page. */
  blocked: number;
  /** MCP servers first used in this session (within the range). */
  new_mcp?: string[];
  /** The Claude account the plugin reported; with `masked` the machine (or "Hidden"). */
  account?: string | null;
  /** No View people in AI usage (D242): `person` and `account` show the machine. */
  masked?: boolean;
}

/** ADR-0030 amendment: a Claude account the hooks plugin reported, and its tier. */
export type AccountTier =
  "company_confirmed" | "company_reported" | "company_unconfirmed" | "personal" | "not_checked";

export interface AgentAccount {
  /** With `AgentAccounts.masked`, the first device (or "Hidden"), and `os_users` is empty. */
  email: string | null;
  /** A stable row key that is never a hidden name. */
  key?: string;
  tier: AccountTier;
  account_from: string | null;
  devices: string[];
  os_users: string[];
  sessions: number;
  first_seen: string | null;
  last_seen: string | null;
  evidence: string;
}

export interface AgentAccounts {
  days: number;
  domains_set: boolean;
  has_signins: boolean;
  rows: AgentAccount[];
  counts: Record<AccountTier, number>;
  /** No View people in AI usage (D242): accounts show devices. Counts are the same. */
  masked?: boolean;
}

export type InventoryType = "service" | "agent" | "mcp" | "claude_account" | "m365_app";

export interface InventoryItem {
  type: InventoryType;
  key: string;
  name: string;
  status: AiStatus | null;
  people: number;
  devices: number | null;
  first_seen: string | null;
  last_seen: string | null;
  where: string[];
  excluded: { reason: string; by: string; at: string } | null;
  /** A Claude account's tier and the evidence behind it (ADR-0054 row 8). */
  tier?: AccountTier | null;
  evidence?: string | null;
}

export interface AiInventory {
  days: number;
  items: InventoryItem[];
  sources_in_scope: string[];
  /** No View people in AI usage (D242): agents show machines, never owners' names. */
  masked?: boolean;
  /** Active items still unreviewed: the server's one "to review" number (D258). */
  to_review?: number;
  /** Active items marked Not approved, by the same server rule. */
  not_approved?: number;
  /** Organization email domains are set, so a Claude account can be a company account. */
  domains_set: boolean;
  recalculating?: boolean;
}

export interface SessionStep {
  time: string;
  event: string;
  role: string | null;
  tool: string | null;
  mcp_server: string | null;
  mcp_tool: string | null;
  path: string | null;
  web_host: string | null;
  program: string | null;
  prompt_chars: number | null;
  input_chars: number | null;
  output_chars: number | null;
  event_id: string;
  /** Delivered this many seconds after it happened (the plugin's offline queue). */
  late_s?: number | null;
  /** Derived on the server from the record (app.ai.sessions.step_type); never stored. */
  type?: "prompt" | "tool_call" | "tool_result" | "file_access" | "access" | "other";
  /** False for Claude Code bookkeeping (D186): never a failed or unanswered call. */
  counted?: boolean;
}

/** One person's AI activity (D189): metadata only, from the caller's sources. */
export interface PersonAiCount {
  name: string;
  n: number;
}

export interface PersonAiFlag {
  kind: "personal_account" | "failed_calls" | "outside_folder" | "shell" | "new_mcp";
  text: string;
  count: number;
  examples: string[];
}

export interface PersonAi {
  person: string;
  start: string;
  end: string;
  accounts: AgentAccount[];
  devices: string[];
  services: { service_id: string; name: string; events: number; last_seen: string | null }[];
  sessions: {
    session_id: string;
    machine: string | null;
    started: string;
    last: string;
    summary: string;
    /** The Sessions list row's `blocked`: "Blocked or failed call". */
    blocked: number;
  }[];
  tools: PersonAiCount[];
  files: PersonAiCount[];
  commands: PersonAiCount[];
  domains: PersonAiCount[];
  mcp: PersonAiCount[];
  flags: PersonAiFlag[];
  cut: boolean;
}

export interface SessionTimeline {
  session_id: string;
  /** With `masked`, the machine (or "Hidden"), D242. */
  person: string | null;
  machine: string | null;
  steps: SessionStep[];
  masked?: boolean;
}

/** One session in numbers, counted by the server over the whole session (BACKLOG P1). */
export interface SessionSummary {
  session_id: string;
  /** With `masked`, the machine (or "Hidden"), D242; so is `account`. */
  person: string | null;
  machine: string | null;
  account: string | null;
  started: string;
  last: string;
  length_s: number;
  state: "ended" | "idle" | "open";
  prompts: number;
  tool_calls: number;
  failed: number;
  /** Tool calls with no result: blocked, interrupted, or still running. */
  unanswered: number;
  /** "Blocked or failed call", as `AgentSession.blocked`. */
  blocked: number;
  /** Null when no token metrics arrived for this session: "Not reported", never 0. */
  tokens_in: number | null;
  tokens_out: number | null;
  files: number;
  files_outside: number;
  new_mcp: string[];
  types: Record<NonNullable<SessionStep["type"]>, number>;
  steps: number;
  /** The steps list stops before the session's end. */
  steps_cut: boolean;
  /** The session's records for Logs, the window as placeholders (server-built). */
  sql: string;
  masked: boolean;
}

/** AI Watch on the Dashboard (ADR-0035 rows 10, 12, 13). */
export interface AiWatchCard {
  key: "services" | "people" | "agents" | "consent" | "sensitive";
  label: string;
  value: number | null;
  previous: number | null;
  context: string;
  /** "a Microsoft 365 source": the install has none. */
  needs: string | null;
  restricted: boolean;
  /** People card: devices or addresses with no person matched, never added to `value`. */
  devices?: number | null;
  /** Services not yet approved: those still not reviewed, and those marked Not approved. */
  unreviewed?: number | null;
  not_approved?: number | null;
  /** Consent card: attempts a policy blocked, never added to `value`. */
  blocked?: number | null;
  blocked_context?: string;
  /** Search SQL for the rows behind the card and behind `blocked` (consent card). */
  rows_sql?: string | null;
  blocked_sql?: string | null;
  /** ADR-0039 templates with `{from}` and `{to}`. */
  drill?: string | null;
  drill_before?: string | null;
  devices_drill?: string | null;
  blocked_drill?: string | null;
}

export interface AiWatchDay {
  day: string;
  approved: number;
  unreviewed: number;
  not_approved: number;
}

export interface AiWatchSummary {
  days: number;
  /** When the server computed these numbers (7-day view, refreshed in the background). */
  updated_at?: string | null;
  /** False while AI use was seen for under 90% of the period before; `since`: first use. */
  compared?: boolean;
  since?: string | null;
  /** While not compared: when comparisons start. */
  starts?: string | null;
  /** Start of the period before; and AI use per service for one chart day. */
  before?: string;
  chart_drill?: string | null;
  /** AI services with any use in the period, whatever their review status. */
  services_in_use?: number;
  /** Days whose people are still being rebuilt, of the days read from the rollup. */
  people_pending_days?: number;
  people_days?: number;
  /** The corrected daily AI summary is still being built (D294). */
  recalculating?: boolean;
  start: string;
  end: string;
  cards: AiWatchCard[];
  chart: AiWatchDay[];
  top: {
    service_id: string;
    name: string;
    status: AiStatus;
    people: number;
    machines: number;
    events: number;
    first_seen: string | null;
    last_seen: string | null;
  }[];
  sources: string[];
  /** First seen in the last 24 hours, from the data, never from a review decision. */
  new: {
    kind: "service" | "mcp" | "agent";
    id: string;
    name: string;
    first_seen: string;
    item_id: string | null;
  }[];
}

function shapeWatch(s: AiWatchSummary): AiWatchSummary {
  const x = (s ?? {}) as Partial<AiWatchSummary>;
  return {
    ...(x as AiWatchSummary),
    cards: list(x.cards),
    chart: list(x.chart),
    top: list(x.top),
    new: list(x.new),
    sources: list(x.sources),
  };
}

export default {
  /** The Inventory's "to review" number for the rail (D258): numbers only, not audited. */
  aiInventoryCount: () =>
    request<{ to_review: number; not_approved?: number }>("/api/ai/inventory/count"),
  agentAccounts: (days = 30, w?: { start?: string; end?: string }) =>
    request<AgentAccounts>(`/api/agents/accounts${queryString({ days, ...w })}`),
  aiSession: (id: string, days = 30) =>
    request<SessionTimeline>(`/api/ai/sessions/${encodeURIComponent(id)}?days=${days}`),
  aiSessionSummary: (id: string, days = 30) =>
    request<SessionSummary>(`/api/ai/sessions/${encodeURIComponent(id)}/summary?days=${days}`),
  setAiDataLevel: (id: string, level: DataLevel | null) =>
    request<AiService>(
      `/api/ai/services/${encodeURIComponent(id)}/data-level`,
      put({ data_level: level }),
    ),
  /** Server-built Logs SQL for one Activity by hour row's events (rule 13): by the
   * addresses and machines it was read from, never by a person. */
  aiActivityDrill: (r: AiActivityRow) => {
    const q = new URLSearchParams({ service_id: r.service_id, first: r.first, last: r.last });
    // A Copilot conversation opens by its thread (D284).
    if (r.kind === "copilot" && r.thread_id) {
      q.set("thread", r.thread_id);
      if (r.app_host) q.set("app", r.app_host);
    }
    // A Browser row opens by its devices, with a person or without as the row is (ADR-0056).
    if (r.kind === "browser") {
      q.set("kind", "browser");
      if (r.person !== null) q.set("named", "true");
    }
    // The server sends at most 50 of each, as many as this takes.
    for (const a of r.addresses.slice(0, 50)) q.append("address", a);
    for (const m of r.machines.slice(0, 50)) q.append("machine", m);
    return request<{ sql: string; start: string; end: string }>(
      `/api/ai/activity/drill?${q.toString()}`,
    );
  },
  aiActivity: (start?: string, end?: string) =>
    // With no start (Custom open at its start), the most the server reads: 90 days.
    request<AiActivity>(
      `/api/ai/activity${queryString({ start, end, days: start ? undefined : 90, tz: viewerZone() })}`,
    ),
  aiCatalog: () => request<AiService[]>("/api/ai/catalog"),
  setAiServiceStatus: (id: string, status: AiStatus) =>
    request<AiService>(`/api/ai/services/${encodeURIComponent(id)}/status`, put({ status })),
  addAiService: (body: Pick<AiService, "id" | "name" | "vendor" | "kind" | "domains">) =>
    request<AiService>("/api/ai/services", post(body)),
  deleteAiService: (id: string) =>
    request<void>(`/api/ai/services/${encodeURIComponent(id)}`, { method: "DELETE" }),
  aiMcpRules: () => request<AiMcpRule[]>("/api/ai/mcp-rules"),
  personAi: (person: string, days: number) =>
    request<PersonAi>(`/api/ai/people/${encodeURIComponent(person)}/activity?days=${days}`),
  aiInventory: (days = 30) => request<AiInventory>(`/api/ai/inventory?days=${days}`),
  aiInventoryExport: (
    format: "csv" | "json",
    f: { days: number; type: InventoryType | null; excluded: boolean; status?: AiStatus | null },
  ) =>
    requestText(
      `/api/ai/inventory/export?format=${format}&days=${f.days}&excluded=${f.excluded}` +
        (f.type ? `&type=${f.type}` : "") +
        (f.status ? `&status=${f.status}` : ""),
    ),
  excludeInventory: (type: InventoryType, key: string, reason: string) =>
    request<{ reason: string; by: string; at: string }>(
      "/api/ai/inventory/exclusions",
      put({ type, key, reason }),
    ),
  includeInventory: (type: InventoryType, key: string) =>
    request<void>(`/api/ai/inventory/exclusions?type=${type}&key=${encodeURIComponent(key)}`, {
      method: "DELETE",
    }),
  setAiMcpRule: (pattern: string, status: "approved" | "not_approved" | null) =>
    request<AiMcpRule[]>("/api/ai/mcp-rules", put({ pattern, status })),
  aiWatch: () => request<AiWatch>("/api/ai/watch"),
  aiWatchStatus: () =>
    request<{ failing: FailingJob[] }>("/api/ai/watch/status").then((s) => ({
      failing: list<FailingJob>(s?.failing),
    })),
  checkAiWatch: () => request<WatchStep[]>("/api/ai/watch/check", post({})),
  aiWatchSummary: (days: number) =>
    request<AiWatchSummary>(`/api/ai/watch/summary?days=${days}&tz=${viewerZone()}`).then(
      shapeWatch,
    ),
  setAiWatch: (
    body: Pick<
      AiWatch,
      | "enabled"
      | "include_unreviewed"
      | "sensitive"
      | "target_ids"
      | "work_days"
      | "work_start"
      | "work_end"
      | "detections"
    >,
  ) => request<AiWatch>("/api/ai/watch", put(body)),
};
