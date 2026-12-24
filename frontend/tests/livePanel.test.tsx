import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { expect, it, vi } from "vitest";
import { LivePanel, type LiveView } from "@/features/search/LivePanel";
import type { LiveOptions } from "@/lib/liveStream";
import { at, fakeCanvas } from "./flowFixtures";

const streams = vi.hoisted(() => [] as LiveOptions[]);
vi.mock("@/lib/liveStream", async (whole) => ({
  ...(await whole<object>()),
  followLive: (o: LiveOptions) => new Promise<void>(() => streams.push(o)),
}));

function Panel() {
  const [view, setView] = useState<LiveView>("table");
  return (
    <LivePanel
      sql="SELECT * FROM events"
      sources={[]}
      view={view}
      onView={setView}
      onClose={() => {}}
    />
  );
}

const send = (id: string) =>
  act(() => {
    const { onEvent } = streams.at(-1)!;
    onEvent({ type: "start", stream_id: "s", since: at(0), limit_s: 60, poll_s: 2, now: at(75), behind_s: 75 }); // prettier-ignore
    onEvent({ type: "rows", columns: ["message", "event_id"], rows: [[`event ${id}`, id]], cursor: { t: at(1), ids: [id] } }); // prettier-ignore
  });
const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

it("Flow starts by itself after a flood stopped the table", () => {
  fakeCanvas();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Panel />
    </QueryClientProvider>,
  );
  send("one");
  act(() => streams.at(-1)!.onEvent({ type: "end", reason: "too_many", message: "Too many" }));
  const before = streams.length;
  press("Flow");
  expect(streams).toHaveLength(before + 1);
  expect(streams.at(-1)).toMatchObject({ counts: true, since: at(1) });
});

it("holds no new rows back after the table was scrolled, left for Flow, and opened again", () => {
  fakeCanvas();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Panel />
    </QueryClientProvider>,
  );
  send("one");
  const pane = screen.getByText("event one").closest(".overflow-y-auto")!;
  pane.scrollTop = 40;
  fireEvent.scroll(pane);
  send("two");
  expect(screen.getByRole("button", { name: /^1 new event/ })).toBeVisible();
  press("Flow");
  press("Table");
  expect(screen.getByText("event two")).toBeVisible();
  send("three");
  expect(screen.getByText("event three")).toBeVisible();
  expect(screen.queryByRole("button", { name: /new event/ })).toBeNull();
});
