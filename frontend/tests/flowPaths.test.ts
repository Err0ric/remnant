import { describe, expect, it, vi } from "vitest";
import { type Colors, draw, launch } from "@/features/flow/draw";
import { geometry, piece, track } from "@/features/flow/geometry";
import { type Columns, WINDOW_MS, picture, rankRows } from "@/lib/flow";
import { BOB, T0, at, group, pinClock, play } from "./flowFixtures";

pinClock();

describe("the playhead", () => {
  it("stands still when frozen", () => {
    const feed = play([]);
    feed.freeze();
    const was = feed.playhead();
    vi.advanceTimersByTime(5000);
    expect(feed.playhead()).toBe(was);
    expect(feed.playing).toBe(false);
  });
});

describe("paths", () => {
  const cols = { source: [], kind: [], who: [], whoBy: "who" } as const;
  it("start at the row, end at the lane, and stay between the columns", () => {
    const g = geometry(1190, { ...cols, source: [], kind: [], who: [] });
    const p = g.into(0, 3);
    expect(p[0]![0]).toBe(g.source.x + g.source.w);
    expect(p.at(-1)).toEqual([g.lanes.x, g.laneY(3)]);
    expect(p.every(([x]) => x >= g.source.x + g.source.w && x <= g.lanes.x)).toBe(true);
    expect(g.who.x + g.who.w).toBeLessThanOrEqual(1190);
  });

  it("cut a piece by distance, round the corners", () => {
    const t = track([[0, 0], [10, 0], [10, 10]]); // prettier-ignore
    expect(t.length).toBe(20);
    expect(piece(t, 5, 15)).toEqual([[5, 0], [10, 0], [10, 5]]); // prettier-ignore
    expect(piece(t, -9, 4)).toEqual([[0, 0], [4, 0]]); // prettier-ignore
    expect(piece(t, 21, 30)).toEqual([]);
  });
});

/** What is drawn for one event of now: the strokes of the dash itself, and the marks. */
function drawn(change: object) {
  const g = group(1, change);
  const flow = new Map([[T0, { t: at(0), n: 1, groups: [g] }]]);
  const rows = (by: "source" | "kind" | "who") => rankRows(flow, T0, by, 9);
  const cols: Columns = { source: rows("source"), kind: rows("kind"), who: rows("who"), whoBy: "who" }; // prettier-ignore
  const geo = geometry(1190, cols);
  const dash = launch({ ...g, second: T0 }, geo, cols)!;
  dash.gone = dash.track.length / 2;
  const dashes: unknown[] = [];
  const marks: { below: boolean; color: unknown }[] = [];
  const c = {
    lineWidth: 0, strokeStyle: "", fillStyle: "", globalAlpha: 1, lineJoin: "",
    clearRect: () => {}, beginPath: () => {}, moveTo: () => {}, lineTo: () => {},
    stroke() { if (this.lineWidth === 4) dashes.push(this.strokeStyle); },
    fillRect(_x: number, y: number, _w: number, h: number) {
      if (h > 1) marks.push({ below: y > geo.laneY(0), color: this.fillStyle });
    },
  }; // prettier-ignore
  const colors: Colors = { line: "line", lit: "lit", ice: "ice", warn: "amber", high: "orange", cooling: Array<string>(10).fill("ice") }; // prettier-ignore
  draw(c as never, 600, {
    geo, cols, pic: picture(flow, T0, cols, null), now: T0 + WINDOW_MS / 60, colors,
    dashes: [dash], tints: new Map(), focused: false, covers: () => true,
  }); // prettier-ignore
  return { dashes, marks };
}

describe("a failure is told apart without its color (owner, 2026-12-23)", () => {
  it("in two pieces, with its mark below the line, also when it is High", () => {
    expect(drawn({ ...BOB, high: true })).toEqual({
      dashes: ["orange", "orange"],
      marks: [{ below: true, color: "amber" }],
    });
    expect(drawn(BOB).dashes).toEqual(["amber", "amber"]);
  });

  it("while one that went through is one piece, with its mark above, also when it is High", () => {
    expect(drawn({ high: true })).toEqual({
      dashes: ["orange"],
      marks: [{ below: false, color: "orange" }],
    });
  });
});
