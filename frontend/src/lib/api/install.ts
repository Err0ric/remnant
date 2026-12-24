import type { ErrorKind } from "@/lib/clientErrors";
import type { FailingJob } from "./ai";
import { post, put, queryString, request } from "./core";

export interface ClientErrorRow {
  at: string;
  error_id: string;
  kind: ErrorKind;
  name: string;
  message: string;
  route: string;
  build: string;
  stale: boolean;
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

/** AI Watch's check of new events: how far it has read, and the times it left out. */
export interface AiWatchBehindInfo {
  behind: boolean;
  checked_to: string;
  skipped: { start: string; end: string }[];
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
  /** AI Watch far behind, or with something left out in the last 7 days (admins). */
  ai_watch_behind?: AiWatchBehindInfo | null;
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
  state: HealthState;
  reason: string | null;
  /** A routine recalculation after an update (D294): [days to recalculate, done]. */
  recalculating?: [number, number] | null;
}

export type WatchedDeviceInput = Pick<WatchedDevice, "name" | "match" | "silence_s" | "target_ids">;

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

export default {
  /** How many of the viewer's sources are not healthy: numbers only, for the rail's dot. */
  healthCount: () =>
    request<{ total: number; not_healthy: number; unhealthy?: number; damaged_files?: number }>(
      "/api/health/count",
    ),
  auditEvents: (f: AuditFilters, before?: number) =>
    request<AuditEvent[]>(`/api/audit/events${queryString({ ...f, before, limit: 100 })}`),
  auditCalls: (f: AuditFilters, before?: { ts: string; id: string }) =>
    request<AuditLlmCall[]>(
      `/api/audit/llm-calls${queryString({ ...f, before_ts: before?.ts, before_id: before?.id, limit: 100 })}`,
    ),
  /** Server-side CSV of everything matching the filters; the export is audited. */
  auditExport: (log: "events" | "llm-calls", f: AuditFilters) =>
    request<string>(`/api/audit/${log}/export${queryString({ ...f })}`, undefined, true),
  meta: () => request<Meta>("/api/meta"),
  install: () => request<{ name: string }>("/api/install"),
  setInstall: (name: string) => request<{ name: string }>("/api/install", put({ name })),
  mcpSettings: () => request<McpSettings>("/api/mcp/settings"),
  saveMcpSettings: (body: { enabled: boolean; endpoint_local: boolean }) =>
    request<McpSettings>("/api/mcp/settings", put(body)),
  healthChecks: () => request<HealthChecks>("/api/health-checks"),
  enrichment: () => request<EnrichmentStatus>("/api/enrichment"),
  setEnrichmentAuto: (auto_update: boolean) =>
    request<EnrichmentStatus>("/api/enrichment/settings", put({ auto_update })),
  places: () => request<Places>("/api/enrichment/places"),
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
  addWatchedDevice: (body: WatchedDeviceInput) =>
    request<{ device_id: string }>("/api/health-checks/devices", post(body)),
  removeWatchedDevice: (id: string) =>
    request<void>(`/api/health-checks/devices/${encodeURIComponent(id)}`, { method: "DELETE" }),
  healthSpeed: () => request<RouteSpeed[]>("/api/health-checks/speed"),
  healthRefreshes: () => request<RefreshHours>("/api/health-checks/refreshes"),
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
};
