/** Flow's numbers (ADR-0059): the last 60 seconds, what is due to be drawn, the rows, and
 * the counts beside them. No drawing and no clock of its own: callers pass the playhead, in
 * the server's time, so live and replay run the same code. Counts always come from the
 * seconds the server sent, never from dashes. */

export type WhoKind = "person" | "device" | "address" | "hidden" | "others" | "none";

/** Events of one second that share a source, kind, outcome, and who. `others` is what the
 * server folded in a flood: `folded` says how many groups it stands for. */
export interface FlowGroup {
  source: string;
  kind: string;
  outcome: string | null;
  /** High or Critical severity. */
  high: boolean;
  who: string | null;
  who_kind: WhoKind;
  address: string | null;
  n: number;
  folded: number;
}

/** What one row of the table is counted under. */
export type Tag = Omit<FlowGroup, "n" | "folded">;

/** One second's totals. Sent again when a late line changes them: they replace the second. */
export interface FlowSecond {
  t: string;
  n: number;
  groups: FlowGroup[];
}

/** Events the playhead has reached: a group, and the second (ms) they happened in. */
export interface Arrival extends FlowGroup {
  second: number;
}

/** One dash: a single event, or a longer one standing for `n`. */
export type Dash = Arrival;

/** The seconds held, each by its start (ms): the window, and what is still ahead of the
 * playhead. */
export type Flow = ReadonlyMap<number, FlowSecond>;

export const WINDOW_MS = 60_000;
const SECOND_MS = 1000;
const BAD = new Set(["failed", "denied"]);

/** Drawn amber, and on to the person it hit. */
export function isBad(outcome: string | null): boolean {
  return outcome !== null && BAD.has(outcome);
}

export function emptyFlow(): Flow {
  return new Map();
}

function groupKey(g: FlowGroup): string {
  return JSON.stringify([g.source, g.kind, g.outcome, g.high, g.who_kind, g.who, g.address]);
}

/** The flow with these seconds put in, each replacing what it said before, and without what
 * has left the window at `now`. */
export function addSeconds(flow: Flow, seconds: FlowSecond[], now: number): Flow {
  const keeps = (t: number) => t > now - WINDOW_MS;
  const next = new Map([...flow].filter(([t]) => keeps(t)));
  for (const s of seconds) {
    const t = Date.parse(s.t);
    if (keeps(t)) next.set(t, s);
  }
  return next;
}

/** The window at `now`: the 60 seconds the playhead reached last. */
function* inWindow(flow: Flow, now: number): Generator<[number, FlowGroup]> {
  for (const [t, s] of flow)
    if (t <= now && t > now - WINDOW_MS) for (const g of s.groups) yield [t, g];
}

/** How many of `who` failed or were denied at `kind` in the window. */
export function badOf(flow: Flow, now: number, who: string, whoKind: WhoKind, kind: string) {
  let n = 0;
  for (const [, g] of inWindow(flow, now))
    if (isBad(g.outcome) && g.who === who && g.who_kind === whoKind && g.kind === kind) n += g.n;
  return n;
}

/** How many High and Critical events the window holds. */
export function highOf(flow: Flow, now: number): number {
  let n = 0;
  for (const [, g] of inWindow(flow, now)) if (g.high) n += g.n;
  return n;
}

/** Whether an address is in a network as the server names one: "203.0.113", or an address
 * that is its own. */
export function inNetwork(address: string | null, network: string): boolean {
  return address !== null && (address === network || address.startsWith(`${network}.`));
}

/** How many sign-ins from these networks failed in the window. */
export function triesOf(flow: Flow, now: number, networks: string[]): number {
  let n = 0;
  for (const [, g] of inWindow(flow, now))
    if (isBad(g.outcome) && g.kind === "Authentication")
      if (networks.some((net) => inNetwork(g.address, net))) n += g.n;
  return n;
}

/** Between 0 and 1, the same for the same text: where in its second a group's first event
 * goes, so single events do not all leave on the stroke of the second. */
function phase(text: string): number {
  let h = 2166136261;
  for (let i = 0; i < text.length; i++) h = Math.imul(h ^ text.charCodeAt(i), 16777619);
  return ((h >>> 0) % 1000) / 1000;
}

/** The events the playhead passed going from `from` to `to`, at the pace they happened:
 * a second's events are spread evenly in it. Steps that meet give each event once. A late
 * line behind the playhead changes the counts and the marks, and sends no dash. */
export function due(flow: Flow, from: number, to: number): Arrival[] {
  const out: Arrival[] = [];
  for (const [second, s] of flow) {
    if (second + SECOND_MS <= from || second >= to) continue;
    const share = (at: number) => Math.min(1, Math.max(0, (at - second) / SECOND_MS));
    for (const g of s.groups) {
      const shift = phase(`${second} ${groupKey(g)}`);
      const passed = (at: number) => Math.floor(g.n * share(at) + shift);
      const n = passed(to) - passed(from);
      if (n > 0) out.push({ ...g, n, second });
    }
  }
  return out;
}

function merge(xs: Arrival[], key: (a: Arrival) => string, as: (a: Arrival) => Arrival) {
  const out = new Map<string, Arrival>();
  for (const x of xs) {
    const k = key(x);
    const have = out.get(k);
    if (have) {
      have.n += x.n;
      have.second = Math.min(have.second, x.second);
      have.high ||= x.high;
    } else out.set(k, { ...as(x) });
  }
  return [...out.values()];
}

const OTHERS = { who: null, who_kind: "others", address: null, folded: 0 } as const;

/** `xs` in at most `room` dashes, every event in one of them. Tried in turn: a dash per
 * event; a dash per group; the busiest groups with the rest folded per source and kind;
 * one dash for everything. */
function fold(xs: Arrival[], room: number): Dash[] {
  if (!xs.length) return [];
  if (xs.reduce((n, x) => n + x.n, 0) <= room)
    return xs.flatMap((x) => Array.from({ length: x.n }, () => ({ ...x, n: 1 })));
  const groups = merge(xs, groupKey, (x) => x).sort((a, b) => b.n - a.n);
  if (groups.length <= room) return groups;
  const lane = (x: Arrival) => JSON.stringify([x.source, x.kind, x.outcome, x.high]);
  const lanes = merge(groups, lane, (x) => ({ ...x, ...OTHERS })).sort((a, b) => b.n - a.n);
  const keep = room - lanes.length;
  if (keep >= 0)
    return [
      ...groups.slice(0, keep),
      ...merge(groups.slice(keep), lane, (x) => ({ ...x, ...OTHERS })),
    ];
  return [
    ...lanes.slice(0, room - 1),
    ...merge(
      lanes.slice(room - 1),
      () => "",
      (x) => x,
    ),
  ];
}

/** The dashes to start now, with `travelling` already on screen and at most `max` at once
 * (70 on Logs, 90 on the Live page). What has no room is held for the next call. Failed and
 * denied events are never folded into a dash with others, and get up to half the room. */
export function planDashes(
  arrivals: Arrival[],
  travelling: number,
  max: number,
): { dashes: Dash[]; held: Arrival[] } {
  const room = Math.max(0, max - travelling);
  const all = merge(
    arrivals,
    (x) => `${x.second} ${groupKey(x)}`,
    (x) => x,
  );
  if (!room) return { dashes: [], held: merge(all, groupKey, (x) => x) };
  const bad = all.filter((x) => isBad(x.outcome));
  const rest = all.filter((x) => !isBad(x.outcome));
  const wants = bad.reduce((n, x) => n + x.n, 0);
  const restWants = rest.reduce((n, x) => n + x.n, 0);
  const badRoom = Math.min(wants, Math.max(Math.ceil(room / 2), room - restWants));
  const restRoom = room - badRoom;
  return {
    dashes: [...fold(bad, badRoom), ...(restRoom ? fold(rest, restRoom) : [])],
    held: restRoom ? [] : merge(rest, groupKey, (x) => x),
  };
}

/** What a column of the picture is ranked by. */
export type By = "source" | "kind" | "who" | "address";

/** One row of a column. The rest row takes every event that no other row does. */
export interface Row {
  key: string;
  name: string;
  /** What `name` is, in the who column; empty in the others. */
  kind: WhoKind | "";
  rest: boolean;
}

const REST: Row = { key: "", name: "", kind: "", rest: true };

/** A group's row in a column, or null when it can only be in the rest: folded in a flood, or
 * an event that names no one. People this viewer may not see share the row "Hidden". */
function rowOf(g: Tag, by: By): Row | null {
  const name = g[by];
  if (name === null || name === "") return null;
  const kind = by === "who" ? g.who_kind : by === "address" ? "address" : "";
  return { key: `${kind} ${name}`, name, kind, rest: false };
}

function slotOf(rows: Row[], g: Tag, by: By): number {
  const key = rowOf(g, by)?.key;
  const own = key === undefined ? -1 : rows.findIndex((r) => !r.rest && r.key === key);
  return own >= 0 ? own : rows.findIndex((r) => r.rest);
}

/** The rows of a column, at most `slots` with the rest row: the busiest, and always the two
 * with the most failures. A row that stays keeps its place, so nothing jumps while it is
 * read. With `hold` the rows stay as they are, unless an event has no row to go to. */
export function rankRows(
  flow: Flow,
  now: number,
  by: By,
  slots: number,
  was: Row[] = [],
  hold = false,
): Row[] {
  const seen = new Map<string, { row: Row; n: number; bad: number }>();
  let nameless = false;
  let lost = false;
  for (const [, g] of inWindow(flow, now)) {
    lost ||= slotOf(was, g, by) < 0;
    const row = rowOf(g, by);
    if (!row) {
      nameless = true;
      continue;
    }
    const have = seen.get(row.key) ?? { row, n: 0, bad: 0 };
    have.n += g.n;
    if (isBad(g.outcome)) have.bad += g.n;
    seen.set(row.key, have);
  }
  if (hold && !lost) return was;
  const byKey = (a: { row: Row }, b: { row: Row }) => (a.row.key < b.row.key ? -1 : 1);
  const order = [...seen.values()].sort((a, b) => b.n - a.n || byKey(a, b));
  const rest = nameless || order.length > slots;
  const room = rest ? slots - 1 : slots;
  const failing = order.filter((x) => x.bad).sort((a, b) => b.bad - a.bad || byKey(a, b));
  const has = new Set([...new Set([...failing.slice(0, 2), ...order])].slice(0, room));
  const want = order.filter((x) => has.has(x)).map((x) => x.row);
  const stays = was.filter((r) => want.some((w) => w.key === r.key && !r.rest));
  const comes = want.filter((w) => !stays.some((r) => r.key === w.key));
  return [...stays, ...comes, ...(rest ? [REST] : [])];
}

/** The three columns, left to right. `whoBy` is the switch over the last one. */
export interface Columns {
  source: Row[];
  kind: Row[];
  who: Row[];
  whoBy: "who" | "address";
}

/** Where a group sits in the picture: its row in each column. */
export function place(cols: Columns, g: Tag): [number, number, number] {
  return [
    slotOf(cols.source, g, "source"),
    slotOf(cols.kind, g, "kind"),
    slotOf(cols.who, g, cols.whoBy),
  ];
}

/** What was clicked: a row, or one second of a lane. */
export interface Pick {
  column: "source" | "kind" | "who";
  row: Row;
  second?: number;
}

/** Whether the pick covers a group of the second `t`. A rest row covers what has no other. */
export function matches(cols: Columns, pick: Pick, g: Tag, t: number): boolean {
  if (pick.second !== undefined && pick.second !== t) return false;
  const by = pick.column === "who" ? cols.whoBy : pick.column;
  const own = cols[pick.column][slotOf(cols[pick.column], g, by)];
  return own !== undefined && own.key === pick.row.key && own.rest === pick.row.rest;
}

export interface Tally {
  n: number;
  /** Failed or denied, and how many of them were denied. */
  bad: number;
  denied: number;
  high: number;
  /** Some of it is covered by the pick, or nothing is picked. */
  lit: boolean;
}

export interface Mark {
  second: number;
  ok: number;
  bad: number;
  high: boolean;
}

/** Everything the page says about the window at `now`, from one reading of it, so each
 * column adds up to the total. `into` and `onward` are the lines drawn, by `from,to` row,
 * with whether the pick covers them. */
export interface Picture {
  total: Tally;
  /** Events the pick covers; the total when nothing is picked. */
  picked: number;
  source: Tally[];
  kind: Tally[];
  who: Tally[];
  marks: Mark[][];
  into: Map<string, boolean>;
  onward: Map<string, boolean>;
}

export function picture(flow: Flow, now: number, cols: Columns, pick: Pick | null): Picture {
  const zero = (): Tally => ({ n: 0, bad: 0, denied: 0, high: 0, lit: !pick });
  const marks = cols.kind.map(() => new Map<number, Mark>());
  const out: Picture = {
    total: zero(),
    picked: 0,
    source: cols.source.map(zero),
    kind: cols.kind.map(zero),
    who: cols.who.map(zero),
    marks: [],
    into: new Map(),
    onward: new Map(),
  };
  for (const [t, g] of inWindow(flow, now)) {
    const [s, k, w] = place(cols, g);
    const bad = isBad(g.outcome);
    const lit = !!pick && matches(cols, pick, g, t);
    if (lit || !pick) out.picked += g.n;
    for (const x of [out.total, out.source[s], out.kind[k], out.who[w]]) {
      if (!x) continue;
      x.n += g.n;
      if (bad) x.bad += g.n;
      if (g.outcome === "denied") x.denied += g.n;
      if (g.high) x.high += g.n;
      x.lit ||= lit;
    }
    out.into.set(`${s},${k}`, lit || !!out.into.get(`${s},${k}`));
    out.onward.set(`${k},${w}`, lit || !!out.onward.get(`${k},${w}`));
    const lane = marks[k];
    if (!lane) continue;
    const m = lane.get(t) ?? { second: t, ok: 0, bad: 0, high: false };
    m[bad ? "bad" : "ok"] += g.n;
    m.high ||= g.high && !bad;
    lane.set(t, m);
  }
  out.marks = marks.map((m) => [...m.values()]);
  return out;
}
