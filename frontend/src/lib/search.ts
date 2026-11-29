import type { Cell } from "./api";

export const TIME_RANGES = [
  { id: "15m", label: "Last 15 minutes", ms: 15 * 60_000 },
  { id: "1h", label: "Last hour", ms: 3_600_000 },
  { id: "24h", label: "Last 24 hours", ms: 86_400_000 },
  { id: "7d", label: "Last 7 days", ms: 7 * 86_400_000 },
  { id: "30d", label: "Last 30 days", ms: 30 * 86_400_000 },
  { id: "all", label: "All time", ms: null },
] as const;

export type TimeRangeId = (typeof TIME_RANGES)[number]["id"];

/** The fixed windows of Logs: the four presets every page has (ADR-0052 section 3.7). */
export type LogsRange = "1h" | "24h" | "7d" | "30d";
const LOGS_RANGES: readonly string[] = ["1h", "24h", "7d", "30d"];

/** A range from before the five presets, or from a page that still has the old list, as
 * Logs shows it now: "15 minutes" is 1 hour, and "all time" is Custom with no dates. */
export function logsRange(
  id: string | undefined,
  fallback: LogsRange = "24h",
): {
  range: LogsRange;
  /** Custom with both sides open: everything kept. */
  open: boolean;
} {
  if (id === "all") return { range: fallback, open: true };
  if (id === "15m") return { range: "1h", open: false };
  return { range: id && LOGS_RANGES.includes(id) ? (id as LogsRange) : fallback, open: false };
}

export function rangeStart(id: TimeRangeId, now: Date = new Date()): string | undefined {
  const range = TIME_RANGES.find((r) => r.id === id);
  return range?.ms ? new Date(now.getTime() - range.ms).toISOString() : undefined;
}

export const DEFAULT_SQL = [
  "SELECT time, severity_id, source_id, device_hostname, actor_process_name, message, event_id",
  "FROM events",
  "ORDER BY coalesce(time, time_observed) DESC",
].join("\n");

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** SQL to load one full event. The id is validated so only a UUID reaches the SQL text. */
export function eventSql(eventId: string): string | null {
  return UUID.test(eventId) ? `SELECT * FROM events WHERE event_id = '${eventId}' LIMIT 1` : null;
}

/** Raw lines for a page of results, by event id, through the normal guarded query path. */
export function rawSql(eventIds: string[]): string | null {
  const ids = eventIds.filter((id) => UUID.test(id));
  if (ids.length === 0) return null;
  return `SELECT event_id, raw FROM events WHERE event_id IN (${ids.map((id) => `'${id}'`).join(", ")})`;
}

export function formatCell(value: Cell): string {
  if (value === null || value === undefined || value === "") return "·";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

const UTC_STAMP = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|\+00:00)$/;

/** A cell as the results table shows it: UTC times to the second, without the T. */
export function displayCell(value: Cell): string {
  const text = formatCell(value);
  const m = typeof value === "string" ? UTC_STAMP.exec(value) : null;
  return m ? `${m[1]} ${m[2]}` : text;
}

// Plain headers for the columns people see most; the column name stays in the tooltip
// and in SQL. Anything else shows its column name.
const LABELS: Record<string, string> = {
  intel: "Threat intel",
  time: "Time",
  time_observed: "Received",
  severity_id: "Severity",
  // OCSF classification, in words (owner, 2026-11-19: Fields showed status_id, class_uid).
  class_uid: "Event class",
  category_uid: "Category",
  activity_id: "Activity",
  status_id: "Status",
  source_id: "Source",
  device_hostname: "Host",
  device_ip: "Host IP",
  actor_process_name: "Process",
  actor_process_pid: "PID",
  actor_user_name: "User",
  src_endpoint_ip: "Source IP",
  dst_endpoint_hostname: "Destination host",
  src_endpoint_port: "Source port",
  dst_endpoint_ip: "Destination IP",
  dst_endpoint_port: "Destination port",
  message: "Message",
  event_id: "Event ID",
  raw: "Raw",
  parse_status: "Parse status",
  // Names the server's own lists give their columns (the person page's Microsoft 365).
  app: "App",
  outcome: "Outcome",
  operation: "Operation",
  target: "Target",
};

export function columnLabel(name: string): string {
  return LABELS[name] ?? name;
}

export const SEVERITY: Record<number, { label: string; tone: string }> = {
  0: { label: "Unknown", tone: "info" },
  1: { label: "Info", tone: "info" },
  2: { label: "Low", tone: "low" },
  3: { label: "Medium", tone: "medium" },
  4: { label: "High", tone: "high" },
  5: { label: "Critical", tone: "critical" },
  6: { label: "Critical", tone: "critical" },
};

/**
 * Shared grid template for the results table. Every row uses the same column widths,
 * sized from the header and the values on the current page (in ch, since values are
 * monospace), capped so one long value cannot push the rest off screen. One column takes
 * the width that is left and may shrink (its values truncate; the full text is in the
 * expanded row): `message` when the result has it, else the list's own free-text column
 * when it names one (`shrinkFirst`: Microsoft 365 sign-ins' reason) (to `FLEX_MIN_CH`);
 * else the widest of the last column (to `FLEX_MIN_CH`) and a list's app, target, or
 * operation (to `NAME_MIN_CH`, cut in the middle). So an address after a long app name is
 * never the one cut, and a long last column still gives way first (owner, 2026-11-16).
 */
export const FLEX_MIN_CH = 16;
const NAME_MIN_CH = 12;
const NAME_COLUMNS = ["app", "target", "operation"];

/** A list's app, target, or operation: a name cut in the middle when it does not fit. */
export function isNameColumn(name: string): boolean {
  return NAME_COLUMNS.includes(name);
}

export function columnTemplate(
  columns: string[],
  rows: Cell[][],
  indexes: number[],
  maxCh = 48,
  /** Characters shown after a value (the GeoIP label), counted into its width. */
  extra?: (value: Cell) => number,
  /** A free-text column that gives way before the names when there is no message. */
  shrinkFirst?: string,
): string {
  const natural = indexes.map((i) => {
    const name = columns[i] ?? "";
    let longest = columnLabel(name).length;
    for (const row of rows) {
      const value = row[i] ?? null;
      const len = displayCell(value).length + (extra ? extra(value) : 0);
      if (len > longest) longest = len;
      if (longest >= maxCh) break;
    }
    return Math.min(longest, maxCh) + 3; // room for cell padding
  });
  const at = (name?: string) => indexes.findIndex((i) => columns[i] === name);
  const message = at("message") >= 0 ? at("message") : at(shrinkFirst);
  const last = indexes.length - 1;
  let flex = message >= 0 ? message : last;
  if (message < 0) {
    indexes.forEach((i, pos) => {
      if (isNameColumn(columns[i] ?? "") && (natural[pos] ?? 0) > (natural[flex] ?? 0)) flex = pos;
    });
  }
  const least = isNameColumn(columns[indexes[flex] ?? -1] ?? "") ? NAME_MIN_CH : FLEX_MIN_CH;
  const widths = indexes.map((i, pos) => {
    const ch = natural[pos] ?? 0;
    if (pos === flex) return -Math.min(ch, least);
    return columns[i] === "severity_id" ? 12 : ch;
  });
  const parts = widths.map((w) => (w < 0 ? `minmax(${-w}ch, 1fr)` : `${w}ch`));
  return ["32px", ...parts].join(" ");
}

/** {{name}} placeholders in saved-search SQL (start and end come from the time range). */
export function sqlPlaceholders(sql: string): string[] {
  const names = new Set<string>();
  for (const m of sql.matchAll(/\{\{\s*([a-z_][a-z0-9_]{0,31})\s*\}\}/g)) {
    const name = m[1];
    if (name && name !== "start" && name !== "end") names.add(name);
  }
  return [...names];
}

// A parameter's value as the Library writes it into the editor (library.literal): quoted
// text, a number, true, or false.
const LITERAL = String.raw`(?:'(?:[^']|'')*'|-?\d+(?:\.\d+)?|true|false)`;
const KEPT = new Set(["start", "end", "org_domains"]);
const escaped = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** True when `sql` is the library query `packSql` with at most its parameters' values
 * changed (D274): `{{start}}`, `{{end}}`, and `{{org_domains}}` stay as they are; any other
 * placeholder holds a value or itself, the same at every place it is used (`{{ip}}` twice
 * is one address). Any other edit makes it a different query. */
export function sameButValues(sql: string, packSql: string): boolean {
  const parts = packSql.split(/(\{\{\s*[a-z_][a-z0-9_]{0,31}\s*\}\})/);
  const seen = new Set<string>();
  const pattern = parts
    .map((part, i) => {
      const name = part.slice(2, -2).trim();
      if (i % 2 === 0 || KEPT.has(name)) return escaped(part);
      if (seen.has(name)) return `\\k<p_${name}>`;
      seen.add(name);
      return `(?<p_${name}>${LITERAL}|${escaped(part)})`;
    })
    .join("");
  return new RegExp(`^${pattern}$`).test(sql);
}

/** A saved-search id from its name: lowercase, digits, _ and -, at most 64 characters. */
export function slugify(name: string): string {
  return name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 64);
}

export type SortDir = "asc" | "desc";

/** Rows ordered by one column, without changing the input. Numbers compare as numbers,
 * everything else as text (case-insensitive, natural for digits); empty values always
 * sort last. Only the rows already returned are sorted, never the whole result set. */
export function sortRows<T extends Cell[]>(rows: T[], index: number, dir: SortDir): T[] {
  const sign = dir === "asc" ? 1 : -1;
  const empty = (v: Cell | undefined) => v === null || v === undefined || v === "";
  return [...rows].sort((a, b) => {
    const x = a[index];
    const y = b[index];
    if (empty(x) || empty(y)) return empty(x) === empty(y) ? 0 : empty(x) ? 1 : -1;
    if (typeof x === "number" && typeof y === "number") return (x - y) * sign;
    return (
      formatCell(x ?? null).localeCompare(formatCell(y ?? null), undefined, {
        numeric: true,
        sensitivity: "base",
      }) * sign
    );
  });
}
