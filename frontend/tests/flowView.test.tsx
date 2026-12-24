import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { FlowView } from "@/features/flow/FlowView";
import type { FlowFeed } from "@/features/flow/feed";
import { type FlowRow, addRows } from "@/features/flow/rows";
import { type Tag, WINDOW_MS } from "@/lib/flow";
import { BOB, T0, at, fakeCanvas, group, pinClock, play, second, tag } from "./flowFixtures";

pinClock();

const COLUMNS = ["message", "event_id"];
const RESULT = {
  columns: COLUMNS, rows: [], row_count: 0, truncated: false, elapsed_ms: 0,
  executed_sql: "SELECT message, event_id FROM events", sources: ["fw-edge"],
}; // prettier-ignore

const row = (s: number, message: string, change: Partial<Tag> = {}): FlowRow => ({
  row: [message, `id-${message}`],
  tag: tag(change),
  second: T0 + s * 1000,
});

const show = (feed: FlowFeed, rows: FlowRow[] = [], playing = true) =>
  render(<FlowView feed={feed} playing={playing} rows={rows} result={RESULT} maxDashes={70} />);
const button = (name: RegExp) => screen.getByRole("button", { name });

describe("the picture on Logs", () => {
  const SECONDS = [second(10, group(1200)), second(11, group(3, BOB)), second(40, group(5))];

  it("says the last minute up to the playhead, not what is still to come", () => {
    fakeCanvas();
    show(play(SECONDS));
    expect(screen.getByText("1,203 events in the last minute, 3 failed or denied")).toBeVisible();
    act(() => void vi.advanceTimersByTime(11_000));
    expect(screen.getByText("1,208 events in the last minute, 3 failed or denied")).toBeVisible();
  });

  it("shows the rows of what is clicked, with the exact count, and clears by the chip", () => {
    fakeCanvas();
    show(play(SECONDS), [row(11, "sign-in failed", BOB), row(10, "allow tcp"), row(40, "later")]);
    expect(screen.queryByText("later")).toBeNull(); // the playhead is not there yet
    fireEvent.click(button(/^fw-edge:/));
    const rows = within(screen.getByRole("region", { name: "Rows of the picture" }));
    expect(rows.getByText("1,200 events")).toBeVisible();
    expect(rows.getByText("The newest 1 are listed")).toBeVisible();
    expect(rows.getByText("allow tcp")).toBeVisible();
    expect(rows.queryByText("sign-in failed")).toBeNull();
    fireEvent.click(rows.getByRole("button", { name: "Stop showing only fw-edge" }));
    expect(rows.getByText("Newest events")).toBeVisible();
    expect(rows.getByText("sign-in failed")).toBeVisible();
  });

  it("picks one second of a lane from the keyboard, and keeps its rows after it drifts off", () => {
    fakeCanvas();
    show(play(SECONDS), [row(10, "allow tcp")]);
    fireEvent.keyDown(button(/^Network activity:/), { key: "ArrowRight" });
    const rows = within(screen.getByRole("region", { name: "Rows of the picture" }));
    expect(rows.getByText("Network activity at 12:00:10 PM")).toBeVisible();
    act(() => void vi.advanceTimersByTime(WINDOW_MS));
    expect(rows.getByText("1,200 events")).toBeVisible();
    expect(rows.getByText("allow tcp")).toBeVisible();
  });

  it("says a dash stands for many in a flood", () => {
    fakeCanvas();
    show(play([second(10, group(90_000))]));
    expect(screen.getByText(/^About 1,500 events a second\./)).toBeVisible();
    expect(button(/^fw-edge: 90,000 events/)).toHaveTextContent("");
    expect(screen.getAllByText("90K").length).toBeGreaterThan(0);
  });
});

describe("rows kept under the picture", () => {
  it("are the newest of each kind, so a flood of one keeps the others", () => {
    const tags = [
      { ...tag(BOB), t: at(10) },
      ...Array.from({ length: 499 }, () => ({ ...tag(), t: at(10) })),
    ];
    const got = addRows([], tags.map((_, i) => [`m${i}`]), tags, T0 + 20_000); // prettier-ignore
    expect(got).toHaveLength(6);
    expect(got.map((r) => r.row[0])).toEqual(["m499", "m498", "m497", "m496", "m495", "m0"]);
  });

  it("leave with their second", () => {
    expect(addRows([row(0, "old")], [], [], T0 + WINDOW_MS)).toEqual([]);
  });
});
