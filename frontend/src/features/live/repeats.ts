import { type Cell } from "@/lib/api";
import { WINDOW_MS, isBad } from "@/lib/flow";
import type { ListedEvent } from "./useLiveList";

/** Only these fold, and only at Info: never a failure, a sign-in, anything of a higher
 * severity, or "Other", whose lines no template tells apart (ADR-0059 row 19). */
const FOLDS = new Set(["Process activity", "DNS activity", "Network activity"]);
const INFO = 1;
const REPEATS = 5; // the same line so often in a minute is routine

const cell = (columns: string[], row: Cell[], name: string) => {
  const v = row[columns.indexOf(name)];
  return v === null || v === undefined ? "" : String(v);
};

/** The same line but for its numbers, from the same host for the same user or, where there is
 * none, the same address. */
function shape(columns: string[], e: ListedEvent): string {
  const at = (name: string) => cell(columns, e.row, name);
  const who = at("actor_user_name") || at("src_endpoint_ip");
  const text = at("message").replace(/\d+/g, "#");
  return JSON.stringify([at("source_id"), e.kind, at("device_hostname"), who, text]);
}

const canFold = (columns: string[], e: ListedEvent) =>
  FOLDS.has(e.kind) && !isBad(e.outcome) && Number(cell(columns, e.row, "severity_id")) <= INFO;

/** A command by its name, any other line by its text. */
const label = (message: string) => /COMMAND=(\S+)/.exec(message)?.[1]?.split("/").at(-1) || message;

export interface RepeatedLine {
  n: number;
  /** The newest of them. */
  t: number;
  who: string;
  message: string;
  label: string;
}

/** The repeats of one host and kind of event in the last minute: a part of the one row. */
export interface Repeats {
  key: string;
  source: string;
  kind: string;
  host: string;
  users: string[];
  /** The address, when they all came from one. */
  address: string | null;
  n: number;
  lines: RepeatedLine[];
}

export interface Folded {
  repeats: Repeats[];
  /** The events that keep a row of their own. */
  rows: ListedEvent[];
  /** The shapes that are folded: given back as `was`, so a line seen 5 times in one minute
   * and 4 in the next does not come and go. It has its rows again after a minute without. */
  shapes: ReadonlySet<string>;
}

/** Newest first in, newest first out; "the last minute" is that of the newest event. */
export function foldRepeats(
  columns: string[],
  events: ListedEvent[],
  was: ReadonlySet<string>,
): Folded {
  const newest = events[0]?.t ?? 0;
  const found = events.map((e) => (canFold(columns, e) ? shape(columns, e) : null));
  const count = new Map<string, number>();
  events.forEach((e, i) => {
    const s = found[i];
    if (s && e.t > newest - WINDOW_MS) count.set(s, (count.get(s) ?? 0) + 1);
  });
  const shapes = new Set([...count].filter(([s, n]) => n >= REPEATS || was.has(s)).map(([s]) => s));
  const rows: ListedEvent[] = [];
  const groups = new Map<string, Repeats & { byShape: Map<string, RepeatedLine> }>();
  events.forEach((e, i) => {
    const s = found[i];
    if (!s || !shapes.has(s)) return void rows.push(e);
    if (e.t <= newest - WINDOW_MS) return;
    const at = (name: string) => cell(columns, e.row, name);
    const [source, host] = [at("source_id"), at("device_hostname")];
    const [user, address] = [at("actor_user_name"), at("src_endpoint_ip")];
    const key = JSON.stringify([host || source, e.kind, source, host]);
    const g: Repeats & { byShape: Map<string, RepeatedLine> } = groups.get(key) ?? {
      key, source, kind: e.kind, host, users: [], address, n: 0, lines: [], byShape: new Map(),
    }; // prettier-ignore
    groups.set(key, g);
    g.n++;
    if (user && !g.users.includes(user)) g.users.push(user);
    if (address !== g.address) g.address = null;
    const line = g.byShape.get(s);
    if (line) line.n++;
    else {
      const message = at("message");
      g.byShape.set(s, { n: 1, t: e.t, who: user || address, message, label: label(message) });
    }
  });
  const repeats = [...groups.values()]
    .sort((a, b) => (a.key < b.key ? -1 : 1)) // by host; the same place while it stays
    .map(({ byShape, ...g }) => ({ ...g, lines: [...byShape.values()].sort((a, b) => b.n - a.n) }));
  return { repeats, rows, shapes };
}
