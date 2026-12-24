import { renderHook } from "@testing-library/react";
import { expect, it } from "vitest";
import { useFlowView } from "@/features/flow/useFlowView";
import { isBad } from "@/lib/flow";
import { BOB, group, pinClock, play, second } from "./flowFixtures";

pinClock();
const names = (seconds: Parameters<typeof play>[0], quiet: string[]) => {
  const feed = play(seconds);
  const { result } = renderHook(() => useFlowView(feed, "who", quiet));
  return result.current.view.cols.source.map((r) => (r.rest ? "(rest)" : r.name));
};

it("a quiet source keeps a row, below the ones that send, and has one row once it sends", () => {
  expect(names([second(10, group(5))], ["dns"])).toEqual(["fw-edge", "dns"]);
  expect(names([second(10, group(5))], ["fw-edge"])).toEqual(["fw-edge"]);
});

it("quiet sources take at most three rows, and never push the column past its nine", () => {
  const many = Array.from({ length: 12 }, (_, i) => group(20 - i, { source: `s${i}` }));
  const rows = names([second(10, ...many)], ["q1", "q2", "q3", "q4"]);
  expect(rows).toEqual(["s0", "s1", "s2", "s3", "s4", "(rest)", "q1", "q2", "q3"]);
});

it("a feed narrowed to failures keeps its playhead and counts only those", () => {
  const feed = play([second(10, group(5), group(2, BOB))]);
  const bad = feed.only((g) => isBad(g.outcome));
  expect(bad.playhead()).toBe(feed.playhead());
  expect([...bad.flow.values()].flatMap((s) => s.groups.map((g) => g.n))).toEqual([2]);
  feed.add([second(12, group(4, BOB))]);
  expect([...bad.flow.values()]).toHaveLength(2);
});
