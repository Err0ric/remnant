import { navigate, pathFor } from "@/lib/route";

/** What a value can be opened as (product pass step 2): an address, a person, a machine,
 * or an AI service. */
export type EntityKind = "ip" | "user" | "host" | "service";

export interface Entity {
  kind: EntityKind;
  value: string;
}

/** Column names whose values are entities, wherever a table shows them: OCSF columns, the
 * names saved searches and panels use, and AI usage's own columns. */
const COLUMNS: Record<string, EntityKind> = {
  actor_user_name: "user",
  user: "user",
  user_name: "user",
  username: "user",
  person: "user",
  who: "user",
  src_endpoint_ip: "ip",
  dst_endpoint_ip: "ip",
  src_ip: "ip",
  dst_ip: "ip",
  ip: "ip",
  address: "ip",
  client_ip: "ip",
  device_hostname: "host",
  src_endpoint_hostname: "host",
  dst_endpoint_hostname: "host",
  hostname: "host",
  host: "host",
  device: "host",
  machine: "host",
  service_id: "service",
};

export function kindForColumn(column: string): EntityKind | null {
  return COLUMNS[column.toLowerCase()] ?? null;
}

/** Placeholders a table can hold that are not an entity. */
function blank(value: string): boolean {
  const v = value.trim();
  return !v || v === "-" || v === "·" || v === "null" || v === "[Unavailable]";
}

export function isEntityValue(value: unknown): value is string {
  return typeof value === "string" && !blank(value);
}

/** The Investigations address for an entity; kept in the fragment, so it never reaches a
 * server or proxy log, like Search (D90). */
export function entitySection(e: Entity, tab?: EntityTab, range?: EntityRange): string {
  return `${e.kind}=${encodeURIComponent(e.value)}${tab ? `&tab=${tab}` : ""}${range ? `&range=${range}` : ""}`;
}

/** A page window named in the address (Ask's direct answer, D276): the page opens on it. */
export type EntityRange = "1h" | "24h" | "7d" | "30d";

export function parseEntityRange(section: string): EntityRange | null {
  const m = /(?:^|&)range=(1h|24h|7d|30d)(?:&|$)/.exec(section);
  return m ? (m[1] as EntityRange) : null;
}

/** The address page at a moment, or over a stretch of one hour (`since` to `at`: an AI
 * usage row's hour, ADR-0048 B8): an AI usage match label opens it, and the page shows
 * who had the address then. */
export function addressAtSection(ip: string, at: string, since?: string | null): string {
  const from = since && since !== at ? `&since=${encodeURIComponent(since)}` : "";
  return `${entitySection({ kind: "ip", value: ip })}&at=${encodeURIComponent(at)}${from}`;
}

function timeIn(section: string, key: string): string | null {
  const m = new RegExp(`(?:^|&)${key}=([^&]+)`).exec(section);
  try {
    const t = m ? decodeURIComponent(m[1] ?? "") : "";
    return t && !Number.isNaN(Date.parse(t)) ? t : null;
  } catch {
    return null;
  }
}

/** The moment, and the start of the stretch, named in an address page's address
 * (`ip=10.20.1.5&at=...&since=...`), if any. */
export function parseEntityAt(section: string): { at: string; since: string | null } | null {
  const at = timeIn(section, "at");
  return at ? { at, since: timeIn(section, "since") } : null;
}

/** A person's page can open on a tab: AI usage and Agents open "AI use" (D189). */
export type EntityTab = "ai";

export function entityHref(e: Entity, tab?: EntityTab, range?: EntityRange): string {
  return `${pathFor("investigate")}#${entitySection(e, tab, range)}`;
}

/** The tab named in an entity address (`user=dana%40example.com&tab=ai`), if any. */
export function parseEntityTab(section: string): EntityTab | null {
  return /(?:^|&)tab=ai(?:&|$)/.test(section) ? "ai" : null;
}

export function parseEntity(full: string): Entity | null {
  const section = full.split("&")[0] ?? "";
  const eq = section.indexOf("=");
  if (eq < 1) return null;
  const kind = section.slice(0, eq) as EntityKind;
  if (!["ip", "user", "host", "service"].includes(kind)) return null;
  try {
    const value = decodeURIComponent(section.slice(eq + 1));
    return isEntityValue(value) ? { kind, value } : null;
  } catch {
    return null;
  }
}

/** Opens the entity's page (a new history entry, so Back returns here). */
export function openEntity(e: Entity, tab?: EntityTab, range?: EntityRange): void {
  navigate("investigate", entitySection(e, tab, range));
}

const IPV4 = /^(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$/;

/** An IPv4 or IPv6 address written whole, as the server's address page takes it. */
export function isIpAddress(value: string): boolean {
  if (IPV4.test(value)) return true;
  if (!value.includes(":") || !/^[0-9a-fA-F:.]+$/.test(value)) return false;
  try {
    new URL(`http://[${value}]/`);
    return true;
  } catch {
    return false;
  }
}
