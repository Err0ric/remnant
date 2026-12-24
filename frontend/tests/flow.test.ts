import { describe, expect, it } from "vitest";
import {
  type Arrival,
  type By,
  type Columns,
  type Flow,
  type FlowGroup,
  type FlowSecond,
  WINDOW_MS,
  addSeconds,
  due,
  emptyFlow,
  isBad,
  matches,
  picture,
  place,
  planDashes,
  rankRows,
} from "@/lib/flow";

const T0 = Date.parse("2026-12-01T12:00:00Z");
const at = (s: number) => new Date(T0 + s * 1000).toISOString();

function group(change: Partial<FlowGroup> = {}): FlowGroup {
  return {
    source: "vpn",
    kind: "Authentication",
    outcome: "succeeded",
    high: false,
    who: "alice",
    who_kind: "person",
    address: "10.20.1.5",
    n: 1,
    folded: 0,
    ...change,
  };
}
const FAILED = { outcome: "failed" };

function second(s: number, ...groups: FlowGroup[]): FlowSecond {
  return { t: at(s), n: groups.reduce((n, g) => n + g.n, 0), groups };
}
const flowOf = (...seconds: FlowSecond[]) => addSeconds(emptyFlow(), seconds, T0);
const events = (xs: { n: number }[]) => xs.reduce((n, x) => n + x.n, 0);
const arrivals = (n: number, change: Partial<Arrival> = {}): Arrival[] =>
  Array.from({ length: n }, (_, i) => ({
    ...group({ who: `host${i}`, who_kind: "device" }),
    second: T0,
    ...change,
  }));
function columns(flow: Flow, now: number, slots = 9, whoBy: "who" | "address" = "who"): Columns {
  return {
    source: rankRows(flow, now, "source", slots),
    kind: rankRows(flow, now, "kind", slots),
    who: rankRows(flow, now, whoBy, slots),
    whoBy,
  };
}
const count = (flow: Flow, now: number) => picture(flow, now, columns(flow, now), null).total.n;

describe("the 60-second window", () => {
  it("counts a second once however often it is sent, and takes a late line's correction", () => {
    const first = flowOf(second(1, group({ n: 2 })));
    const again = addSeconds(first, [second(1, group({ n: 2 }))], T0 + 3000);
    expect(count(again, T0 + 3000)).toBe(2);
    const late = addSeconds(again, [second(1, group({ n: 3 }), group({ who: "bob" }))], T0);
    expect(count(late, T0 + 3000)).toBe(4);
    const taken = addSeconds(late, [second(1)], T0);
    expect(count(taken, T0 + 3000)).toBe(0);
  });

  it("holds a second from when the playhead reaches it until 60 seconds later", () => {
    const flow = flowOf(second(10, group()));
    expect(count(flow, T0 + 9_999)).toBe(0);
    expect(count(flow, T0 + 10_000)).toBe(1);
    expect(count(flow, T0 + 10_000 + WINDOW_MS - 1)).toBe(1);
    expect(count(flow, T0 + 10_000 + WINDOW_MS)).toBe(0);
  });

  it("is never more than 60 seconds of events", () => {
    const flow = flowOf(...Array.from({ length: 90 }, (_, s) => second(s, group())));
    for (const now of [T0 + 75_000, T0 + 75_400, T0 + 75_999]) expect(count(flow, now)).toBe(60);
  });

  it("forgets what has left it, and never brings a second back", () => {
    const now = T0 + 2 * WINDOW_MS;
    expect(addSeconds(flowOf(second(0, group())), [second(1, group())], now).size).toBe(0);
  });

  it("does not change the flow it was given", () => {
    const flow = flowOf(second(0, group()));
    addSeconds(flow, [second(0, group({ n: 9 }))], T0);
    expect(count(flow, T0)).toBe(1);
  });
});

describe("playback", () => {
  const busy = flowOf(
    second(0, group({ n: 7 }), group({ ...FAILED, who: "bob" })),
    second(1, group({ n: 1 }), group({ who: "carol", n: 250 })),
    second(3, group({ who: "dana", n: 2 })),
  );

  it.each([16, 33, 250, 700, 1000, 5000])("sends every event once in steps of %i ms", (step) => {
    let got = 0;
    for (let t = T0; t < T0 + 5000; t += step) got += events(due(busy, t, t + step));
    expect(got).toBe(261);
  });

  it("keeps to the pace it happened", () => {
    expect(events(due(busy, T0, T0 + 1000))).toBe(8);
    expect(due(busy, T0 + 2000, T0 + 3000)).toEqual([]);
    const half = events(due(busy, T0 + 1000, T0 + 1500));
    expect(half).toBeGreaterThanOrEqual(125);
    expect(half).toBeLessThanOrEqual(126);
  });

  it("does not send single events of a second all at once", () => {
    const many = Array.from({ length: 40 }, (_, i) => group({ who: `host${i}` }));
    const flow = flowOf(second(0, ...many));
    for (let t = 0; t < 1000; t += 250)
      expect(events(due(flow, T0 + t, T0 + t + 250))).toBeLessThan(20);
  });

  it("sends nothing for a late line behind the playhead, and counts it", () => {
    const late = addSeconds(busy, [second(2, group({ n: 4 }))], T0);
    expect(due(late, T0 + 4000, T0 + 5000)).toEqual([]);
    expect(count(late, T0 + 5000)).toBe(265);
  });

  it("plays the same stretch again the same way", () => {
    expect(due(busy, T0, T0 + 1300)).toEqual(due(busy, T0, T0 + 1300));
  });
});

describe("dashes", () => {
  it("is one dash per event while they fit", () => {
    const { dashes, held } = planDashes([{ ...group({ n: 3 }), second: T0 }], 0, 70);
    expect(dashes.map((d) => d.n)).toEqual([1, 1, 1]);
    expect(held).toEqual([]);
  });

  it.each([70, 90])("never draws more than %i, and every event is in a dash", (max) => {
    const many = [
      ...arrivals(5000),
      ...arrivals(300, { source: "fw", outcome: "denied", kind: "Network activity" }),
    ];
    const { dashes, held } = planDashes(many, 0, max);
    expect(dashes.length).toBeLessThanOrEqual(max);
    expect(held).toEqual([]);
    expect(events(dashes)).toBe(5300);
    expect(events(dashes.filter((d) => isBad(d.outcome)))).toBe(300);
  });

  it("counts the dashes already travelling, and holds what has no room", () => {
    const few = planDashes(arrivals(100), 65, 70);
    expect(few.dashes.length).toBeLessThanOrEqual(5);
    expect(events(few.dashes)).toBe(100);
    const none = planDashes(arrivals(100), 70, 70);
    expect(none.dashes).toEqual([]);
    expect(events(none.held)).toBe(100);
  });

  it("keeps a lone failure apart in a flood, with who it hit", () => {
    const flood = [...arrivals(4000), { ...group({ ...FAILED, who: "bob" }), second: T0 }];
    const bad = planDashes(flood, 0, 70).dashes.filter((d) => isBad(d.outcome));
    expect(bad.map((d) => [d.who, d.n])).toEqual([["bob", 1]]);
  });

  it("holds the failures' share when only one dash fits", () => {
    const mixed = [...arrivals(10), ...arrivals(4, FAILED)];
    const { dashes, held } = planDashes(mixed, 69, 70);
    expect(dashes).toHaveLength(1);
    expect(isBad(dashes[0]!.outcome)).toBe(true);
    expect(events(dashes) + events(held)).toBe(14);
  });

  it("holds the same few groups however long the picture is full", () => {
    let held: Arrival[] = [];
    for (let i = 0; i < 50; i++)
      held = planDashes([...held, ...arrivals(100, { second: T0 + i * 1000 })], 70, 70).held;
    expect(events(held)).toBe(5000);
    expect(held.length).toBeLessThanOrEqual(100);
  });
});

describe("rows", () => {
  const now = T0 + 5000;
  const flow = flowOf(
    second(0, group({ n: 9 }), group({ ...FAILED, who: "bob", address: "10.20.1.6", n: 2 })),
    second(1, group({ source: "fw", who: "192.0.2.7", who_kind: "address", n: 5 })),
    second(2, group({ source: "fw", who: null, who_kind: "others", address: null, n: 40 })),
    second(3, group({ source: "fw", who: null, who_kind: "none", address: null, n: 3 })),
    second(4, group({ source: "fw", who: "Hidden", who_kind: "hidden", address: null, n: 4 })),
  );
  const names = (rows: { name: string; rest: boolean }[]) =>
    rows.map((r) => (r.rest ? "(rest)" : r.name));

  it("puts the busiest first, and only as many as fit", () => {
    expect(names(rankRows(flow, now, "source", 9))).toEqual(["fw", "vpn"]);
    const many = flowOf(
      second(0, ...Array.from({ length: 20 }, (_, i) => group({ who: `p${i}`, n: 20 - i }))),
    );
    expect(names(rankRows(many, now, "who", 4))).toEqual(["p0", "p1", "p2", "(rest)"]);
    expect(rankRows(many, now, "who", 20)).toHaveLength(20);
  });

  it("always has a row for the two with the most failures", () => {
    const many = flowOf(
      second(0, ...Array.from({ length: 20 }, (_, i) => group({ who: `p${i}`, n: 50 }))),
      second(1, ...["bob", "carol", "dana"].map((who, i) => group({ ...FAILED, who, n: 3 - i }))),
    );
    const got = names(rankRows(many, now, "who", 6));
    expect(got).toHaveLength(6);
    expect(got).toEqual(expect.arrayContaining(["bob", "carol", "(rest)"]));
    expect(got).not.toContain("dana");
  });

  it("never gives a folded or nameless group a row of its own, and hidden people one between them", () => {
    expect(names(rankRows(flow, now, "who", 9))).toEqual([
      "alice",
      "192.0.2.7",
      "Hidden",
      "bob",
      "(rest)",
    ]);
    expect(names(rankRows(flow, now, "address", 9))).toContain("(rest)");
  });

  it("keeps a row's place while it stays", () => {
    const was = rankRows(flow, now, "source", 9);
    const more = addSeconds(flow, [second(5, group({ n: 500 }))], T0);
    expect(names(rankRows(more, now, "source", 9, was))).toEqual(["fw", "vpn"]);
    expect(names(rankRows(more, now, "source", 9))).toEqual(["vpn", "fw"]);
  });

  it("stays as it is when held, unless an event has no row to go to", () => {
    const was = rankRows(flow, now, "source", 9);
    expect(rankRows(emptyFlow(), now, "source", 9, was, true)).toBe(was);
    const dns = addSeconds(flow, [second(5, group({ source: "dns" }))], T0);
    expect(names(rankRows(dns, now, "source", 9, was, true))).toEqual(["fw", "vpn", "dns"]);
  });

  it("keeps a person and a device of one name apart", () => {
    const same = flowOf(
      second(0, group({ who: "dana", who_kind: "device" }), group({ who: "dana" })),
    );
    expect(rankRows(same, now, "who", 5).map((r) => r.kind)).toEqual(["device", "person"]);
  });

  it.each<[By, number]>([
    ["who", 2],
    ["who", 9],
    ["address", 2],
    ["address", 9],
  ])("adds up to the total in every column, by %s in %i rows", (whoBy, slots) => {
    const p = picture(flow, now, columns(flow, now, slots, whoBy as "who" | "address"), null);
    expect(p.total).toMatchObject({ n: 63, bad: 2 });
    for (const col of [p.source, p.kind, p.who]) {
      expect(events(col)).toBe(63);
      expect(col.reduce((n, r) => n + r.bad, 0)).toBe(2);
    }
    expect(p.marks.flat().reduce((n, m) => n + m.ok + m.bad, 0)).toBe(63);
  });
});

describe("what a click covers", () => {
  const now = T0 + 5000;
  const flow = flowOf(
    second(0, group({ n: 9, high: true })),
    second(
      1,
      group({ source: "fw", kind: "Network activity", outcome: "denied", who: "bob", n: 2 }),
    ),
    second(
      2,
      group({ source: "fw", kind: "Network activity", who: null, who_kind: "others", n: 4 }),
    ),
  );
  const cols = columns(flow, now);
  const row = (column: "source" | "kind" | "who", name: string) =>
    cols[column].find((r) => r.name === name)!;

  it("lights the rows and the lines its events use", () => {
    const p = picture(flow, now, cols, { column: "who", row: row("who", "bob") });
    const lit = (c: "source" | "kind" | "who") =>
      cols[c].filter((_, i) => p[c][i]!.lit).map((r) => r.name);
    expect(lit("source")).toEqual(["fw"]);
    expect(lit("kind")).toEqual(["Network activity"]);
    expect(lit("who")).toEqual(["bob"]);
    expect(p.picked).toBe(2);
    expect(picture(flow, now, cols, null).picked).toBe(15);
    expect(p.source[cols.source.findIndex((r) => r.name === "fw")]).toMatchObject({
      bad: 2,
      denied: 2,
    });
    expect([...p.into.values()].filter(Boolean)).toHaveLength(1);
    expect([...p.onward.values()].filter(Boolean)).toHaveLength(1);
  });

  it("covers one second of a lane, and what has no row of its own", () => {
    const lane = { column: "kind", row: row("kind", "Network activity") } as const;
    const covered = (pick: Parameters<typeof matches>[1]) =>
      [...flow].flatMap(([t, s]) => s.groups.filter((g) => matches(cols, pick, g, t)));
    expect(events(covered(lane))).toBe(6);
    expect(events(covered({ ...lane, second: T0 + 1000 }))).toBe(2);
    expect(events(covered({ column: "who", row: cols.who.find((r) => r.rest)! }))).toBe(4);
  });

  it("marks each second of a lane once, with failures apart and High said", () => {
    const p = picture(flow, now, cols, null);
    const lane = (name: string) => p.marks[cols.kind.findIndex((r) => r.name === name)];
    expect(lane("Authentication")).toEqual([{ second: T0, ok: 9, bad: 0, high: true }]);
    expect(lane("Network activity")).toEqual([
      { second: T0 + 1000, ok: 0, bad: 2, high: false },
      { second: T0 + 2000, ok: 4, bad: 0, high: false },
    ]);
  });

  it("puts a folded dash in the rest row", () => {
    const [folded] = planDashes(
      [{ ...group({ who: null, who_kind: "others" }), second: T0 }],
      0,
      70,
    ).dashes;
    expect(cols.who[place(cols, folded!)[2]]!.rest).toBe(true);
  });
});
