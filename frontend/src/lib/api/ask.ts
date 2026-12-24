import { patch, post, put, request } from "./core";
import type { AddressSectionName } from "./people";
import type { Cell, QueryResult } from "./search";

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

export type AskProvider = Pick<ProviderConfig, "provider_id" | "name" | "model" | "locality">;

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

export default {
  explain: (
    body: { event_ids: string[]; provider_id?: string; question?: string },
    signal?: AbortSignal,
  ) => request<ExplainResponse>("/api/explain", { ...post(body), signal }),
  providerQueue: (id: string) =>
    request<ProviderQueue>(`/api/ask/providers/${encodeURIComponent(id)}/queue`),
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
  askTimeLimit: () => request<AskTimeLimit>("/api/settings/ask-time-limit"),
  /** null: follow the install's configuration again (D277). */
  setAskTimeLimit: (seconds: number | null) =>
    request<AskTimeLimit>("/api/settings/ask-time-limit", put({ seconds })),
};
