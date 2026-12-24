import { navigate } from "@/lib/route";
import { seedSearch } from "@/lib/searchSeed";
import { TIME_RANGES, type LogsRange } from "@/lib/search";

/**
 * Dashboard drill-through (ADR-0039): the server sends each number's query with `{from}`
 * and `{to}`; this fills them with the window's bounds and opens Search, which runs it
 * through the guard on the viewer's own sources like anything typed.
 */
export interface Drill {
  sql: string;
  from: string;
  to: string;
  /** "Dashboard > Identity > Failed sign-ins". */
  origin: string;
  /** The range Logs opens on, where it is wider than the window (its times are then written
   * in the query). */
  reads?: { from: string; to: string };
  /** One sentence after the window, where the query reads more than the number counted. */
  note?: string;
}

/** A browser session's drill names no person (D242), so it reads every account's records on
 * the row's devices in its time; the Logs page says so (owner, 2026-11-26). */
export function devicesNote(devices: number): string {
  return `Includes all activity from ${devices > 1 ? "these devices" : "this device"} in this time.`;
}

const SCROLL_KEY = "dashboard.scroll";

const iso = (s: string) => new Date(s).toISOString().replace(".000Z", "+00:00");

const when = (s: string) =>
  new Date(s).toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });

/** The query with the bounds filled in, as Search will show it. Only the bounds' own
 * literals are filled: a value written into the query (a name holding `{from}`) has its
 * quotes doubled, so it never reads as one (T104). */
export function drillSql(d: Pick<Drill, "sql" | "from" | "to">): string {
  return d.sql
    .replaceAll("TIMESTAMPTZ '{from}'", `TIMESTAMPTZ '${iso(d.from)}'`)
    .replaceAll("TIMESTAMPTZ '{to}'", `TIMESTAMPTZ '${iso(d.to)}'`);
}

/** The query for Search: the window's bounds become {{start}} and {{end}}, filled from
 * Search's time range, so changing the range works and a saved copy does not freeze on
 * the Dashboard's dates (owner, 2026-10-31). */
export function placeholderSql(sql: string): string {
  return sql
    .replaceAll("TIMESTAMPTZ '{from}'", "{{start}}")
    .replaceAll("TIMESTAMPTZ '{to}'", "{{end}}");
}

/** The smallest Search range that covers `from`, so the query reads only those days. */
export function coveringRange(from: string, now: Date = new Date()): LogsRange {
  const back = now.getTime() - new Date(from).getTime();
  const fit = TIME_RANGES.find((r) => r.ms !== null && r.ms >= back && r.id !== "15m");
  // Logs opens on the drill's own window (Custom); this is what a preset falls back to.
  return fit && fit.id !== "all" && fit.id !== "15m" ? fit.id : "30d";
}

export function openDrill(d: Drill): void {
  const reads = d.reads ?? d;
  try {
    window.sessionStorage.setItem(SCROLL_KEY, String(Math.round(window.scrollY)));
  } catch {
    // Storage blocked: Back still returns to the Dashboard, at the top.
  }
  seedSearch({
    sql: placeholderSql(d.sql),
    range: coveringRange(reads.from),
    window: { from: reads.from, to: reads.to },
    origin: `From ${d.origin}, ${when(d.from)} to ${when(d.to)}${d.note ? `. ${d.note}` : ""}`,
  });
  navigate("logs");
}

/** The scroll position the Dashboard left for Search, taken once. */
export function takeDashboardScroll(): number | null {
  try {
    const v = window.sessionStorage.getItem(SCROLL_KEY);
    window.sessionStorage.removeItem(SCROLL_KEY);
    return v === null ? null : Number(v);
  } catch {
    return null;
  }
}
