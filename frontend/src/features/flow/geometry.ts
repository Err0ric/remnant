import type { Columns } from "@/lib/flow";

export type Point = [number, number];

const TOP = 36; // the headings
const LANES = 7;
const EDGE = 12;
const PAD = 16; // from a column to its nearest channel
const SECONDS = 60;
const FOOT = 11;

export const HEIGHT = 404;
export const MIN_WIDTH = 860;

export interface Box {
  x: number;
  w: number;
}

/** Where everything is on a stage `width` wide and `height` high: the three columns, and the
 * paths between their rows. A path is straight runs with small round corners: out of the row, along its
 * own channel, into the next. */
export interface Geometry {
  width: number;
  source: Box;
  lanes: Box;
  who: Box;
  /** The width of one second in a lane. */
  cell: number;
  laneTop: (lane: number) => number;
  /** The line a lane's marks sit on. */
  laneY: (lane: number) => number;
  rowTop: (i: number, rows: number) => number;
  laneHeight: number;
  rowHeight: number;
  into: (source: number, lane: number) => Point[];
  onward: (lane: number, who: number) => Point[];
}

/** `from` to `to`, turning into the vertical at `x`. */
function elbow([x1, y1]: Point, x: number, [x2, y2]: Point): Point[] {
  const dy = y2 - y1;
  const r = Math.min(7, Math.abs(dy) / 2);
  const s = Math.sign(dy);
  if (Math.abs(dy) < 1) return [[x1, y1], [x2, y2]]; // prettier-ignore
  const turn = [1, 2, 3, 4].map((i) => (i / 4) * (Math.PI / 2));
  return [
    [x1, y1],
    [x - r, y1],
    ...turn.map((a): Point => [x - r + r * Math.sin(a), y1 + s * r * (1 - Math.cos(a))]),
    [x, y2 - s * r],
    ...turn.map((a): Point => [x + r * (1 - Math.cos(a)), y2 - s * r + s * r * Math.sin(a)]),
    [x2, y2],
  ];
}

export function geometry(width: number, cols: Columns, height = HEIGHT): Geometry {
  const laneH = Math.floor((height - TOP - FOOT) / LANES);
  const rowH = Math.floor(laneH * 0.75);
  const source = { x: EDGE, w: Math.round(width * 0.195) };
  const whoW = Math.round(width * 0.255);
  const who = { x: width - EDGE - whoW, w: whoW };
  const lanesW = Math.round(width * 0.32);
  const free = who.x - source.x - source.w - lanesW;
  const lanes = { x: Math.round(source.x + source.w + free / 2), w: lanesW };
  const channel = (from: number, to: number, i: number, n: number) =>
    from + PAD + (to - from - PAD * 2) * (n < 2 ? 0.5 : i / (n - 1));
  const laneTop = (k: number) => TOP + k * laneH;
  const laneY = (k: number) => laneTop(k) + laneH - 17;
  const rowTop = (i: number, n: number) => TOP + (LANES * laneH - n * rowH) / 2 + i * rowH;
  const rowY = (i: number, n: number) => rowTop(i, n) + rowH / 2;
  const [sources, kinds, whos] = [cols.source.length, cols.kind.length, cols.who.length];
  return {
    width,
    source,
    lanes,
    who,
    cell: lanes.w / SECONDS,
    laneTop,
    laneY,
    rowTop,
    laneHeight: laneH,
    rowHeight: rowH,
    into: (s, k) => {
      const x = source.x + source.w;
      return elbow([x, rowY(s, sources)], channel(x, lanes.x, s, sources), [lanes.x, laneY(k)]);
    },
    onward: (k, w) => {
      const x = lanes.x + lanes.w;
      return elbow([x, laneY(k)], channel(x, who.x, k, kinds), [who.x, rowY(w, whos)]);
    },
  };
}

/** A path with the distance to each of its points. */
export interface Track {
  points: Point[];
  at: number[];
  length: number;
}

export function track(points: Point[]): Track {
  const at = [0];
  for (let i = 1; i < points.length; i++) {
    const [a, b] = [points[i - 1]!, points[i]!];
    at.push(at[i - 1]! + Math.hypot(b[0] - a[0], b[1] - a[1]));
  }
  return { points, at, length: at.at(-1)! };
}

/** The piece of a track between two distances; empty when it is all outside it. */
export function piece(t: Track, from: number, to: number): Point[] {
  const a = Math.max(0, from);
  const b = Math.min(t.length, to);
  if (b <= a) return [];
  const on = (d: number): Point => {
    const i = Math.max(1, t.at.findIndex((x, j) => j > 0 && x >= d)); // prettier-ignore
    const [p, q] = [t.points[i - 1]!, t.points[i]!];
    const f = (d - t.at[i - 1]!) / (t.at[i]! - t.at[i - 1]! || 1);
    return [p[0] + (q[0] - p[0]) * f, p[1] + (q[1] - p[1]) * f];
  };
  return [on(a), ...t.points.filter((_, i) => t.at[i]! > a && t.at[i]! < b), on(b)];
}
