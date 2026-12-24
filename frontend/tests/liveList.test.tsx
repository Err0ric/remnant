import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { FlowFeed } from "@/features/flow/feed";
import { LiveList } from "@/features/live/LiveList";
import { ApiError, api, type LiveFilter, type LiveRows } from "@/lib/api";
import { takeSearchSeed } from "@/lib/searchSeed";
import { T0, at, pinClock, play } from "./flowFixtures";

pinClock();

const ALL: LiveFilter = { bad: false, source: null, pick: null };
const DRILL =
  "SELECT * FROM events WHERE time >= TIMESTAMPTZ '{from}' AND time < TIMESTAMPTZ '{to}'";

/** An event a second, "line N" at second N, as the server answers for a time. */
let every: (s: number) => string[];
function answer(_page: string, _filter: LiveFilter, start: string, end: string): Promise<LiveRows> {
  const found: [number, string][] = [];
  for (let s = (Date.parse(end) - T0) / 1000 - 1; s >= (Date.parse(start) - T0) / 1000; s--)
    for (const line of every(s)) found.push([s, line]);
  return Promise.resolve({
    columns: ["source_id", "message", "event_id"],
    rows: found.map(([, line]) => ["vpn", line, `id ${line}`]),
    placed: found.map(([s]) => ({
      t: at(s), of: every(s).length, kind: "Authentication", outcome: s % 10 ? "allowed" : "denied",
    })),
    row_count: found.length, truncated: false, elapsed_ms: 1, executed_sql: "", sources: ["vpn"],
    drill: DRILL,
  }); // prettier-ignore
}

const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
const lines = () =>
  screen.queryAllByText(/^line /).map((el) => Number(/-?\d+/.exec(el.textContent!)![0]));

function list(feed: FlowFeed, change: Partial<Parameters<typeof LiveList>[0]> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const shown = (more: typeof change) => (
    <QueryClientProvider client={client}>
      <LiveList
        {...{ feed, page: "p1", filter: ALL, name: null, moment: 0, onClear: () => {} }}
        {...change}
        {...more}
      />
    </QueryClientProvider>
  );
  const view = render(shown({}));
  return { ...view, change: (more: typeof change) => view.rerender(shown(more)) };
}

beforeEach(() => {
  every = (s) => [`line ${s}`];
  vi.spyOn(api, "liveRows").mockReset().mockImplementation(answer);
  vi.spyOn(api, "query").mockReturnValue(new Promise(() => {}));
});

describe("the running list on Live", () => {
  it("adds each event at the top when the picture reaches its second, and none before", async () => {
    list(play([], 30));
    await wait(300);
    expect(lines().slice(0, 2)).toEqual([30, 29]);
    expect(lines()).toHaveLength(50); // a page of them
    for (let s = 1; s <= 12; s++) {
      await wait(1000);
      const [newest] = lines();
      expect(newest).toBe(30 + s);
    }
    const asked = vi.mocked(api.liveRows).mock.calls;
    expect(asked.length).toBeLessThanOrEqual(5); // not at every tick
    expect(new Set(lines()).size).toBe(50); // read twice, listed once
  });

  it("finds a line that was written late, in its own place", async () => {
    list(play([], 30));
    await wait(300);
    every = (s) => (s === 28 ? ["line 28", "line 2800"] : [`line ${s}`]);
    await wait(6000);
    const at28 = lines().indexOf(28);
    expect(lines().slice(at28 - 2, at28 + 2)).toContain(2800);
  });

  it.each([
    ["the pointer is on it", (row: HTMLElement) => fireEvent.pointerEnter(row.closest("[data-scroll-x]")!.parentElement!)], // prettier-ignore
    ["a row is open", (row: HTMLElement) => fireEvent.click(row)],
    ["it is on a later page", () => fireEvent.click(screen.getAllByRole("button", { name: "Next" })[0]!)], // prettier-ignore
    ["it is in an order of the reader's own", () => fireEvent.click(screen.getByRole("button", { name: "Message" }))], // prettier-ignore
  ])("stands still while %s, and says how many are new", async (_, read) => {
    list(play([], 30));
    await wait(300);
    read(screen.getByText("line 30"));
    const held = lines();
    await wait(7000);
    expect(lines()).toEqual(held);
    fireEvent.click(screen.getByRole("button", { name: /^[78] new\. Show$/ }));
    fireEvent.pointerLeave(screen.getAllByRole("treegrid")[0]!.closest("[data-scroll-x]")!.parentElement!); // prettier-ignore
    await wait(500);
    expect(lines()[0]).toBeGreaterThanOrEqual(37);
    expect(screen.queryByRole("button", { name: /new\. Show/ })).toBeNull();
  });

  it("stands still with the picture on Pause, and asks for nothing", async () => {
    const feed = play([], 30);
    list(feed);
    await wait(1000);
    feed.freeze();
    await wait(1000);
    const [held, asked] = [lines(), vi.mocked(api.liveRows).mock.calls.length];
    await wait(30_000);
    expect(lines()).toEqual(held);
    expect(vi.mocked(api.liveRows).mock.calls.length).toBe(asked);
  });

  it("starts again at another moment, and lists one second of a mark once", async () => {
    const feed = play([], 30);
    const view = list(feed);
    await wait(300);
    feed.seek(T0 - 600_000, true);
    view.change({ moment: 1 });
    expect(lines()).toEqual([]);
    await wait(500);
    expect(screen.getByText(/^line -600$/)).toBeVisible();
    vi.mocked(api.liveRows).mockClear();
    const pick = { column: "kind", values: ["Authentication"], rest: false, second: T0 - 610_000 };
    view.change({ moment: 1, filter: { ...ALL, pick } as LiveFilter, name: "Authentication" });
    await wait(10_000);
    expect(screen.getAllByText(/^line /)).toHaveLength(1);
    expect(vi.mocked(api.liveRows).mock.calls).toEqual([
      ["p1", { ...ALL, pick }, at(-610), at(-609)],
    ]);
  });

  it("asks once for what an arrow key held down on the picture stops at", async () => {
    const view = list(play([], 30));
    for (const value of ["a", "b", "c"]) {
      await wait(50);
      view.change({ filter: { ...ALL, pick: { column: "who", values: [value], rest: false } } });
    }
    await wait(300);
    expect(vi.mocked(api.liveRows).mock.calls.map((c) => c[1].pick?.values)).toEqual([["c"]]);
  });

  it("says how much of a flood it lists", async () => {
    const real = every;
    every = (s) => real(s);
    vi.mocked(api.liveRows).mockImplementation(async (...asked) => {
      const got = await answer(...asked);
      return { ...got, placed: got.placed.map((p) => ({ ...p, of: 500 })) };
    });
    list(play([], 30));
    await wait(300);
    expect(
      screen.getByText("60 of the last minute's 30,000 are listed, failed and denied first"),
    ).toBeVisible();
  });

  it.each([401, 403])("keeps nothing once it is refused (%d)", async (status) => {
    list(play([], 30));
    await wait(300);
    expect(lines()).not.toEqual([]);
    vi.mocked(api.liveRows).mockRejectedValue(new ApiError(status, "Your access changed"));
    await wait(6000);
    expect(lines()).toEqual([]);
    expect(screen.getByRole("alert")).toHaveTextContent("Your access changed");
  });

  it("keeps its rows over a lost connection, and goes on with the next page", async () => {
    const view = list(play([], 30));
    await wait(300);
    vi.mocked(api.liveRows).mockRejectedValueOnce(new ApiError(409, "not open any more"));
    await wait(6000);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(lines()[0]).toBe(36);
    view.change({ page: null });
    await wait(9000);
    const [last] = lines();
    expect(last).toBeLessThan(45); // what was read before, and no more
    view.change({ page: "p2" });
    await wait(6000);
    expect(lines()[0]).toBeGreaterThan(last! + 5);
    expect(vi.mocked(api.liveRows).mock.lastCall![0]).toBe("p2");
  });

  it("opens the rows in Logs with their own times, on a range that holds late events", async () => {
    list(play([], 30), { name: "vpn" });
    await wait(300);
    fireEvent.click(
      within(screen.getByRole("region", { name: "Latest logs" })).getByRole("button", {
        name: "Open in Logs",
      }),
    );
    const seed = takeSearchSeed()!;
    expect(seed.sql).toContain("TIMESTAMPTZ '2026-12-01T12:00:31+00:00'");
    expect(seed.sql).not.toContain("{from}");
    expect(seed.window).toEqual({ from: at(-29 - 86_400), to: at(31 + 86_400) });
    expect(seed.origin).toContain("Live > vpn");
  });
});
