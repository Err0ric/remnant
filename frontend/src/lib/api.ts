import { setErrorCsrf } from "./clientErrors";
import { reportReached, reportUnreachable } from "@/lib/connectivity";

export interface ClientErrorRow {
  at: string;
  error_id: string;
  kind: "render" | "panel" | "chunk" | "unhandled";
  name: string;
  message: string;
  route: string;
  build: string;
  stale: boolean;
}

/** One hooks plugin per platform (ADR-0026 amendment 2026-10-29). */
export type PluginPlatform = "windows" | "posix";

export interface ClaudePluginRequest {
  server_url?: string;
  pilot_users: string[];
  platform: PluginPlatform;
  managed: boolean;
  trust_server_certificate: boolean;
  /** The named token the package carries (D127): an existing one, or a new one by name. */
  token_id?: string;
  token_name?: string;
}

/** Settings > Single sign-on (F64): the server's OIDC setup, read only, never the secret. */
export interface SsoSettings {
  status: "off" | "on" | "misconfigured";
  problem: string | null;
  issuer: string | null;
  client_id: string | null;
  label: string;
  required_groups: string[];
  password_login: string;
  redirect_uri: string | null;
  env: { name: string; value: string }[];
  bound: {
    user_id: string;
    username: string;
    role: string;
    disabled: boolean;
    last_login_at: string | null;
  }[];
}

export interface OtlpToken {
  token_id: string;
  source_id: string;
  name: string;
  prefix: string;
  created_at: string | null;
  created_by: string | null;
  revoked_at: string | null;
  last_used_at: string | null;
  devices: number;
  hosts: string[];
  downloadable: boolean;
  /** Each machine that sent with it, newest first (D170). */
  machines?: { host: string; last_seen: string }[];
  /** Why the receiver last refused it: revoked, source off, bad payload, too many requests. */
  last_error?: string | null;
  last_error_at?: string | null;
}

/** A refused token that matches none of this server's (D170): first 8 characters only. */
export interface UnknownToken {
  prefix: string;
  client: string;
  first_at: string;
  last_at: string;
  count: number;
}

/** Settings > Browser extension (ADR-0056 row 2): the signed build, the policy values to
 * copy, and the browser sources' device tokens. */
export interface BrowserExtensionInfo {
  extension_id: string;
  version: string;
  update_url: string;
  server_url: string;
  policies: {
    browser: string;
    forcelist_key: string;
    forcelist_value: string;
    settings_key: string;
    private_mode_value: string;
  }[];
  sources: string[];
  tokens: OtlpToken[];
}

export interface PluginsInfo {
  version: string;
  variants: {
    platform: PluginPlatform;
    label: string;
    script_sha256: string;
    devices_24h: number;
    last_event: string | null;
    dropped_24h: number;
  }[];
  sources: { source_id: string; keep_content: boolean }[];
  tokens: OtlpToken[];
  public_url: string | null;
  unknown_tokens?: UnknownToken[];
  /** Whether a package should carry this server's self-signed certificate (owner, 2026-11-02). */
  certificate?: {
    self_signed: boolean;
    names: string[];
    behind_proxy: boolean;
    include_by_default: boolean;
    reason: string;
  } | null;
}

export interface ClaudePluginInfo {
  version: string;
  script_sha256: string;
  scripts: Record<PluginPlatform, string>;
  self_signed: boolean;
}

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly code?: string,
    /** The server's X-Request-ID, to find the request in the server log. */
    public readonly requestId?: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** What a failed request says (owner, 2026-11-17): only a request that never got an
 * answer is "Can't reach the server"; a proxy that gave up or is overloaded says so. */
const NOT_REACHED = "Can't reach the server";
const GATEWAY_WORDS: Record<number, string> = {
  502: "The request took too long",
  503: "The server is busy",
  504: "The request took too long",
};

// Session CSRF token, set by the auth gate after sign-in. Sent on every write.
let csrfToken: string | null = null;
let onAuthLost: (() => void) | null = null;

export function setCsrfToken(token: string | null) {
  csrfToken = token;
}
setErrorCsrf(() => csrfToken);

// The Dashboard visit, sent with every request while it is open: its id, every part the
// page requests, and its window. The server writes the visit's audit row on the first
// request and skips the later ones that row already covers (handoff item 3).
let pageLoad: { id: string; parts: string; window: PageWindow | null } | null = null;

/** Start a page visit that will request `parts`: a new id (a UUID, or random hex where the
 * browser has none). */
export function startPageLoad(parts: readonly string[]): string {
  let id: string;
  if (typeof crypto.randomUUID === "function") id = crypto.randomUUID();
  else {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    id = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  pageLoad = { id, parts: parts.join(","), window: null };
  return id;
}

/** The visit's window, set before the requests for it start. */
export function setPageLoadWindow(id: string, window: PageWindow) {
  if (pageLoad?.id === id) pageLoad.window = window;
}

/** End a page visit; a later visit's id is left alone. */
export function endPageLoad(id: string) {
  if (pageLoad?.id === id) pageLoad = null;
}

/** Called when the server says the session is gone, so the app can show sign-in. */
export function setAuthLostHandler(handler: (() => void) | null) {
  onAuthLost = handler;
}

/** `fetch`, where a request that never got an answer is an ApiError saying so (F40). */
async function send(path: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(path, init);
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err; // cancelled here
    reportUnreachable(); // the request never reached the server
    throw new ApiError(0, NOT_REACHED, "network_error");
  }
}

/** The error of an answer that is not ok, in the server's words. A 502, 503, or 504
 * without the server's own code came from a proxy or gateway in front of it: plain words,
 * and the server is not called unreachable (owner, 2026-11-17). */
async function failure(res: Response): Promise<ApiError> {
  let detail = `${res.status} ${res.statusText}`;
  let code: string | undefined;
  try {
    const body = (await res.json()) as { detail?: unknown; code?: string };
    if (typeof body.detail === "string") detail = body.detail;
    code = body.code;
  } catch {
    // Non-JSON error body: keep the status line.
  }
  const gateway = code === undefined ? GATEWAY_WORDS[res.status] : undefined;
  if (gateway === undefined) reportReached();
  return new ApiError(
    res.status,
    gateway ?? detail,
    code,
    res.headers.get("X-Request-ID") ?? undefined,
  );
}

async function request<T>(path: string, init?: RequestInit, asText = false): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (method !== "GET" && csrfToken) headers["X-CSRF-Token"] = csrfToken;
  if (pageLoad) {
    headers["X-Page-Load"] = pageLoad.id;
    headers["X-Page-Load-Parts"] = pageLoad.parts;
    if (pageLoad.window) headers["X-Page-Load-Window"] = pageLoad.window;
  }
  const res = await send(path, { ...init, credentials: "same-origin", headers });
  if (!res.ok) {
    const err = await failure(res);
    if (err.code === "auth_required" || err.code === "setup_required") onAuthLost?.();
    throw err;
  }
  reportReached();
  if (res.status === 204) return undefined as T;
  if (asText) return (await res.text()) as T;
  return (await res.json()) as T;
}

/** The read-only MCP server's settings (ADR-0003). */
export interface McpSettings {
  enabled: boolean;
  endpoint_local: boolean;
  updated_at: string | null;
  path: string;
}

export interface Meta {
  product_name: string;
  version: string;
  ocsf_version: string;
  schema_version: number;
  environment_label?: string | null;
}

/** The viewer's IANA time zone, so day charts are the viewer's days (owner, 2026-10-31). */
export function viewerZone(): string {
  try {
    return encodeURIComponent(Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC");
  } catch {
    return "UTC";
  }
}

export interface Health {
  status: string;
}

export interface QueryRequest {
  sql: string;
  start?: string;
  end?: string;
  sources?: string[];
  /** Values for $name placeholders, bound by the server (Simple search sends these). */
  params?: Record<string, string | number | boolean | null>;
  /** The Simple search text `sql` was compiled from: the server then reads newest first. */
  text?: string;
}

/** POST /api/search/compile (ADR-0009): Simple search text as SQL plus parameters. */
/** POST /api/search/facets (ADR-0016): top values per field for the search on screen. */
export interface FacetRequest {
  text?: string;
  sql?: string;
  params?: Record<string, string | number | boolean | null>;
  columns?: string[];
  start?: string;
  end?: string;
  sources?: string[];
}

/** One counted value; `label` is its name in words where the server names it (an event
 * class, from the server's one list). */
export interface FacetValue {
  value: string | null;
  count: number;
  label?: string | null;
}

export interface Facet {
  field: string;
  values: FacetValue[];
}

/** Field counts. When counting the whole range took too long, they are from the newest
 * `sampled_days` days with matches only (0: none reached in time), `sampled_items` matches
 * in all; `sampled_skipped`: some newer day held no match (owner item P6, 2026-11-17). */
export interface FacetResponse {
  facets: Facet[];
  elapsed_ms: number;
  sampled_days?: number | null;
  sampled_items?: number | null;
  sampled_skipped?: boolean;
}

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
  /** More rows than the server scores: the newest were kept. */
  cut: boolean;
  /** The working hours in force ("Mon, Tue, Wed, Thu, Fri, 08:00 to 18:00 (UTC)"). */
  hours: string;
  labels: Record<string, string>;
  points: Record<string, number>;
  sources: string[];
  /** The panels reached their row limit and may undercount. */
  panels_cut: boolean;
  /** Sensitive-data signals sent to Claude Code in the window (the AI Watch card's rule). */
  sensitive: number;
  recalculating?: boolean;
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

export interface SearchPreset {
  id: string;
  name: string;
  description: string;
  text: string;
}

export interface CompiledSearch {
  sql: string;
  params: Record<string, string | number | boolean | null>;
  notes: string[];
  /** Schema columns the search filters on (so the UI can say when one is empty). */
  columns?: string[];
}

export type Cell = string | number | boolean | null | Record<string, unknown> | unknown[];

export interface GeoInfo {
  country: string | null;
  country_name: string | null;
  asn: number | null;
  org: string | null;
}

/** An Ask run (ADR-0042 slice 1c): the rows plus a headline written by code. */
export interface AskRunResult extends QueryResult {
  headline: string;
  /** Ask for the summary next: summaries are on and the rows carry event ids to cite. */
  summarize: boolean;
  /** Why there is no summary, when there is none and summaries are on. */
  summary_note?: string | null;
  /** Group keys (D173): each row can open its own events in Logs. */
  drill_keys?: string[];
  /** What was counted, when the rows have no event ids (fix 21): written by code from
   * the run, never by a model, so it is not a summary and cites nothing. */
  counted?: string | null;
  /** A library query's own words for no rows (D274), in place of the generic line. */
  empty?: string | null;
}

/** "Show events" for one row: SQL for the Search editor and the window it reads. */
export interface AskDrill {
  sql: string;
  start: string | null;
  end: string | null;
  sources: string[] | null;
}

/** Statements about the rows, each citing their event ids; uncited ones were removed. */
export interface AskSummary {
  headline: string;
  claims: { text: string; event_ids: string[] }[];
  removed: number;
  note: string | null;
  call_id: string | null;
  /** The model ran past `ask.model_timeout_s` (D270): `note` says the results stand. */
  timed_out?: boolean;
}

/** One step of an Ask job (D269), in the order run; a step that never starts is absent. */
export interface AskJobStep {
  name: "sql" | "run" | "summary";
  state: "running" | "done" | "failed" | "timed_out";
  /** How long it took; null while it runs. */
  ms: number | null;
  error?: { code: string; message: string } | null;
}

/** GET /api/ask/jobs/{id}: what the job has so far. A failed job is a 200 with `error`. */
export interface AskJob {
  job_id: string;
  state: "running" | "done" | "failed";
  steps: AskJobStep[];
  ask?: AskResponse | null;
  /** The rows, there as soon as the query ran, before the summary starts. */
  result?: AskRunResult | null;
  summary?: AskSummary | null;
  error?: { code: string; message: string } | null;
}

export interface QueryResult {
  columns: string[];
  rows: Cell[][];
  row_count: number;
  truncated: boolean;
  elapsed_ms: number;
  executed_sql: string;
  sources: string[];
  /** Public addresses in the rows, from the local GeoIP files; absent on older servers. */
  geo?: Record<string, GeoInfo>;
  /** Values in the rows listed in an enabled threat intel list (ADR-0023 row 7). */
  intel?: Record<string, IntelHit[]>;
}

export interface IntelHit {
  feed: string;
  type: string;
  threat: string;
  last_seen: string | null;
}

export type FeedLevel = "healthy" | "attention" | "unhealthy" | "missing";

export interface EnrichmentFeed {
  feed_id: string;
  kind: "geoip" | "intel";
  enabled: boolean;
  needs_key: boolean;
  has_key: boolean;
  downloadable: boolean;
  label: string;
  provider: string;
  terms_url: string;
  level: FeedLevel;
  version: string | null;
  entries: number;
  size: number;
  source: "download" | "upload" | null;
  installed_at: string | null;
  /** The last check that found the content current (F67). */
  confirmed_at?: string | null;
  checked_at: string | null;
  error: string | null;
  check_every_s: number;
}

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
  } | null;
}

/** GET/PUT /api/enrichment/places (ADR-0038 edit 10, calls 6 and 8). */
export interface Places {
  approved_countries: string[];
  internal_networks: string[];
  internal_set: boolean;
  has_public: boolean;
  defaults: string[];
  updated_at: string | null;
}

export interface EnrichmentStatus {
  auto_update: boolean;
  feeds: EnrichmentFeed[];
  attribution: string;
  attribution_url: string;
}

export type AuthMode = "open" | "setup" | "login";

export interface User {
  user_id: string;
  username: string;
  role: "admin" | "analyst" | "auditor";
  /** View people in AI usage (D242), effective: always true for an admin. */
  view_ai_people?: boolean;
}

/** Single sign-on, when the server has it turned on (ADR-0013). */
export interface SsoState {
  /** Button text, for example "Microsoft". */
  label: string;
  /** With SSO on, only administrators may use a password. */
  passwords_admins_only: boolean;
}

export interface AuthState {
  mode: AuthMode;
  user: User | null;
  csrf_token: string | null;
  sso?: SsoState | null;
}

export interface SignedIn {
  user: User;
  csrf_token?: string;
}

const post = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });

export type SourceFormat = "syslog" | "json" | "csv";

/** A Grafana Loki source's settings (ADR-0011). The password or token is sent apart. */
export interface LokiSettings {
  url: string;
  query: string;
  tenant?: string | null;
  auth: "none" | "basic" | "bearer";
  username?: string | null;
  backfill_hours: number;
}

export interface LokiStreamGroup {
  labels: Record<string, string>;
  streams: number;
}

export interface LokiTestResult {
  lines: number;
  stream_count: number;
  /** Label sets with per-id labels (proc_id, pid) left out, largest first. */
  groups: LokiStreamGroup[];
  ignored_labels: string[];
  newest: string | null;
}

export type M365ContentType =
  | "Audit.AzureActiveDirectory"
  | "Audit.Exchange"
  | "Audit.SharePoint"
  | "Audit.General"
  | "DLP.All";
export type M365GraphFeed = "signins" | "directory_audits" | "alerts";

/** Microsoft 365 connector settings (ADR-0002). */
export interface M365Settings {
  tenant_id: string;
  client_id: string;
  cloud: "commercial" | "gcc" | "gcc_high";
  auth: "certificate" | "secret";
  content_types: M365ContentType[];
  graph: M365GraphFeed[];
  backfill_hours: number;
}

export type AnthropicFeed =
  "usage" | "cost" | "claude_code" | "analytics_users" | "compliance_activities";

/** Anthropic Admin API connector settings (ADR-0015 row 10). */
export interface AnthropicSettings {
  key_type: "admin" | "analytics" | "compliance";
  feeds: AnthropicFeed[];
  backfill_days: number;
}

/** Proxmox VE guest inventory connector settings (ADR-0045). No secret here. */
export interface ProxmoxSettings {
  /** A node or cluster host name, no scheme. */
  host: string;
  port: number;
  /** user@realm!name; the secret goes in credentials.token_secret. */
  token_id: string;
  /** A pinned cluster CA (PEM); otherwise the system store verifies. */
  ca_pem?: string | null;
  poll_minutes: number;
}

/** Write-only credentials for an API source; stored encrypted, never returned. */
export interface ApiCredentials {
  api_key?: string;
  token_secret?: string;
  client_secret?: string;
  certificate_pem?: string;
  private_key_pem?: string;
}

export interface ApiTestResult {
  /** Feed name to "ok" or why it failed. */
  feeds: Record<string, string>;
  /** Microsoft 365 certificates: the thumbprint Entra shows. */
  thumbprint: string | null;
}

/** Entity risk (ADR-0016 row 4): the score and its parts. */
export interface EntityRisk {
  kind: "user" | "ip" | "host";
  value: string;
  score: number;
  critical: number;
  high: number;
  medium: number;
  low: number;
  flagged_runs: number;
  events: number;
  rules: string[];
  search_sql: string;
  /** Users: the logged names counted as this person. */
  names?: string[];
  /** D195: the other signals, each its own column. */
  failed_signins?: number;
  mail_rules?: number;
  consents?: number;
  attacks?: number;
  alerts?: number;
  ai_flags?: string[];
  /** The points each part adds; the score is their sum. */
  parts?: Record<string, number>;
}

/** A username tried in failed sign-ins that is nobody's (D212): no successful sign-in, no
 * Microsoft 365 identity, no Identities link. Places are empty when enrichment is off. */
export interface TargetedUsername {
  value: string;
  attempts: number;
  sources: string[];
  hosts: string[];
  names: string[];
  countries: { label: string; attempts: number }[];
  asns: { label: string; attempts: number }[];
}

export interface RiskResponse {
  users: EntityRisk[];
  ips: EntityRisk[];
  hosts: EntityRisk[];
  targeted?: TargetedUsername[];
  targeted_total?: number;
  /** People, one per Identities key: `users` stops at 100. A lower bound when
   * `users_total_at_least` (only the busiest 1,000 names are read). */
  users_total?: number;
  users_total_at_least?: boolean;
  /** Machine and service accounts (D292): not people, so not in `users` or its total;
   * ranked as the users are, 100 at most, with their own total. */
  accounts?: EntityRisk[];
  accounts_total?: number;
  accounts_total_at_least?: boolean;
  matches_considered: number;
  sources: string[];
  /** People carry no AI watch flags or AI Watch alerts for this viewer (D242). */
  ai_people_hidden?: boolean;
}

export interface GraphCard {
  id: string;
  lane: number;
  label: string;
  sublabel: string;
  events: number;
  matches: number;
  max_severity: number;
  badges: string[];
  search_sql: string | null;
  /** A heading inside the lane ("MCP servers"); empty for none. */
  group: string;
  /** A real line behind a plain label (sign-in cards), for hover. */
  hint?: string;
}

/** GET /api/entities/lookup: the top bar search (ADR-0038 edit 10). */
export interface LookupHit {
  kind: "ip" | "user" | "host" | "service";
  value: string;
  label: string;
  /** Other forms of the same person, merged into this row (ADR-0018). */
  aliases?: string[];
  events: number | null;
  last_seen: string | null;
  geo?: {
    country: string | null;
    country_name: string | null;
    asn: number | null;
    org: string | null;
  } | null;
}

/** A Proxmox guest that held an IP, MAC, or host name (ADR-0045 A5, A6). */
export interface InventoryMatch {
  source_id: string;
  vmid: number;
  type: string;
  name: string;
  node: string;
  first_seen: string;
  last_seen: string;
  /** The guest's latest inventory event still shows the value. */
  current: boolean;
  /** Show events: this guest's inventory events. */
  search_sql: string;
  /** How it matched: an IP or MAC, or the host name ("matched by name"). */
  matched_by: "ip" | "mac" | "name";
  /** One of several guests that share the name: a possible match, not a pick (D215). */
  possible: boolean;
}

/** Why an address has no events (ADR-0045 Part B), from facts the server holds. */
export interface AddressCoverage {
  value: string;
  start: string;
  end: string;
  events: number;
  categories: {
    category: string;
    sources: {
      source_id: string;
      state: "receiving" | "not_receiving" | "never" | "off";
      since: string | null;
      records_address: boolean;
    }[];
  }[];
  missing: string[];
  inventory_source: boolean;
  inventory: InventoryMatch[];
  restricted: boolean;
  can_add_source: boolean;
}

/** Investigator lanes (ADR-0016 row 5). */
/** GET /api/entities/summary: the top of an entity's page (product pass step 2). */
export interface EntityActivity {
  outcome: "succeeded" | "failed" | "other";
  kind: string;
  user: string | null;
  target: string | null;
  events: number;
  first: string | null;
  last: string | null;
  /** One real line from the group, values intact. */
  example: string;
  search_sql: string;
}

/** A host or address on one person's own records (D197). */
export interface PersonUsed {
  kind: "host" | "ip";
  value: string;
  events: number;
  failed: number;
  first_seen: string | null;
  last_seen: string | null;
  sources: string[];
}

export interface PersonHostsData {
  person: string;
  start: string;
  end: string;
  hosts: PersonUsed[];
  addresses: PersonUsed[];
  sources: string[];
}

export interface EntitySummary {
  kind: "user" | "ip" | "host";
  value: string;
  events: number;
  sign_ins: number;
  succeeded: number;
  failed: number;
  users: number;
  hosts: number;
  addresses: number;
  /** Microsoft 365's own addresses on server-side records, not counted above. */
  service_addresses?: number;
  /** Of `succeeded`, those How it connects shows on cards named by their own line ("User-ID
   * login"), not on Sign-in succeeded. */
  succeeded_by_line?: number;
  /** Sign-ins by outcome, each opening its rows in Logs (D158). */
  sign_in_slices?: { key: SignInClassFilter; label: string; count: number; search_sql: string }[];
  first_seen: string | null;
  last_seen: string | null;
  sources: string[];
  activities: EntityActivity[];
  targets: { kind: "host" | "user"; value: string; events: number }[];
  search_sql: string;
  geo: {
    country: string | null;
    country_name: string | null;
    asn: number | null;
    org: string | null;
  } | null;
}

export interface EntityGraph {
  mode: "entity" | "ai";
  lanes: string[];
  cards: GraphCard[];
  edges: { source: string; target: string; events: number }[];
  more: number[];
  sources: string[];
  /** AI flow without View people in AI usage: people are cards by machine (D242). */
  masked?: boolean;
}

export type DataLevel = "public" | "internal" | "confidential";

/** Who had an address at a time (ADR-0020 row 1). */
export interface AddressHolders {
  ip: string;
  at: string;
  max_age_hours: number;
  holders: { kind: "user" | "host"; name: string; last_seen: string; events: number }[];
  /** What held the address at the time, with how it was matched (ADR-0029 / D107). */
  spans: AddressSpan[];
}

export interface AddressSpan {
  kind: "vpn" | "userid" | "logon" | "dhcp" | "signin";
  start: string;
  end: string | null;
  /** No end was seen: assumed until `end` (the cap). Never shown as fact. */
  capped: boolean;
  person: string | null;
  machine: string | null;
  mac: string | null;
  source: string;
}

/** Health page (ADR-0019). */
export type HealthState = "healthy" | "attention" | "unhealthy" | "unknown";

export interface WatchedDevice {
  device_id: string;
  name: string;
  /** IP address or host name, lower case. */
  match: string;
  silence_s: number;
  /** Administrators only; empty for others. */
  target_ids: string[];
  state: HealthState;
  reason: string | null;
  last_seen: string | null;
  /** Events per hour, oldest first, 24 values. */
  hourly: number[];
}

export interface AgentHealth {
  kind: string;
  source_id: string;
  machine: string;
  last_seen: string | null;
  events_24h: number;
  state: HealthState;
  reason: string | null;
  /** Records the hooks plugin on this machine lost: queue full or over 7 days old. */
  dropped_24h?: number;
  /** The plugin's offline queue: waiting at its last check-in, delivered late in 24 h. */
  queued?: number;
  late_24h?: number;
  /** Sequence numbers that never arrived over 8 days, and the first few gaps. */
  missing?: number;
  gaps?: string[];
}

export interface IntegrityFinding {
  severity: "failure" | "warning";
  kind: string;
  path: string;
  detail: string;
}

export interface IntegritySeal {
  seal_id: number;
  at: string;
  status: "verified" | "warnings" | "failed";
  lake_head: string;
  lake_seq: number;
  audit_head: string;
  audit_rows: number;
  /** Chain head of AI call records; empty on seals made before they were chained. */
  llm_head: string;
  llm_rows: number;
  files: number;
  failures: number;
  warnings: number;
  findings: IntegrityFinding[];
  signature: string;
  signature_ok: boolean;
}

export interface IntegritySettings {
  target_ids: string[];
  send_seals: boolean;
  updated_at: string | null;
}

export interface IntegrityStatus {
  latest: IntegritySeal | null;
  history: IntegritySeal[];
  lake_head: string;
  lake_entries: number;
  interval_s: number;
  settings: IntegritySettings;
}

/** A background job failing right now (owner, 2026-11-03); `detail` for admins only. */
export interface FailingJob {
  job: string;
  since: string;
  last_at: string;
  count: number;
  detail: string | null;
}

export interface WatchStep {
  step: "events" | "agents" | "detections" | "review";
  ok: boolean;
  detail: string | null;
}

/** Ask's model time limit in force (D270, D277): saved in Settings, or the config's. */
export interface AskTimeLimit {
  seconds: number;
  source: "settings" | "config";
  min_seconds: number;
  max_seconds: number;
}

/** A local Ollama server's loaded models (Settings > AI providers, owner 2026-11-03). */
export interface ProviderRuntime {
  available: boolean;
  models: {
    name: string;
    placement: "gpu" | "cpu" | "split";
    gpu_percent: number;
    size_bytes: number;
    context: number | null;
    until: string | null;
    configured: boolean;
  }[];
}

export interface HealthChecks {
  devices: WatchedDevice[];
  agents: AgentHealth[];
  /** Damaged lake files moved to data/quarantine (SPEC D51). */
  quarantined_files?: number;
  /** Pages and panels that failed in browsers, last 24 hours; administrators only. */
  client_errors?: ClientErrorRow[];
  /** Background checks failing now (admins). */
  background_failures?: FailingJob[];
  /** Page rollups: counts and times only. */
  rollups?: RollupHealth[];
  /** Scheduled backups (handoff item 8). */
  backup?: BackupHealth | null;
}

export interface BackupRun {
  started_at: string;
  finished_at: string | null;
  /** running | success | failed | skipped */
  result: string;
  file: string | null;
  bytes: number | null;
  error: string | null;
}

export interface BackupHealth {
  enabled: boolean;
  at_time: string;
  timezone: string;
  keep: number;
  kept: number;
  last: BackupRun | null;
  last_success_at: string | null;
  next_at: string | null;
  state: "healthy" | "attention" | "unhealthy";
  reason: string | null;
}

export interface BackupSettings {
  enabled: boolean;
  /** HH:MM in the install's time zone. */
  at_time: string;
  keep: number;
  timezone: string;
  folder: string;
}

export interface RollupHealth {
  name: string;
  label: string;
  days_built: number;
  /** null: not checked since the server started. */
  pending: number | null;
  last_run: string | null;
  last_built: string | null;
  /** The last 5-minute today-so-far build. */
  today_built: string | null;
  today_cutoff: string | null;
  state: "healthy" | "attention" | "unhealthy" | "unknown";
  reason: string | null;
  /** A routine recalculation after an update (D294): [days to recalculate, done]. */
  recalculating?: [number, number] | null;
}

export interface WatchedDeviceInput {
  name: string;
  match: string;
  silence_s: number;
  target_ids: string[];
}

/** One person under several names (ADR-0018). */
export interface IdentityAlias {
  alias: string;
  person: string;
  created_by: string | null;
  created_at: string;
}

export interface Identities {
  domains: string[];
  aliases: IdentityAlias[];
  domain_suggestions: { domain: string; addresses: number; shared: number; examples: string[] }[];
  alias_suggestions: { alias: string; person: string; hosts: string[] }[];
}

export type GraphKind = "user" | "ip" | "host" | "mcp" | "service";

export type SourceKind =
  "file" | "loki" | "otlp" | "m365" | "anthropic" | "syslog" | "proxmox" | "browser";

/** A syslog listener source's socket (ADR-0021). */
export interface SyslogSettings {
  protocol: "udp" | "tcp" | "tls";
  port: number;
  /** Addresses or networks; empty means private, loopback, and link-local only. */
  allowed_senders: string[];
}

export interface ListenerSender {
  address: string;
  count: number;
  last_seen: string | null;
  allowed: boolean;
}

export interface ListenerStatus {
  protocol: string;
  port: number;
  listening: boolean;
  received: number;
  dropped_not_allowed: number;
  dropped_full: number;
  connections: number;
  last_message_at: string | null;
  /** Administrators only; empty for other viewers. */
  senders: ListenerSender[];
}

export interface SourceInput {
  source_id: string;
  /** OTLP only: who sends. Claude Code sources start with no quiet alert (D166). */
  sender?: "claude" | "collector";
  format: SourceFormat;
  /** file (default), loki, otlp (pushed to the OTLP receiver), m365, or anthropic. */
  kind?: SourceKind;
  loki?: LokiSettings | null;
  m365?: M365Settings | null;
  anthropic?: AnthropicSettings | null;
  proxmox?: ProxmoxSettings | null;
  syslog?: SyslogSettings | null;
  /** Write-only, for m365, anthropic, and proxmox sources. */
  credentials?: ApiCredentials;
  /** Write-only: a Loki password or token, stored encrypted. */
  loki_secret?: string;
  path: string;
  glob: string;
  timezone: string;
  retention_days: number;
  /** Parse with this template; "auto" picks one per line; null uses the generic parser. */
  template_id?: string | null;
}

/** A template version that changed what a column means (F66 release safety). */
export interface TemplateChange {
  template_id: string;
  template_name: string;
  version: string;
  note: string;
  fields: string[];
  /** When this server first loaded the version: events from then on use it. */
  since: string | null;
  current: boolean;
  /** The note in plain words, for the Sources page; empty when the template has none. */
  summary?: string;
  affected: { kind: string; id: string; name: string; fields: string[] }[];
}

export interface TemplateInfo {
  id: string;
  name: string;
  version: string;
  description: string;
  category: string;
  envelope: "syslog" | "none";
  payload_format: string;
  class_uid: number;
  classification_default: "local_only" | "cloud_allowed";
}

export interface TemplateMatch {
  template_id: string;
  name: string;
  /** Share of sampled lines the template's match rules accept. */
  confidence: number;
  min_confidence: number;
  passes: boolean;
  /** Share of sampled lines parsed fully or partly. */
  parse_rate: number;
  /** OCSF columns filled per line, on average. */
  coverage: number;
}

export interface DiscoveryCandidate {
  path: string;
  glob: string;
  files: number;
  bytes: number;
  hosts: string[];
  kind: "text" | "evtx" | "binary";
  sniff: {
    lines: number;
    envelope: Record<string, number>;
    app_names: [string, number][];
    formats: Record<string, number>;
    format: string;
  } | null;
  matches: TemplateMatch[];
  preview: string[];
  /** Files the suggested pattern reaches beyond this candidate's own. */
  extra_matches: number;
}

export interface DiscoveryReport {
  root: string;
  candidates: DiscoveryCandidate[];
  skipped: Record<string, number>;
  truncated: boolean;
}

export interface DraftSampleInput {
  kind: "file" | "pasted" | "none";
  path?: string;
  glob?: string;
  text?: string;
}

export interface DraftInfo {
  template_id: string;
  created_by: string;
  created_at: string;
  updated_at: string;
  sample: {
    kind: "file" | "pasted" | "none";
    path: string | null;
    glob: string | null;
    lines: number;
  };
  llm_call_id: string | null;
  /** Version of the approved template this draft would replace, if any. */
  replaces_version: string | null;
}

export interface Draft extends DraftInfo {
  yaml: string;
}

export interface DraftPreview {
  valid: boolean;
  errors: string[];
  tests: { name: string; passed: boolean; problems: string[] }[];
  lines: number;
  ok: number;
  partial: number;
  failed: number;
  rows: {
    line: number;
    raw: string;
    parse_status: string;
    parse_errors: string | null;
    class_uid: number | null;
    fields: Record<string, string | number | boolean | null>;
  }[];
  approvable: boolean;
  /** sha256 of exactly the YAML these results describe. */
  sha256: string;
}

export interface TemplateApproval {
  approval_id: string;
  template_id: string;
  version: string;
  sha256: string;
  approved_by: string;
  approved_at: string;
}

export interface SourceStatus {
  state: "waiting" | "reading" | "error" | "disabled";
  files: number;
  last_pass_at: string | null;
  last_event_at: string | null;
  events_since_start: number;
  error: string | null;
  /** EVTX records that could not be read, from the latest read of each file. */
  records_skipped: number;
  /** .evtx files shorter than their header says, waiting for their size to settle. */
  files_waiting: number;
  /** Loki and API sources: how far reading is behind now, in seconds. */
  behind_s?: number | null;
  /** API sources: feeds that failed while the others worked. */
  warnings?: string[];
  /** API sources: when the next try is, after errors. */
  retry_at?: string | null;
  /** Syslog listener sources: the socket and who is sending (ADR-0021). */
  listener?: ListenerStatus | null;
  /** Event times steadily this many hours off (positive: early): check the time zone. */
  time_offset_h?: number | null;
  time_offset_text?: string | null;
  /** Files it lists that another source reads (one reader per file, SPEC 3.5). */
  shared?: { file: string; reader: string; tie?: boolean }[];
  /** That source, when it reads every file this one lists: this one stores nothing. */
  read_by?: string | null;
}

/** Quiet-source alert state (ADR-0014); null when no alert is set. */
export interface SourceQuiet {
  quiet_after_s: number;
  state: "ok" | "quiet";
  quiet_since: string | null;
  last_seen: string | null;
}

/** Admin view of a quiet-source alert, with its targets. */
export interface SourceWatch extends SourceQuiet {
  source_id: string;
  target_ids: string[];
  updated_at: string;
  updated_by: string | null;
}

export interface Source extends SourceInput {
  /** OTLP sources: prompt and tool content kept instead of dropped (ADR-0015 row 4). */
  otlp_keep_content?: boolean;
  /** Push sources: "Quiet is normal for up to N days" (D260); null when off. */
  quiet_ok_days?: QuietOkDays | null;
  classification: "local_only" | "cloud_allowed";
  enabled: boolean;
  status: SourceStatus;
  quiet?: SourceQuiet | null;
  /** Server-set: a source the server writes itself (server_events). */
  built_in?: boolean;
  /** Server-set: events only when someone uses or probes the server, so quiet is expected. */
  quiet_expected?: boolean;
  /** Server-set: the source's template sends vendor alerts (ADR-0049). */
  emits_alerts?: boolean;
  /** Server-set: over its hourly vendor alert cap; alerts below High are held (D231). */
  alert_pause?: AlertPause | null;
  /** Server-set, admins only: events stored without the template wait for a reparse and
   * the template loads now (ADR-0050 row 7). Only then is the exact count fetched. */
  reparse_pending?: boolean;
  /** Server-set, admins only: the latest reparse job, for the rule re-run over its range. */
  reparse_last?: ReparseLast | null;
}

export interface AlertPause {
  paused_since: string;
  /** Held alerts so far, by severity name. */
  held: Record<string, number>;
}

export type VendorSeverity = "critical" | "high" | "medium" | "low" | "info";

/** Who hears about a source's vendor alerts (D231); off by default. */
export interface AlertNotify {
  notify: boolean;
  target_ids: string[];
  min_severity: VendorSeverity;
}

/** A reparse of a source's events stored without its template (ADR-0050 row 7). */
export interface ReparseJob {
  job_id: string;
  template_id: string;
  state: "running" | "done" | "failed" | "interrupted";
  started_at: string;
  finished_at: string | null;
  rows_found: number;
  rows_rewritten: number;
  files_rewritten: number;
  time_min: string | null;
  time_max: string | null;
  error: string | null;
  /** The rule re-run over the rewritten rows; null until started. */
  rules_state?: ReparseRulesState | null;
  rules_run_at?: string | null;
  rules_finished_at?: string | null;
  rules_count?: number;
  rules_matched?: number;
  /** Alert items raised or grown. */
  rules_items?: number;
  rules_error?: string | null;
}

export type ReparseState = "running" | "done" | "failed" | "interrupted";
/** `partial`: some rules could not run; a start runs only those again. */
export type ReparseRulesState = ReparseState | "partial";

/** A rule a partial re-run could not run, and why. */
export interface ReparseRuleFailed {
  rule_id: string;
  title: string;
  error: string;
}

/** A source's latest reparse job, on the source list (admins only). */
export interface ReparseLast {
  job_id: string;
  state: ReparseState;
  finished_at: string | null;
  rows_rewritten: number;
  time_min: string | null;
  time_max: string | null;
  rules_state: ReparseRulesState | null;
  rules_run_at: string | null;
  rules_finished_at: string | null;
  rules_count: number;
  rules_matched: number;
  rules_items: number;
  rules_error: string | null;
  /** When partial: the rules to run again. */
  rules_failed: ReparseRuleFailed[];
  /** The rule re-run is offered or was started: a done job, or a stopped one that rewrote
   * the last waiting events (no later reparse would take them over). */
  rules_ready: boolean;
}

export interface ReparseStatus {
  source_id: string;
  template_id: string | null;
  template_available: boolean;
  /** Events stored without the template, inside the source's retention. */
  pending: number;
  job: ReparseJob | null;
}

export interface ColumnInfo {
  name: string;
  type: string;
  group: string;
  description: string;
  nullable: boolean;
}

export type Role = "admin" | "analyst" | "auditor";

export interface ManagedUser {
  user_id: string;
  username: string;
  role: Role;
  disabled: boolean;
  pending: boolean;
  created_at: string;
  last_login_at: string | null;
  /** Signs in with single sign-on. */
  sso?: boolean;
  /** View people in AI usage (D242), effective: always true for an admin. */
  view_ai_people?: boolean;
}

/** A group suggested from template categories or vendors (SPEC 3.6). Never applied on its own. */
export interface GroupSuggestion {
  kind: "category" | "vendor";
  key: string;
  name: string;
  group_id: string | null;
  source_ids: string[];
  missing: string[];
}

export interface SourceGroup {
  group_id: string;
  name: string;
  description: string;
  source_ids: string[];
  user_ids: string[];
}

const put = (body: unknown): RequestInit => ({ method: "PUT", body: JSON.stringify(body) });
const patch = (body: unknown): RequestInit => ({ method: "PATCH", body: JSON.stringify(body) });

export interface ApiToken {
  token_id: string;
  label: string;
  created_at: string;
  expires_at: string;
  last_used_at: string | null;
}

export type ParamType = "int" | "float" | "string" | "bool" | "timestamp";

export interface ParamDef {
  name: string;
  type: ParamType;
  default?: string | number | boolean | null;
  description?: string;
}

export interface SavedSearchInput {
  id: string;
  name: string;
  description: string;
  tags: string[];
  visibility: "private" | "shared";
  sources?: string[] | null;
  sql: string;
  params: ParamDef[];
  mode?: "query" | "ask";
  /** Informational: the Ask question that produced the SQL. */
  origin?: Record<string, string> | null;
}

export interface SavedSearch extends SavedSearchInput {
  owner_id: string;
  verified: boolean;
  created_at: string;
  updated_at: string;
}

/** Upload a YAML document (saved-search import) with the session's CSRF token. */
async function postYaml<T>(path: string, text: string): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/yaml",
  };
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  const res = await send(path, {
    method: "POST",
    credentials: "same-origin",
    headers,
    body: text,
  });
  if (!res.ok) throw await failure(res);
  return (await res.json().catch(() => ({}))) as T;
}

/** A POST whose answer is a file (the Claude hooks plugin zip), with the usual CSRF header
 * and error handling. */
async function postForFile(path: string, body: unknown): Promise<{ blob: Blob; headers: Headers }> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  const res = await send(path, {
    method: "POST",
    body: JSON.stringify(body),
    credentials: "same-origin",
    headers,
  });
  if (!res.ok) throw await failure(res);
  return { blob: await res.blob(), headers: res.headers };
}

async function requestText(path: string): Promise<string> {
  const res = await send(path, { credentials: "same-origin" });
  if (!res.ok) throw await failure(res);
  return res.text();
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

export interface TimelineRow {
  kind: string;
  start: string;
  end: string;
  title: string;
  detail: string;
  count: number;
  source: string;
  tone: "neutral" | "warn";
  sql: string;
  /** An alert row opens its alert instead of Search. */
  item_id?: string | null;
}

export interface PersonTimelineData {
  person: string;
  /** The logged names that matched; empty without View people in AI usage. */
  forms: string[];
  /** Without View people in AI usage: how many names the server left out (D242). */
  forms_hidden?: number;
  devices: string[];
  start: string;
  end: string;
  rows: TimelineRow[];
  more: boolean;
  sql: string;
  signins_sql: string;
  /** Other names on this person's devices that look like the same person (ADR-0018);
   * empty without View people in AI usage (D242). */
  maybe?: { name: string; devices: string[] }[];
}

/** The person page's Accounts, Activity per day, and Microsoft 365 lists (ADR-0052). */
export interface PersonRecordData {
  person: string;
  /** The logged names counted as this person; empty without View people in AI usage. */
  forms: string[];
  /** Without View people in AI usage: how many names the server left out (D242). */
  forms_hidden?: number;
  start: string;
  end: string;
  /** One row per day of the viewer's, empty days too. */
  days: { day: string; events: number; failed: number }[];
  /** The viewer reads a Microsoft 365 source: the page shows that section. */
  m365: boolean;
  /** Search query templates for Open in Logs, by list. */
  m365_sql: Record<string, string>;
  /** The person's events as a template: what a day's bar opens. */
  sql: string;
}

export type PersonM365List = "sign_ins" | "mail" | "admin";

/** Words, a value from the record (log data, shown as text), or an ISO UTC time. */
export interface ChangeSegment {
  text: string;
  value: boolean;
  time: boolean;
}

/** One admin change in plain words (ADR-0053, D282). */
export interface AdminChange {
  event_id: string;
  kind: string;
  family: string | null;
  cmdlet: string;
  actor: string | null;
  at: string;
  object: string | null;
  sentence: ChangeSegment[];
  purpose: ChangeSegment[] | null;
  /** `set`: the earlier value is not in the logs. */
  changes: {
    /** "more": the last row of a capped list; its setting reads "and N more settings changed". */
    change: "added" | "removed" | "changed" | "set" | "cleared" | "more";
    setting: string;
    name: string;
    old: string | null;
    new: string | null;
  }[];
  /** Null for a family that is not folded, or an unknown cmdlet. */
  history: {
    complete: boolean;
    read: number;
    cut: boolean;
    first: string;
    since: string;
    note: ChangeSegment[];
  } | null;
  settings: { name: string; setting: string; value: string }[];
  warnings: {
    code: string;
    text: string;
    reason: string;
    attack: string[];
    /** "identities": the organization domains are not set; the view links there. */
    action?: string | null;
  }[];
  parameters: { name: string; value: string }[];
}

export interface EventAround {
  event_id: string;
  at: string;
  person: string[];
  devices: string[];
  addresses: string[];
  joined_by_address: boolean;
  columns: string[];
  rows: Cell[][];
  more: boolean;
  likely_cause: string | null;
  likely_rule: string;
  sql: string;
  start: string;
  end: string;
}

export interface LibraryQuery {
  id: string;
  name: string;
  group: string;
  description: string;
  why: string;
  normal: string;
  tags: string[];
  requires: string[];
  /** The plain names of the sources in `requires` (any one is enough); empty: any source. */
  sources: string[];
  /** For the editor: start and end placeholders kept, other defaults written in. */
  sql: string;
  /** As shipped, for the difference with the viewer's copy. */
  pack_sql: string;
  suggested_schedule: "hourly" | "daily" | null;
  flag: string | null;
  /** Example questions this query answers, for Ask's empty state. */
  ask: string[];
  /** What a run with no rows says in place of the generic text (D274); plain text. */
  empty?: string | null;
  my_copy: { search_id: string; version: string; updated: boolean; sql: string } | null;
}

export interface LibraryPack {
  id: string;
  name: string;
  version: string;
  description: string;
  queries: LibraryQuery[];
}

export interface QueryLibrary {
  packs: LibraryPack[];
  hidden: number;
  /** Queries whose sources the viewer has no events from (the last 30 days), by pack. */
  needs: LibraryPack[];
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
    flagged: boolean;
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

export interface AskProvider {
  provider_id: string;
  name: string;
  model: string;
  locality: "local" | "cloud";
}

export interface ProviderConfig {
  provider_id: string;
  name: string;
  kind: string;
  base_url: string;
  model: string;
  enabled: boolean;
  has_api_key: boolean;
  locality: "local" | "cloud";
  /** False when the host did not resolve, which is why it counts as cloud. */
  host_found: boolean;
  /** Opt-in (ADR-0010): IPs, users, and hosts sent as tokens to this cloud provider. */
  redact: boolean;
  /** Thinking control sent as reasoning_effort; null: the model's default. */
  reasoning: "none" | "low" | "medium" | "high" | null;
  /** ADR-0028: requests sent at once (null: 1 for local, no limit for cloud). */
  max_concurrent: number | null;
  /** Seconds a request waits for the model before "busy" (null: 120). */
  wait_budget_s: number | null;
  effective_slots: number | null;
  effective_wait_s: number;
}

export interface ProviderInput {
  name?: string;
  redact?: boolean;
  reasoning?: "none" | "low" | "medium" | "high" | "default";
  /** On create only: openai_compat (default) or anthropic, which is always cloud. */
  kind?: "openai_compat" | "anthropic";
  base_url?: string;
  model?: string;
  enabled?: boolean;
  api_key?: string;
  clear_api_key?: boolean;
  acknowledge_cloud?: boolean;
  /** 0 returns to the default. */
  max_concurrent?: number;
  wait_budget_s?: number;
}

/** How busy a provider is now (ADR-0028): counts only. */
export interface ProviderQueue {
  slots: number | null;
  running: number;
  waiting: number;
}

export interface ProviderHealth {
  ok: boolean;
  /** Answering another request: occupied, not down. */
  busy?: boolean;
  detail: string;
  models: string[];
}

export interface AskTurn {
  question: string;
  /** The earlier answer by id: the server reads its own SQL (fix 20). */
  ask_id?: string;
  /** The client's copy, sent while it fits typed SQL; used when the answer expired. */
  sql?: string;
}

export interface AskRequest {
  question: string;
  provider_id?: string;
  start?: string;
  /** The end of a Custom range; left out for a window that ends now. */
  end?: string;
  sources?: string[];
  history: AskTurn[];
  /** The asker's IANA time zone, for "today" and "yesterday". */
  tz?: string;
  /** "data": Check your data instead, after a general-guidance route (ADR-0042). */
  route?: "auto" | "data";
}

/** How a question was routed (ADR-0042 slice 1b, condition 3). */
export interface AskRoute {
  kind: "data" | "knowhow";
  /** direct: only an address; its page, no model call (D276). */
  by: "model" | "forced" | "follow_up" | "library" | "direct";
  library: { ref: string; name: string; version: string } | null;
  /** "user = dana@example.com (also dana)", for How I got this. */
  filters: string[];
  params: Record<string, string | number | boolean>;
  /** The time phrase as understood ("today"). */
  time: string | null;
  /** Why the library was not used. */
  reason: string | null;
}

export interface AskSuggestion {
  ref: string;
  name: string;
  why: string;
  sql: string;
}

export interface AskResponse {
  /** Runs this answer's SQL on the server (POST /api/ask/{ask_id}/jobs); null for a
   * general-guidance route; absent on older servers. */
  ask_id?: string | null;
  route?: AskRoute | null;
  start?: string | null;
  end?: string | null;
  /** Run without a click: the install allows it and the SQL passed the self-check. */
  auto_run?: boolean;
  sql: string;
  explanation: string;
  assumptions: string[];
  /** library: a shipped query (tested on fixtures); none: nothing to check. */
  check: "ok" | "empty" | "failed" | "library" | "none";
  check_detail: string | null;
  attempts: number;
  provider: AskProvider;
  call_ids: string[];
  /** A direct lookup (route.by "direct"): the entity to open, no query. */
  lookup?: AskDirect[];
}

/** A question that is only an address (D276): its page's sections in brief. */
export interface AskDirect {
  kind: "ip";
  value: string;
  /** "the last 7 days": the address page's own default, which the sections read. */
  window: string;
  /** The same window as a time choice ("7d"): the link opens the page on it. */
  range: "1h" | "24h" | "7d" | "30d";
  sections: {
    section: AddressSectionName;
    title: string;
    state: "ok" | "no_source" | "failed";
    count_words: string;
    read: string[];
  }[];
}

export type AddressSectionName = "dhcp" | "dns" | "access" | "ai";

/** One section of the address page (P4): a shipped library query's rows for the address,
 * on the caller's view. `links` are the events behind each row, for Logs (server-built). */
export interface AddressSection {
  section: AddressSectionName;
  title: string;
  library: string;
  query: string;
  state: "ok" | "no_source";
  count: number;
  count_words: string;
  columns: string[];
  rows: unknown[][];
  links: (string | null)[];
  read: string[];
  /** Template names its query reads, when none of the caller's sources has one. */
  needs: string[];
  restricted: boolean;
  /** The sources that returned rows, each with its kind in plain words ("DNS"). */
  found: { source_id: string; kind: string }[];
}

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

/** The choices for "Quiet is normal for up to" (D260). */
export const QUIET_OK_DAYS = [1, 3, 7, 14, 30] as const;
export type QuietOkDays = (typeof QUIET_OK_DAYS)[number];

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
}

/** GET /api/audit/... (Slice 5): admins and auditors only; reading is itself audited. */
export interface AuditFilters {
  action?: string;
  user_id?: string;
  outcome?: "success" | "failure" | "denied" | "blocked";
  since?: string;
  until?: string;
}

export interface AuditEvent {
  audit_id: number;
  ts: string;
  user_id: string | null;
  username: string | null;
  action: string;
  outcome: "success" | "failure" | "denied";
  ip: string | null;
  detail: Record<string, unknown>;
  /** AI Watch names in the detail were replaced by "a person" (D242). */
  masked?: boolean;
}

export interface AuditLlmCall {
  call_id: string;
  ts: string;
  user_id: string;
  username: string | null;
  provider_id: string;
  model: string;
  locality: "local" | "cloud";
  purpose: string;
  prompt_ref: string;
  sources_in_scope: string[];
  classification_result: "allowed" | "blocked";
  redaction_applied: boolean;
  redaction_counts: Record<string, number> | null;
  prompt_sha256: string | null;
  response_sha256: string | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  latency_ms: number | null;
  /** ADR-0028: time waiting for a free slot, and busy answers retried. */
  queue_wait_ms?: number | null;
  busy_retries?: number | null;
  citation_check: "pass" | "fail" | null;
  error: string | null;
  finished_at: string | null;
  /** Null once the provider was deleted. */
  provider_name?: string | null;
  /** Integrity chain hash, set when the call completed (D61). */
  chain_hash?: string | null;
}

function queryString(values: Record<string, string | number | undefined>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(values)) if (v !== undefined && v !== "") q.set(k, String(v));
  const text = q.toString();
  return text ? `?${text}` : "";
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

/** Health > Speed: one route's page speed over the last 24 hours (since start, if later). */
export interface RouteSpeed {
  route: string;
  requests: number;
  p50_ms: number;
  p95_ms: number;
  max_ms: number;
  db_p50_ms: number;
  wait_p95_ms: number;
  cache_hits: number;
  cached: number;
}

/** Health > Speed: background refreshes of the default views (D147), per hour, oldest first. */
export interface RefreshHours {
  views: number;
  hours: { hour: string; refreshes: number; failed: number }[];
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

export interface ExplainClaim {
  text: string;
  event_ids: string[];
  /** Cites at least one event, and only events that were sent. */
  verified: boolean;
}

export interface ExplainResponse {
  claims: ExplainClaim[];
  citation_check: "pass" | "fail";
  call_id: string;
  events_sent: string[];
  not_found: number;
  sources: string[];
  provider: AskProvider;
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

export const api = {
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
  /** How many of the viewer's sources are not healthy: numbers only, for the rail's dot. */
  healthCount: () =>
    request<{ total: number; not_healthy: number; unhealthy?: number; damaged_files?: number }>(
      "/api/health/count",
    ),
  /** The Inventory's "to review" number for the rail (D258): numbers only, not audited. */
  aiInventoryCount: () =>
    request<{ to_review: number; not_approved?: number }>("/api/ai/inventory/count"),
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
  explain: (
    body: { event_ids: string[]; provider_id?: string; question?: string },
    signal?: AbortSignal,
  ) => request<ExplainResponse>("/api/explain", { ...post(body), signal }),
  providerQueue: (id: string) =>
    request<ProviderQueue>(`/api/ask/providers/${encodeURIComponent(id)}/queue`),
  schedules: () => request<Schedule[]>("/api/schedules"),
  overview: () => request<Overview>("/api/overview").then(shapeOverview),
  auditEvents: (f: AuditFilters, before?: number) =>
    request<AuditEvent[]>(`/api/audit/events${queryString({ ...f, before, limit: 100 })}`),
  auditCalls: (f: AuditFilters, before?: { ts: string; id: string }) =>
    request<AuditLlmCall[]>(
      `/api/audit/llm-calls${queryString({ ...f, before_ts: before?.ts, before_id: before?.id, limit: 100 })}`,
    ),
  /** Server-side CSV of everything matching the filters; the export is audited. */
  auditExport: (log: "events" | "llm-calls", f: AuditFilters) =>
    request<string>(`/api/audit/${log}/export${queryString({ ...f })}`, undefined, true),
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
  reorderPanels: (id: string, scheduleIds: string[]) =>
    request<Dashboard>(
      `/api/dashboards/${encodeURIComponent(id)}/order`,
      put({ schedule_ids: scheduleIds }),
    ),
  setLayout: (id: string, sections: DashboardLayout) =>
    request<Dashboard>(`/api/dashboards/${encodeURIComponent(id)}/layout`, put({ sections })),
  renameSection: (id: string, oldName: string, newName: string) =>
    request<Dashboard>(
      `/api/dashboards/${encodeURIComponent(id)}/sections`,
      patch({ old: oldName, new: newName }),
    ),
  acknowledge: (id: string, scheduleId: string, runId: string) =>
    request<void>(
      `/api/dashboards/${encodeURIComponent(id)}/acknowledge`,
      post({ schedule_id: scheduleId, run_id: runId }),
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
  providers: () => request<ProviderConfig[]>("/api/providers"),
  addProvider: (body: ProviderInput) => request<ProviderConfig>("/api/providers", post(body)),
  updateProvider: (id: string, body: ProviderInput) =>
    request<ProviderConfig>(`/api/providers/${encodeURIComponent(id)}`, patch(body)),
  deleteProvider: (id: string) =>
    request<void>(`/api/providers/${encodeURIComponent(id)}`, { method: "DELETE" }),
  testProvider: (id: string) =>
    request<ProviderHealth>(`/api/providers/${encodeURIComponent(id)}/test`, { method: "POST" }),
  providerRuntime: (id: string) =>
    request<ProviderRuntime>(`/api/providers/${encodeURIComponent(id)}/runtime`),
  askProviders: () => request<AskProvider[]>("/api/ask/providers"),
  /** Ask as a background job (D269): returns at once; poll `askJob` for the steps. */
  askJobs: (body: AskRequest) => request<AskJob>("/api/ask/jobs", post(body)),
  /** The Run click on a click-to-run answer, as a job: the query, then the summary. */
  runJob: (askId: string) =>
    request<AskJob>(`/api/ask/${encodeURIComponent(askId)}/jobs`, post({})),
  askJob: (jobId: string, signal?: AbortSignal) =>
    request<AskJob>(`/api/ask/jobs/${encodeURIComponent(jobId)}`, { signal }),
  askSuggest: (q: string) =>
    request<AskSuggestion[]>(`/api/ask/suggest?q=${encodeURIComponent(q)}`),
  /** "Show events" for one row of an aggregate answer (D173); built by code, runs in Logs. */
  askDrill: (askId: string, values: Record<string, Cell>) =>
    request<AskDrill>(`/api/ask/${encodeURIComponent(askId)}/drill`, post({ values })),
  columns: () => request<ColumnInfo[]>("/api/schema/columns"),
  authState: () => request<AuthState>("/api/auth/state"),
  setup: (body: { token: string; username: string; password: string }) =>
    request<SignedIn>("/api/setup", post(body)),
  login: (body: { username: string; password: string }) =>
    request<SignedIn>("/api/auth/login", post(body)),
  logout: () => request<void>("/api/auth/logout", { method: "POST" }),
  /** Where to send the browser for single sign-on; a link token finishes an invite or reset. */
  startSso: (linkToken?: string) =>
    request<{ url: string }>(
      "/api/auth/sso/start",
      post(linkToken ? { link_token: linkToken } : {}),
    ),
  sources: () => request<Source[]>("/api/sources"),
  templates: () => request<TemplateInfo[]>("/api/templates"),
  templateChanges: () => request<TemplateChange[]>("/api/templates/changes"),
  drafts: () => request<DraftInfo[]>("/api/templates/drafts"),
  draft: (id: string) => request<Draft>(`/api/templates/drafts/${encodeURIComponent(id)}`),
  createDraft: (body: {
    template_id: string;
    from_template?: string | null;
    sample: DraftSampleInput;
  }) => request<Draft>("/api/templates/drafts", post(body)),
  updateDraft: (id: string, body: { yaml?: string; sample?: DraftSampleInput }) =>
    request<Draft>(`/api/templates/drafts/${encodeURIComponent(id)}`, put(body)),
  deleteDraft: (id: string) =>
    request<void>(`/api/templates/drafts/${encodeURIComponent(id)}`, { method: "DELETE" }),
  previewDraft: (id: string, yaml?: string) =>
    request<DraftPreview>(
      `/api/templates/drafts/${encodeURIComponent(id)}/preview`,
      post(yaml === undefined ? {} : { yaml }),
    ),
  aiDraft: (id: string, providerId: string) =>
    request<Draft>(
      `/api/templates/drafts/${encodeURIComponent(id)}/ai-draft`,
      post({ provider_id: providerId }),
    ),
  /** `sha256` is the preview the admin reviewed; the server refuses a draft saved since. */
  approveDraft: (id: string, sha256: string) =>
    request<TemplateApproval>(
      `/api/templates/drafts/${encodeURIComponent(id)}/approve`,
      post({ sha256 }),
    ),
  users: () => request<ManagedUser[]>("/api/users"),
  inviteUser: (body: { username: string; role: Role }) =>
    request<{ user: ManagedUser; invite_token: string }>("/api/users", post(body)),
  updateUser: (id: string, body: { role?: Role; disabled?: boolean; view_ai_people?: boolean }) =>
    request<ManagedUser>(`/api/users/${encodeURIComponent(id)}`, patch(body)),
  resetUser: (id: string) =>
    request<{ reset_token: string }>(`/api/users/${encodeURIComponent(id)}/reset`, {
      method: "POST",
    }),
  setPasswordFromLink: (body: { token: string; password: string }) =>
    request<void>("/api/account/password", post(body)),
  searches: () => request<SavedSearch[]>("/api/searches"),
  createSearch: (body: SavedSearchInput) => request<SavedSearch>("/api/searches", post(body)),
  updateSearch: (body: SavedSearchInput) =>
    request<SavedSearch>(`/api/searches/${encodeURIComponent(body.id)}`, put(body)),
  verifySearch: (id: string, verified: boolean) =>
    request<SavedSearch>(`/api/searches/${encodeURIComponent(id)}/verified`, put({ verified })),
  deleteSearch: (id: string) =>
    request<void>(`/api/searches/${encodeURIComponent(id)}`, { method: "DELETE" }),
  runSearch: (id: string, body: { params: Record<string, string>; start?: string }) =>
    request<QueryResult>(`/api/searches/${encodeURIComponent(id)}/run`, post(body)),
  exportSearch: (id: string) => requestText(`/api/searches/${encodeURIComponent(id)}/export`),
  importSearch: (yamlText: string) => postYaml<SavedSearch>("/api/searches/import", yamlText),
  tokens: () => request<ApiToken[]>("/api/tokens"),
  createToken: (body: { label: string; days: number }) =>
    request<ApiToken & { token: string }>("/api/tokens", post(body)),
  revokeToken: (id: string) =>
    request<void>(`/api/tokens/${encodeURIComponent(id)}`, { method: "DELETE" }),
  signOutUser: (id: string) =>
    request<void>(`/api/users/${encodeURIComponent(id)}/signout`, { method: "POST" }),
  groups: () => request<SourceGroup[]>("/api/groups"),
  groupSuggestions: () => request<GroupSuggestion[]>("/api/groups/suggestions"),
  acceptGroupSuggestion: (body: {
    kind: GroupSuggestion["kind"];
    key: string;
    source_ids: string[];
  }) => request<SourceGroup>("/api/groups/suggestions/accept", post(body)),
  createGroup: (body: { name: string; description: string }) =>
    request<SourceGroup>("/api/groups", post(body)),
  deleteGroup: (id: string) =>
    request<void>(`/api/groups/${encodeURIComponent(id)}`, { method: "DELETE" }),
  setGroupSources: (id: string, sourceIds: string[]) =>
    request<SourceGroup>(
      `/api/groups/${encodeURIComponent(id)}/sources`,
      put({ source_ids: sourceIds }),
    ),
  setGroupMembers: (id: string, userIds: string[]) =>
    request<SourceGroup>(
      `/api/groups/${encodeURIComponent(id)}/members`,
      put({ user_ids: userIds }),
    ),
  sourceSettings: () => request<{ allowed_roots: string[] }>("/api/sources/settings"),
  addSource: (body: SourceInput) =>
    request<Source & { otlp_token?: string | null }>("/api/sources", post(body)),
  rotateOtlpToken: (id: string) =>
    request<{ token: string }>(`/api/sources/${encodeURIComponent(id)}/otlp-token`, {
      method: "POST",
    }),
  setKeepContent: (id: string, keep: boolean) =>
    request<Source>(`/api/sources/${encodeURIComponent(id)}`, patch({ otlp_keep_content: keep })),
  /** The hooks plugin for an OTLP source (ADR-0026): issues a new token for the source. */
  claudePlugin: (id: string, body: ClaudePluginRequest) =>
    postForFile(`/api/sources/${encodeURIComponent(id)}/claude-plugin`, body),
  agentAccounts: (days = 30, w?: Window) =>
    request<AgentAccounts>(`/api/agents/accounts?days=${days}${windowQuery(w)}`),
  personAlerts: (person: string) =>
    request<AlertList>(`/api/alerts?state=all&person=${encodeURIComponent(person)}`),
  aiSession: (id: string, days = 30) =>
    request<SessionTimeline>(`/api/ai/sessions/${encodeURIComponent(id)}?days=${days}`),
  aiSessionSummary: (id: string, days = 30) =>
    request<SessionSummary>(`/api/ai/sessions/${encodeURIComponent(id)}/summary?days=${days}`),
  plugins: () => request<PluginsInfo>("/api/plugins"),
  browserExtension: () => request<BrowserExtensionInfo>("/api/browser-extension"),
  refusalRule: () =>
    request<{ enabled: boolean; threshold: number; window_minutes: number }>(
      "/api/rules/builtin/refusals",
    ),
  setRefusalRule: (body: { enabled: boolean; threshold: number }) =>
    request<{ enabled: boolean; threshold: number; window_minutes: number }>(
      "/api/rules/builtin/refusals",
      { method: "PUT", body: JSON.stringify(body) },
    ),
  ssoSettings: () => request<SsoSettings>("/api/settings/sso"),
  ssoTest: () => request<{ ok: boolean; message: string }>("/api/settings/sso/test", post({})),
  newOtlpToken: (sourceId: string, name: string) =>
    request<OtlpToken & { token: string }>(
      `/api/sources/${encodeURIComponent(sourceId)}/otlp-tokens`,
      post({ name }),
    ),
  revokeOtlpToken: (sourceId: string, tokenId: string) =>
    request<OtlpToken>(
      `/api/sources/${encodeURIComponent(sourceId)}/otlp-tokens/${encodeURIComponent(tokenId)}`,
      { method: "DELETE" },
    ),
  testOtlpToken: (sourceId: string, tokenId: string) =>
    request<{ status: number; ok: boolean; detail: string; session_id: string }>(
      `/api/sources/${encodeURIComponent(sourceId)}/otlp-tokens/${encodeURIComponent(tokenId)}/test`,
      post({}),
    ),
  claudePluginInfo: () => request<ClaudePluginInfo>("/api/sources/claude-plugin"),
  agentConfig: (id: string, os: "windows" | "linux") =>
    requestText(`/api/sources/${encodeURIComponent(id)}/agent-config?os=${os}`),
  testLoki: (body: LokiSettings & { secret?: string }) =>
    request<LokiTestResult>("/api/sources/loki/test", post(body)),
  testApiSource: (body: {
    kind: "m365" | "anthropic" | "proxmox";
    m365?: M365Settings;
    anthropic?: AnthropicSettings;
    proxmox?: ProxmoxSettings;
    credentials: ApiCredentials;
  }) => request<ApiTestResult>("/api/sources/api/test", post(body)),
  replaceCredentials: (id: string, credentials: ApiCredentials) =>
    request<void>(`/api/sources/${encodeURIComponent(id)}/credentials`, put(credentials)),
  discoverSources: (path: string) =>
    request<DiscoveryReport>("/api/sources/discover", post({ path })),
  /** Admins: change a source's label. Only new events take it (SPEC 6.2). */
  setSourceTimezone: (id: string, timezone: string) =>
    request<Source>(`/api/sources/${encodeURIComponent(id)}`, patch({ timezone })),
  /** Days to keep; the nightly retention job applies it (F44). Audited. */
  setSourceRetention: (id: string, retention_days: number) =>
    request<Source>(`/api/sources/${encodeURIComponent(id)}`, patch({ retention_days })),
  /** Push sources: "Quiet is normal for up to N days"; null turns it off (D260). */
  setSourceQuietOk: (id: string, quiet_ok_days: QuietOkDays | null) =>
    request<Source>(`/api/sources/${encodeURIComponent(id)}`, patch({ quiet_ok_days })),
  /** Feeds, first-run history, or the Loki query; the stored credential is kept (F44). */
  setConnectorSettings: (id: string, connector: Record<string, unknown>) =>
    request<Source>(`/api/sources/${encodeURIComponent(id)}`, patch({ connector })),
  classifySource: (id: string, classification: "local_only" | "cloud_allowed") =>
    request<Source>(`/api/sources/${encodeURIComponent(id)}`, patch({ classification })),
  /** null is the generic parser, "auto" the Automatic one (ADR-0012). New lines only. */
  setSourceParser: (id: string, templateId: string | null) =>
    request<Source>(`/api/sources/${encodeURIComponent(id)}`, patch({ template_id: templateId })),
  sourceWatches: () => request<SourceWatch[]>("/api/sources/watches"),
  /** null turns the alert off. Admins only; audited. */
  setSourceWatch: (id: string, quietAfterS: number | null, targetIds: string[]) =>
    request<SourceWatch | null>(
      `/api/sources/${encodeURIComponent(id)}/watch`,
      put({ quiet_after_s: quietAfterS, target_ids: targetIds }),
    ),
  alertNotify: (id: string) =>
    request<AlertNotify>(`/api/sources/${encodeURIComponent(id)}/alert-notify`),
  /** Admins only; audited. */
  setAlertNotify: (id: string, body: AlertNotify) =>
    request<AlertNotify>(`/api/sources/${encodeURIComponent(id)}/alert-notify`, put(body)),
  /** Admins only. */
  reparseStatus: (id: string) =>
    request<ReparseStatus>(`/api/sources/${encodeURIComponent(id)}/reparse`),
  /** Admins only; audited. Runs in the background. */
  startReparse: (id: string) =>
    request<ReparseJob>(`/api/sources/${encodeURIComponent(id)}/reparse`, { method: "POST" }),
  /** Admins only; audited. Runs the enabled rules over a done job's rewritten rows, once;
   * after a partial run, only the rules that did not complete. */
  runReparseRules: (id: string, jobId: string) =>
    request<ReparseJob>(
      `/api/sources/${encodeURIComponent(id)}/reparse/${encodeURIComponent(jobId)}/rules`,
      { method: "POST" },
    ),
  deleteSource: (id: string) =>
    request<void>(`/api/sources/${encodeURIComponent(id)}`, { method: "DELETE" }),
  meta: () => request<Meta>("/api/meta"),
  install: () => request<{ name: string }>("/api/install"),
  setInstall: (name: string) => request<{ name: string }>("/api/install", put({ name })),
  health: () => request<Health>("/api/health"),
  /** Server-side CSV of the same query, audited as an export. */
  exportCsv: (body: QueryRequest) => request<string>("/api/query/export", post(body), true),
  refineQuery: (body: { sql: string; field: string; value: string | null; exclude: boolean }) =>
    request<{ sql: string }>("/api/query/refine", post(body)),
  mcpSettings: () => request<McpSettings>("/api/mcp/settings"),
  saveMcpSettings: (body: { enabled: boolean; endpoint_local: boolean }) =>
    request<McpSettings>("/api/mcp/settings", put(body)),
  facets: (body: FacetRequest) => request<FacetResponse>("/api/search/facets", post(body)),
  searchPresets: () => request<SearchPreset[]>("/api/search/presets"),
  healthChecks: () => request<HealthChecks>("/api/health-checks"),
  handoff: (body: { target_id: string; event_ids: string[]; note: string }) =>
    request<{ target_id: string; sent: number; withheld_local_only: number; not_found: number }>(
      "/api/handoff",
      post(body),
    ),
  enrichment: () => request<EnrichmentStatus>("/api/enrichment"),
  setEnrichmentAuto: (auto_update: boolean) =>
    request<EnrichmentStatus>("/api/enrichment/settings", put({ auto_update })),
  places: () => request<Places>("/api/enrichment/places"),
  m365SignInClasses: () => request<SignInClasses>("/api/m365/signin-classes"),
  m365Overview: (window: PageWindow) =>
    request<M365Overview>(`/api/m365/overview?window=${window}&tz=${viewerZone()}`),
  dashboardSections: (window: PageWindow, part?: DashboardPart) =>
    request<DashboardSections>(
      `/api/dashboard/sections?window=${window}${part ? `&part=${part}` : ""}&tz=${viewerZone()}`,
    ).then(shapeSections),
  setPlaces: (body: { approved_countries: string[]; internal_networks: string[] }) =>
    request<Places>("/api/enrichment/places", put(body)),
  setFeed: (id: string, body: { enabled?: boolean; key?: string }) =>
    request<EnrichmentFeed>(`/api/enrichment/feeds/${encodeURIComponent(id)}`, put(body)),
  updateFeed: (id: string) =>
    request<EnrichmentFeed>(`/api/enrichment/feeds/${encodeURIComponent(id)}/update`, post({})),
  uploadFeed: (id: string, file: Blob) =>
    request<EnrichmentFeed>(`/api/enrichment/feeds/${encodeURIComponent(id)}/upload`, {
      method: "POST",
      body: file,
    }),
  integrity: () => request<IntegrityStatus>("/api/integrity"),
  verifyIntegrity: () => request<IntegritySeal>("/api/integrity/verify", post({})),
  integrityReport: (days: number) =>
    request<Record<string, unknown>>(`/api/integrity/report?days=${days}`),
  saveIntegritySettings: (body: { target_ids: string[]; send_seals: boolean }) =>
    request<IntegritySettings>("/api/integrity/settings", put(body)),
  setAiDataLevel: (id: string, level: DataLevel | null) =>
    request<AiService>(
      `/api/ai/services/${encodeURIComponent(id)}/data-level`,
      put({ data_level: level }),
    ),
  addressHolders: (ip: string, at?: string) =>
    request<AddressHolders>(
      `/api/addresses/${encodeURIComponent(ip)}${at ? `?at=${encodeURIComponent(at)}` : ""}`,
    ),
  addWatchedDevice: (body: WatchedDeviceInput) =>
    request<{ device_id: string }>("/api/health-checks/devices", post(body)),
  changeWatchedDevice: (id: string, body: WatchedDeviceInput) =>
    request<{ device_id: string }>(
      `/api/health-checks/devices/${encodeURIComponent(id)}`,
      put(body),
    ),
  removeWatchedDevice: (id: string) =>
    request<void>(`/api/health-checks/devices/${encodeURIComponent(id)}`, { method: "DELETE" }),
  identities: () => request<Identities>("/api/identities"),
  setIdentityDomains: (domains: string[]) =>
    request<string[]>("/api/identities/domains", put({ domains })),
  setIdentityAlias: (alias: string, person: string | null) =>
    request<IdentityAlias[]>("/api/identities/aliases", put({ alias, person })),
  entityRisk: (start?: string, end?: string) =>
    request<RiskResponse>(`/api/entities/risk${queryString({ start, end })}`),
  entityGraph: (q: {
    mode: "entity" | "ai";
    kind?: GraphKind;
    value?: string;
    start?: string;
    end?: string;
  }) => {
    const p = new URLSearchParams({ mode: q.mode });
    if (q.kind) p.set("kind", q.kind);
    if (q.value) p.set("value", q.value);
    if (q.start) p.set("start", q.start);
    if (q.end) p.set("end", q.end);
    return request<EntityGraph>(`/api/entities/graph?${p.toString()}`);
  },
  inventoryMatches: (values: string[], start?: string, end?: string) => {
    const p = new URLSearchParams();
    for (const v of values) p.append("value", v);
    if (start) p.set("start", start);
    if (end) p.set("end", end);
    return request<{ matches: Record<string, InventoryMatch[]> }>(
      `/api/inventory/matches?${p.toString()}`,
    );
  },
  addressCoverage: (value: string, start?: string, end?: string) => {
    const p = new URLSearchParams({ value });
    if (start) p.set("start", start);
    if (end) p.set("end", end);
    return request<AddressCoverage>(`/api/inventory/coverage?${p.toString()}`);
  },
  addressSection: (ip: string, name: AddressSectionName, start?: string, end?: string) =>
    request<AddressSection>(
      `/api/addresses/${encodeURIComponent(ip)}/sections/${name}${queryString({ start, end })}`,
    ),
  entityLookup: (q: string) =>
    request<{ hits: LookupHit[]; days: number }>(
      `/api/entities/lookup?${new URLSearchParams({ q }).toString()}`,
    ),
  entitySummary: (q: {
    kind: "user" | "ip" | "host";
    value: string;
    start?: string;
    end?: string;
  }) => {
    const p = new URLSearchParams({ kind: q.kind, value: q.value });
    if (q.start) p.set("start", q.start);
    if (q.end) p.set("end", q.end);
    return request<EntitySummary>(`/api/entities/summary?${p.toString()}`);
  },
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
  healthSpeed: () => request<RouteSpeed[]>("/api/health-checks/speed"),
  healthRefreshes: () => request<RefreshHours>("/api/health-checks/refreshes"),
  aiCatalog: () => request<AiService[]>("/api/ai/catalog"),
  setAiServiceStatus: (id: string, status: AiStatus) =>
    request<AiService>(`/api/ai/services/${encodeURIComponent(id)}/status`, put({ status })),
  addAiService: (body: {
    id: string;
    name: string;
    vendor: string;
    kind: string;
    domains: string[];
  }) => request<AiService>("/api/ai/services", post(body)),
  deleteAiService: (id: string) =>
    request<void>(`/api/ai/services/${encodeURIComponent(id)}`, { method: "DELETE" }),
  aiMcpRules: () => request<AiMcpRule[]>("/api/ai/mcp-rules"),
  personAi: (person: string, days: number) =>
    request<PersonAi>(`/api/ai/people/${encodeURIComponent(person)}/activity?days=${days}`),
  personHosts: (person: string, days: number) =>
    request<PersonHostsData>(`/api/people/${encodeURIComponent(person)}/hosts?days=${days}`),
  personTimeline: (person: string, days: number) =>
    request<PersonTimelineData>(`/api/people/${encodeURIComponent(person)}/timeline?days=${days}`),
  eventAround: (id: string, at: string) =>
    request<EventAround>(
      `/api/events/${encodeURIComponent(id)}/around?at=${encodeURIComponent(at)}`,
    ),
  /** 404 when the event is not an admin change; `ids` are one grouped change's records. */
  adminChange: (id: string, at: string, ids: string[] = []) =>
    request<AdminChange>(
      `/api/events/${encodeURIComponent(id)}/admin-change?${new URLSearchParams([
        ["at", at],
        ...ids.map((i) => ["ids", i]),
      ]).toString()}`,
    ),
  library: () => request<QueryLibrary>("/api/library"),
  liveStreams: () =>
    request<{ stream_id: string; client: string; started_at: string; label: string }[]>(
      "/api/search/live/streams",
    ),
  stopLiveStream: (id: string) =>
    request<void>(`/api/search/live/streams/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /** D220: whether Auditors may run SQL (off by default; admins change it). */
  auditorSql: () => request<{ enabled: boolean }>("/api/settings/auditor-sql"),
  setAuditorSql: (enabled: boolean) =>
    request<{ enabled: boolean }>("/api/settings/auditor-sql", put({ enabled })),
  backupSettings: () => request<BackupSettings>("/api/settings/backups"),
  setBackupSettings: (body: { enabled: boolean; at_time: string; keep: number }) =>
    request<BackupSettings>("/api/settings/backups", put(body)),
  liveLimit: () => request<{ minutes: number }>("/api/settings/live"),
  setLiveLimit: (minutes: number) =>
    request<{ minutes: number }>("/api/settings/live", put({ minutes })),
  askTimeLimit: () => request<AskTimeLimit>("/api/settings/ask-time-limit"),
  /** null: follow the install's configuration again (D277). */
  setAskTimeLimit: (seconds: number | null) =>
    request<AskTimeLimit>("/api/settings/ask-time-limit", put({ seconds })),
  libraryCopy: (pack: string, id: string) =>
    request<SavedSearch>(
      `/api/library/${encodeURIComponent(pack)}/${encodeURIComponent(id)}/copy`,
      { method: "POST" },
    ),
  addPack: (pack: string, queryIds: string[], dashboardId?: string) =>
    request<{
      dashboard_id: string;
      /** `existing`: already on that dashboard, so nothing was made. */
      added: { query_id: string; search_id: string; schedule_id: string; existing?: boolean }[];
    }>(
      `/api/library/${encodeURIComponent(pack)}/dashboard`,
      post({ query_ids: queryIds, ...(dashboardId ? { dashboard_id: dashboardId } : {}) }),
    ),
  libraryReplace: (pack: string, id: string) =>
    request<SavedSearch>(
      `/api/library/${encodeURIComponent(pack)}/${encodeURIComponent(id)}/replace`,
      { method: "POST" },
    ),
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
  compileSearch: (text: string, top?: string) =>
    request<CompiledSearch>("/api/search/compile", post({ text, top })),
  query: (body: QueryRequest) =>
    request<QueryResult>("/api/query", { method: "POST", body: JSON.stringify(body) }),
  // The app's own rows, with SQL the server builds (owner, 2026-11-08).
  personM365: (person: string, name: PersonM365List, days: number) =>
    request<QueryResult>(
      `/api/people/${encodeURIComponent(person)}/m365?name=${name}&days=${days}`,
    ),
  personRecord: (person: string, days: number) =>
    request<PersonRecordData>(
      `/api/people/${encodeURIComponent(person)}/record?days=${days}&tz=${viewerZone()}`,
    ),
  m365List: (
    name: keyof M365Overview["lists"],
    start: string,
    end: string,
    filter?: { cls: string; mode: string },
  ) => {
    const p = new URLSearchParams({ name, start, end, ...(filter ?? {}) });
    return request<QueryResult>(`/api/m365/list?${p.toString()}`);
  },
  sourceEventCounts: () => request<QueryResult>("/api/sources/event-counts"),
  sourceParserMix: () => request<QueryResult>("/api/sources/parser-mix"),
};

// --- Response shapes the Dashboard maps over (owner, 2026-11-03; D194) ------------------
// A body without a list, or with something else where a list belongs, gets an empty list,
// so one odd response never takes the page down ("e.map is not a function").

function list<T>(v: unknown): T[] {
  return Array.isArray(v) ? (v as T[]) : [];
}

function shapeHistory(h: unknown): SectionHistory {
  const x = (h ?? {}) as Partial<SectionHistory>;
  return { compared: Boolean(x.compared), since: x.since ?? null, starts: x.starts ?? null };
}

function shapeSeries(v: unknown): SectionSeries[] {
  return list<SectionSeries>(v).map((s) => ({ ...s, counts: list<number>(s.counts) }));
}

export function shapeSections(d: DashboardSections): DashboardSections {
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
          history: shapeHistory(det.history),
        }
      : null,
  };
}

export function shapeWatch(s: AiWatchSummary): AiWatchSummary {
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

export function shapeOverview(o: Overview): Overview {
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

/** A window as chosen: either side may be open. */
type Window = { start?: string; end?: string };

/** `&start=...&end=...` for the sides given, or nothing. */
function windowQuery(w?: Window): string {
  return (
    (w?.start ? `&start=${encodeURIComponent(w.start)}` : "") +
    (w?.end ? `&end=${encodeURIComponent(w.end)}` : "")
  );
}
