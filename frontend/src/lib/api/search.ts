import { post, postYaml, put, request, requestText } from "./core";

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

export interface ColumnInfo {
  name: string;
  type: string;
  group: string;
  description: string;
  nullable: boolean;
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

export default {
  columns: () => request<ColumnInfo[]>("/api/schema/columns"),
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
  /** Server-side CSV of the same query, audited as an export. */
  exportCsv: (body: QueryRequest) => request<string>("/api/query/export", post(body), true),
  refineQuery: (body: { sql: string; field: string; value: string | null; exclude: boolean }) =>
    request<{ sql: string }>("/api/query/refine", post(body)),
  facets: (body: FacetRequest) => request<FacetResponse>("/api/search/facets", post(body)),
  searchPresets: () => request<SearchPreset[]>("/api/search/presets"),
  handoff: (body: { target_id: string; event_ids: string[]; note: string }) =>
    request<{ target_id: string; sent: number; withheld_local_only: number; not_found: number }>(
      "/api/handoff",
      post(body),
    ),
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
  compileSearch: (text: string, top?: string) =>
    request<CompiledSearch>("/api/search/compile", post({ text, top })),
  query: (body: QueryRequest) =>
    request<QueryResult>("/api/query", { method: "POST", body: JSON.stringify(body) }),
};
