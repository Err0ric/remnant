import { patch, post, postForFile, put, request, requestText } from "./core";
import type { QueryResult } from "./search";
import type { ReparseLast, TemplateMatch } from "./templates";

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
  /** Server-set: its events can be sign-ins (false: its template rules them out, a DNS log). */
  sign_ins?: boolean;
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

/** The choices for "Quiet is normal for up to" (D260). */
export const QUIET_OK_DAYS = [1, 3, 7, 14, 30] as const;
export type QuietOkDays = (typeof QUIET_OK_DAYS)[number];

export default {
  sources: () => request<Source[]>("/api/sources"),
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
  plugins: () => request<PluginsInfo>("/api/plugins"),
  browserExtension: () => request<BrowserExtensionInfo>("/api/browser-extension"),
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
  deleteSource: (id: string) =>
    request<void>(`/api/sources/${encodeURIComponent(id)}`, { method: "DELETE" }),
  sourceEventCounts: () => request<QueryResult>("/api/sources/event-counts"),
  sourceParserMix: () => request<QueryResult>("/api/sources/parser-mix"),
};
