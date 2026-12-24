import { put, queryString, request, viewerZone } from "./core";
import type { SignInClassFilter } from "./dashboard";
import type { GeoInfo, QueryResult } from "./search";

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
  geo?: GeoInfo | null;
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
   * login") or their template, not on Sign-in succeeded. */
  succeeded_by_line?: number;
  /** False where How it connects names no card by its line (no View people in AI usage on an
   * address's or a host's page): `succeeded_by_line`'s cards are named by their template. */
  lines_named?: boolean;
  /** Sign-ins by outcome, each opening its rows in Logs (D158). */
  sign_in_slices?: { key: SignInClassFilter; label: string; count: number; search_sql: string }[];
  first_seen: string | null;
  last_seen: string | null;
  sources: string[];
  activities: EntityActivity[];
  targets: { kind: "host" | "user"; value: string; events: number }[];
  search_sql: string;
  geo: GeoInfo | null;
  /** An address's or a host's page without View people in AI usage: no activity names its
   * user and no user is listed; true only when a name was left out (owner, 2026-12-06). */
  names_hidden?: boolean;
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

/** Who had an address at a time (ADR-0020 row 1). */
export interface AddressHolders {
  ip: string;
  at: string;
  max_age_hours: number;
  holders: { kind: "user" | "host"; name: string; last_seen: string; events: number }[];
  /** What held the address at the time, with how it was matched (ADR-0029 / D107). */
  spans: AddressSpan[];
  /** Without View people in AI usage (ADR-0029 G6): no span names a person, and sign-ins
   * and people are left out. */
  masked: boolean;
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
  /** Without View people in AI usage: a person column's names read "Hidden". */
  masked?: boolean;
}

export default {
  /** Who had `ip` at `at`, or from `since` to `at` (an AI usage row's hour). */
  addressHolders: (ip: string, at?: string, since?: string) =>
    request<AddressHolders>(
      `/api/addresses/${encodeURIComponent(ip)}${queryString({ at, since })}`,
    ),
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
  personHosts: (person: string, days: number) =>
    request<PersonHostsData>(`/api/people/${encodeURIComponent(person)}/hosts?days=${days}`),
  personTimeline: (person: string, days: number) =>
    request<PersonTimelineData>(`/api/people/${encodeURIComponent(person)}/timeline?days=${days}`),
  // The app's own rows, with SQL the server builds (owner, 2026-11-08).
  personM365: (person: string, name: PersonM365List, days: number) =>
    request<QueryResult>(
      `/api/people/${encodeURIComponent(person)}/m365?name=${name}&days=${days}`,
    ),
  personRecord: (person: string, days: number) =>
    request<PersonRecordData>(
      `/api/people/${encodeURIComponent(person)}/record?days=${days}&tz=${viewerZone()}`,
    ),
};
