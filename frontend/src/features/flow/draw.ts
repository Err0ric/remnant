import { type Columns, type Dash, type Picture, WINDOW_MS, isBad, place } from "@/lib/flow";
import { type Geometry, type Point, type Track, piece, track } from "./geometry";

const SPEED = 0.56; // pixels a millisecond, the same for every dash
const TAIL = 26; // the path a dash just used stays lit for a moment, in four pieces
const TINT_MS = 900;
const COOL_MS = 9000; // a mark goes from ice to graphite
const COOL_STEPS = 9;

export interface Colors {
  line: string;
  lit: string;
  ice: string;
  warn: string;
  high: string;
  /** Ice to graphite, as a mark ages. */
  cooling: string[];
}

/** The theme's colors, from the tokens. */
export function readColors(el: Element): Colors {
  const css = getComputedStyle(el);
  const token = (name: string) => css.getPropertyValue(`--${name}`).trim();
  const [ice, graphite] = [token("series-ice"), token("series-graphite")];
  return {
    line: token("border-strong"),
    lit: token("accent-text"),
    ice,
    warn: token("warn"),
    high: token("sev-h-solid"),
    cooling: Array.from({ length: COOL_STEPS + 1 }, (_, i) =>
      i === 0 ? ice : `color-mix(in srgb, ${ice}, ${graphite} ${(i / COOL_STEPS) * 100}%)`,
    ),
  };
}

/** A dash on its way: what it stands for, where it is, and its rows by column. */
export interface Travelling {
  dash: Dash;
  slots: [number, number, number];
  track: Track;
  gone: number;
  size: number;
  hit: boolean;
}

function pathOf(geo: Geometry, [s, k, w]: [number, number, number]): Track {
  return track([...geo.into(s, k), ...geo.onward(k, w)]);
}

export function launch(dash: Dash, geo: Geometry, cols: Columns): Travelling | null {
  const slots = place(cols, dash);
  if (slots.some((i) => i < 0)) return null;
  const size = Math.min(56, 16 + 4.5 * Math.log2(dash.n));
  return { dash, slots, track: pathOf(geo, slots), gone: 0, size, hit: false };
}

/** The dash after its rows moved or the stage changed size: as far along as it was. */
export function reroute(t: Travelling, geo: Geometry, cols: Columns): Travelling | null {
  const to = launch(t.dash, geo, cols);
  return to && { ...to, hit: t.hit, gone: (t.gone / t.track.length) * to.track.length };
}

/** A row that just sent or received something, by "s" or "w" and its place. */
export type Tints = Map<string, { left: number; bad: boolean }>;

/** Moves the dashes on by `ms`, and tints the row each one reaches. */
export function advance(dashes: Travelling[], tints: Tints, ms: number): Travelling[] {
  for (const [k, t] of tints) if ((t.left -= ms / TINT_MS) <= 0) tints.delete(k);
  return dashes.filter((d) => {
    d.gone += ms * SPEED;
    if (d.gone > d.track.length && !d.hit) {
      d.hit = true;
      tints.set(`w${d.slots[2]}`, { left: 1, bad: isBad(d.dash.outcome) });
    }
    return d.gone - d.size - TAIL * 4 <= d.track.length;
  });
}

function line(c: CanvasRenderingContext2D, points: Point[]): void {
  if (!points.length) return;
  c.beginPath();
  points.forEach(([x, y], i) => (i ? c.lineTo(x, y) : c.moveTo(x, y)));
  c.stroke();
}

interface Scene {
  geo: Geometry;
  cols: Columns;
  pic: Picture;
  /** The playhead; the marks drift off with it. */
  now: number;
  colors: Colors;
  dashes: Travelling[];
  tints: Tints;
  /** Something is picked or pointed at: the rest steps back. */
  focused: boolean;
  covers: (d: Dash) => boolean;
  /** One second of one lane is picked. */
  second?: number;
}

export function draw(c: CanvasRenderingContext2D, height: number, s: Scene): void {
  const { geo, cols, pic, colors } = s;
  c.clearRect(0, 0, geo.width, height);
  c.lineJoin = "round";
  for (const [key, t] of s.tints) {
    const [box, rows] = key[0] === "s" ? [geo.source, cols.source] : [geo.who, cols.who];
    c.globalAlpha = t.left * (key[0] === "s" ? 0.1 : 0.17);
    c.fillStyle = t.bad ? colors.warn : colors.ice;
    const top = geo.rowTop(Number(key.slice(1)), rows.length) + 3;
    c.fillRect(box.x, top, box.w, geo.rowHeight - 6);
  }
  // The paths the last minute used, the picked ones on top.
  const paths = [
    ...[...pic.into].map(([k, lit]) => ({ k, lit, of: geo.into })),
    ...[...pic.onward].map(([k, lit]) => ({ k, lit, of: geo.onward })),
  ].sort((a, b) => Number(a.lit) - Number(b.lit));
  for (const { k, lit, of } of paths) {
    const [from, to] = k.split(",").map(Number) as [number, number];
    c.strokeStyle = lit ? colors.lit : colors.line;
    c.globalAlpha = s.focused && !lit ? 0.45 : 1;
    c.lineWidth = lit ? 1.5 : 1;
    line(c, of(from, to));
  }
  marks(c, s);
  for (const d of s.dashes) {
    const { track: t, gone, size } = d;
    const on = s.focused && !s.covers(d.dash) ? 0.18 : 1;
    const bad = isBad(d.dash.outcome);
    c.strokeStyle = d.dash.high ? colors.high : bad ? colors.warn : colors.ice;
    c.lineWidth = 1.5;
    for (let i = 0; i < 4; i++) {
      c.globalAlpha = on * (0.6 - i * 0.14);
      line(c, piece(t, gone - size - TAIL * (i + 1), gone - size - TAIL * i));
    }
    c.globalAlpha = on;
    c.lineWidth = 4;
    if (bad) {
      // Two short pieces: told apart without the color.
      line(c, piece(t, gone - size, gone - size * 0.6));
      line(c, piece(t, gone - size * 0.4, gone));
    } else line(c, piece(t, gone - size, gone));
  }
  c.globalAlpha = 1;
}

/** Every second of the last minute leaves a mark on its lane that cools and drifts off:
 * above the line what went through, below it what failed or was denied. */
function marks(c: CanvasRenderingContext2D, { geo, pic, now, colors, focused, second }: Scene) {
  const most = Math.max(6, ...pic.marks.flatMap((m) => m.map((x) => Math.max(x.ok, x.bad))));
  const tall = (n: number, max: number) =>
    Math.max(3, Math.min(max, max * Math.sqrt(n / most) + 1));
  pic.marks.forEach((lane, k) => {
    const y = geo.laneY(k);
    c.globalAlpha = 1;
    c.fillStyle = colors.line;
    c.fillRect(geo.lanes.x, y - 0.5, geo.lanes.w, 1);
    const lit = !focused || pic.kind[k]!.lit;
    for (const m of lane) {
      const age = now - m.second;
      const x = geo.lanes.x + geo.lanes.w - (age / 1000) * geo.cell;
      const left = Math.max(x, geo.lanes.x);
      const w = Math.min(x + geo.cell - 2, geo.lanes.x + geo.lanes.w) - left;
      if (w <= 0) continue;
      const own = lit && (second === undefined || second === m.second);
      c.globalAlpha = (own ? 1 : 0.25) * (1 - 0.55 * (age / WINDOW_MS));
      if (m.ok) {
        const step = Math.min(COOL_STEPS, Math.floor((age / COOL_MS) * COOL_STEPS));
        c.fillStyle = m.high ? colors.high : colors.cooling[step]!;
        const h = tall(m.ok, 14);
        c.fillRect(left, y - 1 - h, w, h);
      }
      if (m.bad) {
        c.fillStyle = colors.warn;
        c.fillRect(left, y + 1, w, tall(m.bad, 11));
      }
    }
  });
}
