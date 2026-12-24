import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { LiveRows } from "@/features/live/LiveRows";
import { type LivePick, api } from "@/lib/api";
import { takeSearchSeed } from "@/lib/searchSeed";

const DAY = 86_400_000;

it("opens the rows in Logs with their own times, on a range that holds late events", async () => {
  const start = "2026-12-01T12:00:00.000Z";
  const end = "2026-12-01T12:01:00.000Z";
  const reads_from = new Date(Date.parse(start) - DAY).toISOString();
  const reads_to = new Date(Date.parse(end) + DAY).toISOString();
  const drill =
    "SELECT * FROM events WHERE time_observed >= TIMESTAMPTZ '2026-12-01T12:00:00+00:00'";
  vi.spyOn(api, "liveRows").mockResolvedValue({
    columns: ["message"], rows: [["late"]], row_count: 1, truncated: false, elapsed_ms: 1,
    executed_sql: "", sources: [], drill, reads_from, reads_to,
  }); // prettier-ignore
  const pick = { column: "source", values: ["m365"], rest: false, bad: false, source: null, start, end } as const; // prettier-ignore
  render(
    <QueryClientProvider client={new QueryClient()}>
      <LiveRows
        pick={{ ...pick, values: [...pick.values] }}
        name="m365"
        count={1}
        onClear={() => {}}
      />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: /Open in Logs/ }));
  const seed = takeSearchSeed()!;
  expect(seed.sql).toBe(drill);
  expect(seed.window).toEqual({ from: reads_from, to: reads_to });
  expect(seed.origin).toContain("Live > m365");
});

it("reads the first pick at once, then only the one the arrow keys stop at", async () => {
  vi.useFakeTimers();
  try {
    const read = vi.spyOn(api, "liveRows").mockReturnValue(new Promise(() => {}));
    read.mockClear();
    const client = new QueryClient();
    const picked = (value: string): LivePick => ({
      column: "source", values: [value], rest: false, bad: false, source: null,
      start: "2026-12-01T12:00:00.000Z", end: "2026-12-01T12:01:00.000Z",
    }); // prettier-ignore
    const shown = (pick: LivePick) => (
      <QueryClientProvider client={client}>
        <LiveRows pick={pick} name="m365" count={1} onClear={() => {}} />
      </QueryClientProvider>
    );
    const view = render(shown(picked("a")));
    expect(read).toHaveBeenCalledTimes(1);
    for (const value of ["b", "c", "d"]) {
      view.rerender(shown(picked(value)));
      await act(async () => void (await vi.advanceTimersByTimeAsync(50)));
    }
    expect(read).toHaveBeenCalledTimes(1);
    await act(async () => void (await vi.advanceTimersByTimeAsync(300)));
    expect(read).toHaveBeenCalledTimes(2);
    expect(read.mock.calls[1]![0].values).toEqual(["d"]);
  } finally {
    vi.useRealTimers();
  }
});
