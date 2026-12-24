import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LivePage, usualBad } from "@/features/live/LivePage";
import { ApiError, api, type LiveRows, type LiveSummary, type Overview } from "@/lib/api";
import type { LiveTabEvent } from "@/lib/liveStream";
import { ViewerContext } from "@/lib/viewer";
import { BOB, T0, at, fakeCanvas, group, pinClock, second } from "./flowFixtures";

const stream = vi.hoisted(() => ({
  opened: [] as {
    signal: AbortSignal;
    send: (e: LiveTabEvent) => void;
    end: () => void;
    refuse: (why: Error) => void;
  }[],
}));
vi.mock("@/lib/liveStream", async (whole) => ({
  ...(await whole<object>()),
  followLiveTab: (signal: AbortSignal, send: (e: LiveTabEvent) => void) =>
    new Promise<void>((end, refuse) => stream.opened.push({ signal, send, end, refuse })),
}));

pinClock();

const SUMMARY: LiveSummary = {
  start: at(-1770),
  end: at(30),
  bar_s: 10,
  bars: Array.from({ length: 180 }, (_, i) => (i === 60 ? [900, 40] : [10, 0])),
  active: 12,
  names_hidden: false,
  standing_out: [{ kind: "Authentication", who: "bob", who_kind: "person", n: 40, usual: 1 }],
};
const HEALTH = {
  generated_at: at(105),
  sources: [["fw-edge", 100], ["vpn", 100], ["dns", -1875], ["backup", -1095]].map(
    ([source_id, last]) => ({ source_id, condition: "healthy", last_event_at: at(Number(last)) }),
  ), // prettier-ignore
  source_summary: { total: 3, healthy: 2, quiet: [{ source_id: "dns", last_event_at: at(-1875) }] },
} as unknown as Overview;

const flush = () => act(async () => void (await vi.advanceTimersByTimeAsync(600)));
/** `access` changes when what the viewer may see does. */
const START = { type: "start", behind_s: 75, page: "p1", access: "a" } as const;
const button = (name: RegExp | string) => screen.getByRole("button", { name });

async function open(canRunSql = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = render(
    <QueryClientProvider client={client}>
      <ViewerContext.Provider value={{ isAdmin: false, canRunSql }}>
        <LivePage />
      </ViewerContext.Provider>
    </QueryClientProvider>,
  );
  await flush();
  const { send } = stream.opened.at(-1)!;
  act(() => {
    send({ ...START, now: at(105) });
  });
  // Nothing is claimed before the first numbers.
  expect(screen.getByText("Starting…")).toBeVisible();
  expect(screen.queryByText("Nothing is above its usual level.")).toBeNull();
  act(() => {
    send({ type: "counts", seconds: [second(10, group(1200)), second(11, group(3, BOB))] });
    send({ type: "summary", ...SUMMARY });
  });
  await flush();
  return page;
}

beforeEach(() => {
  stream.opened.length = 0;
  fakeCanvas();
  vi.spyOn(api, "overview").mockResolvedValue(HEALTH);
  vi.spyOn(api, "alertLines").mockResolvedValue({ items: [] } as never);
  vi.spyOn(api, "liveSeconds").mockResolvedValue({ seconds: [second(-600, group(7, BOB))] });
  vi.spyOn(api, "liveRows").mockResolvedValue({
    columns: ["message", "event_id"], rows: [["sign-in failed", "id-1"]], row_count: 1,
    truncated: false, elapsed_ms: 1, executed_sql: "", sources: [], drill: "SELECT 1",
    placed: [{ t: at(11), of: 1, kind: "Authentication", outcome: "failed" }],
  } as LiveRows); // prettier-ignore
});

describe("the Live page", () => {
  it("says the last minute, who stands out, and the quiet source that stays on screen", async () => {
    await open();
    expect(screen.getByRole("status")).toHaveTextContent("About 75 s behind");
    const numbers = within(screen.getByRole("region", { name: "Key numbers" }));
    expect(numbers.getByText("20")).toBeVisible(); // 1,203 in a minute
    expect(numbers.getByText("2 of 4")).toBeVisible();
    expect(numbers.getByText("dns quiet for 33 min")).toBeVisible();
    expect(screen.getByText("quiet 33 min")).toBeVisible();
    // Silence that Health does not call quiet keeps its row, and is not a warning.
    expect(screen.getByText("quiet 20 min")).toBeVisible();
    const out = within(screen.getByRole("region", { name: "Standing out" }));
    expect(out.getByText("3 failed or denied")).toBeVisible(); // as beside bob in the picture
    expect(out.getByText("usually 1")).toBeVisible();
    expect(out.getByText("nothing received")).toBeVisible(); // dns alone
    expect(screen.getByText("No alerts in the last 30 minutes.")).toBeVisible();
  });

  it("narrows the picture and its numbers to failed and denied", async () => {
    await open();
    fireEvent.click(button("Failed and denied"));
    await flush();
    expect(button(/^vpn: 3 events, 3 failed or denied/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^fw-edge:/ })).toBeNull();
  });

  it("plays a moment of the strip again, and goes back to live", async () => {
    await open();
    const strip = screen.getByRole("slider");
    fireEvent.keyDown(strip, { key: "Home" });
    for (let i = 0; i < 117; i++) fireEvent.keyDown(strip, { key: "ArrowRight" });
    expect(strip).toHaveAttribute("aria-valuetext", expect.stringContaining("10 events in 10 s"));
    fireEvent.keyDown(strip, { key: "Enter" });
    await flush();
    expect(api.liveSeconds).toHaveBeenCalledWith(at(-659), at(-540));
    expect(screen.getByRole("status")).toHaveTextContent(/^Playing .* again$/);
    expect(button(/^vpn: 7 events, 7 failed or denied/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^fw-edge:/ })).toBeNull();
    expect(screen.getByRole("region", { name: "Standing out now" })).toBeVisible();
    fireEvent.click(button("Back to live"));
    await flush();
    expect(button(/^fw-edge: 1,200 events/)).toBeInTheDocument();
  });

  it("reads on while a moment plays, a minute at a time", async () => {
    await open();
    const strip = screen.getByRole("slider");
    fireEvent.keyDown(strip, { key: "Home" });
    fireEvent.keyDown(strip, { key: "Enter" });
    await flush();
    expect(api.liveSeconds).toHaveBeenCalledTimes(1);
    await act(async () => void (await vi.advanceTimersByTimeAsync(45_000)));
    expect(api.liveSeconds).toHaveBeenCalledTimes(2);
    expect(vi.mocked(api.liveSeconds).mock.calls[1]![0]).toBe(at(-1710));
  });

  it("stands still on Pause while live seconds go on arriving", async () => {
    await open();
    fireEvent.click(button("Pause"));
    const { send } = stream.opened[0]!;
    act(() => send({ type: "counts", seconds: [second(31, group(5000))] }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    expect(button(/^fw-edge: 1,200 events/)).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(/^Paused at /);
    expect(screen.queryByRole("button", { name: "Back to live" })).toBeNull();
    expect(screen.queryByText("Not counted")).toBeNull();
  });

  it("lists the events under the picture, and only those of what is clicked", async () => {
    await open();
    expect(api.liveRows).toHaveBeenCalledWith(
      "p1", { bad: false, source: null, pick: null }, at(-29), at(31),
    ); // prettier-ignore
    expect(screen.getByText("sign-in failed")).toBeVisible();
    expect(screen.getByText("Authentication, failed").closest("[role=gridcell]")).toHaveClass(
      "text-warn",
    );
    expect(screen.getByRole("region", { name: "Standing out" })).toBeVisible();
    fireEvent.click(button(/^bob: 3 events/));
    await flush();
    expect(vi.mocked(api.liveRows).mock.lastCall![1]).toEqual({
      bad: false, source: null, pick: { column: "who", values: ["person bob"], rest: false },
    }); // prettier-ignore
    fireEvent.click(button("Stop showing only bob"));
    await flush();
    expect(vi.mocked(api.liveRows).mock.lastCall![1].pick).toBeNull();
  });

  it("asks for no rows before the picture has its first numbers", async () => {
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <LivePage />
      </QueryClientProvider>,
    );
    await flush();
    act(() => stream.opened.at(-1)!.send({ ...START, now: at(105) }));
    await flush();
    expect(api.liveRows).not.toHaveBeenCalled();
  });

  it("keeps the rows of a pick through Pause, Play, and a new connection", async () => {
    await open();
    fireEvent.click(button(/^bob: 3 events/));
    await flush();
    fireEvent.click(button("Pause"));
    await flush();
    expect(screen.getByText("sign-in failed")).toBeVisible();
    fireEvent.click(button("Play"));
    act(() => stream.opened[0]!.end());
    await act(async () => void (await vi.advanceTimersByTimeAsync(5100)));
    act(() => stream.opened[1]!.send({ ...START, now: at(112), page: "p2" }));
    await flush();
    expect(screen.getByText("sign-in failed")).toBeVisible();
    fireEvent.click(button("Failed and denied")); // other events: no longer what is drawn
    expect(screen.queryByRole("button", { name: "Stop showing only bob" })).toBeNull();
    expect(screen.queryByText("sign-in failed")).toBeNull();
  });

  it("holds on Pause while a moment is still loading", async () => {
    await open();
    let answer!: () => void;
    vi.mocked(api.liveSeconds).mockReturnValueOnce(
      new Promise((done) => (answer = () => done({ seconds: [second(-600, group(7, BOB))] }))),
    );
    fireEvent.keyDown(screen.getByRole("slider"), { key: "Home" });
    fireEvent.keyDown(screen.getByRole("slider"), { key: "Enter" });
    fireEvent.click(button("Pause"));
    await act(async () => answer());
    await flush();
    const said = screen.getByRole("status").textContent;
    expect(said).toMatch(/^Paused at /);
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    expect(screen.getByRole("status")).toHaveTextContent(said!);
  });

  it("a moment that fails to load late does not end the one played after it", async () => {
    await open();
    let fail!: () => void;
    vi.mocked(api.liveSeconds).mockReturnValueOnce(
      new Promise((_, refuse) => (fail = () => refuse(new ApiError(500, "Too slow")))),
    );
    const strip = screen.getByRole("slider");
    fireEvent.keyDown(strip, { key: "Home" });
    fireEvent.keyDown(strip, { key: "Enter" });
    fireEvent.keyDown(strip, { key: "ArrowRight" });
    fireEvent.keyDown(strip, { key: "Enter" });
    await flush();
    await act(async () => fail());
    await flush();
    expect(screen.getByRole("status")).toHaveTextContent(/^Playing .* again$/);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a pause near the start of the strip is played on from there", async () => {
    await open();
    const strip = screen.getByRole("slider");
    fireEvent.keyDown(strip, { key: "Home" });
    fireEvent.keyDown(strip, { key: "Enter" });
    await flush();
    fireEvent.click(button("Pause"));
    await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
    fireEvent.click(button("Play"));
    await flush();
    expect(screen.getByRole("status")).toHaveTextContent(/^Playing .* again$/);
  });

  it("plays on, and says so, when names were hidden during a pause", async () => {
    await open();
    fireEvent.click(button("Pause"));
    act(() => stream.opened[0]!.end());
    await act(async () => void (await vi.advanceTimersByTimeAsync(5100)));
    act(() => {
      stream.opened[1]!.send({ ...START, now: at(112), page: "p2", access: "b" });
      stream.opened[1]!.send({ type: "summary", ...SUMMARY, names_hidden: true, standing_out: [] });
    });
    await flush();
    expect(screen.getByRole("status")).toHaveTextContent("behind");
    expect(button("Pause")).toBeEnabled();
  });

  it("keeps the connection's error while a moment plays", async () => {
    await open();
    act(() => {
      stream.opened[0]!.send({ type: "end", reason: "error", message: "Live could not read" });
      stream.opened[0]!.end();
    });
    await flush();
    fireEvent.keyDown(screen.getByRole("slider"), { key: "Home" });
    fireEvent.keyDown(screen.getByRole("slider"), { key: "Enter" });
    await flush();
    expect(screen.getByRole("alert")).toHaveTextContent("Live could not read");
  });

  it("goes live after a pause longer than what can be played", async () => {
    await open();
    fireEvent.click(button("Pause"));
    await act(async () => void (await vi.advanceTimersByTimeAsync(35 * 60_000)));
    vi.mocked(api.liveSeconds).mockClear();
    fireEvent.click(button("Play"));
    await flush();
    expect(api.liveSeconds).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("behind");
  });

  it("tries again after the server gave up on its checks, and shows nothing from before if names are now hidden", async () => {
    await open();
    fireEvent.click(button(/^bob: 3 events/));
    await flush();
    act(() => {
      stream.opened[0]!.send({ type: "end", reason: "error", message: "Live could not read" });
      stream.opened[0]!.end();
    });
    await flush();
    expect(screen.getByRole("alert")).toHaveTextContent("Live could not read");
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_100)));
    expect(stream.opened).toHaveLength(2);
    act(() => {
      vi.mocked(api.liveRows).mockReturnValue(new Promise(() => {}));
      stream.opened[1]!.send({ ...START, now: at(140), page: "p2", access: "b" });
      stream.opened[1]!.send({ type: "summary", ...SUMMARY, names_hidden: true, standing_out: [] });
    });
    await flush();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText("sign-in failed")).toBeNull();
    expect(screen.queryByText("bob")).toBeNull();
  });

  it("lists new alerts by the server's clock, not this machine's", async () => {
    const alert = (item_id: string, s: number) => ({
      item_id, title: `Alert ${item_id}`, severity: "high", created_at: at(s),
    }); // prettier-ignore
    vi.mocked(api.alertLines).mockResolvedValue({
      items: [alert("new", 60), alert("old", -1800)],
    } as never);
    await open();
    expect(screen.getByText("Alert new")).toBeVisible();
    expect(screen.queryByText("Alert old")).toBeNull();
  });

  it("does not ask for events its viewer may not search", async () => {
    await open(false);
    expect(api.liveRows).not.toHaveBeenCalled();
    expect(screen.getByText(/Your role cannot search Logs/)).toBeVisible();
  });

  it("fills the screen without the shell, and leaves full screen with the page", async () => {
    const root = document.documentElement;
    let full: Element | null = null;
    const to = (el: Element | null) => async () => {
      full = el;
      document.dispatchEvent(new Event("fullscreenchange"));
    };
    Object.defineProperties(document, {
      fullscreenEnabled: { value: true, configurable: true },
      fullscreenElement: { get: () => full, configurable: true },
      exitFullscreen: { value: vi.fn(to(null)), configurable: true },
    });
    Object.defineProperty(root, "requestFullscreen", { value: to(root), configurable: true });
    const page = await open();
    fireEvent.click(button("Full screen"));
    await flush();
    expect(root).toHaveAttribute("data-wall");
    expect(document.querySelector("[data-flow-stage]")).toHaveStyle({ height: "520px" });
    fireEvent.click(button("Exit full screen"));
    await flush();
    expect(root).not.toHaveAttribute("data-wall");
    fireEvent.click(button("Full screen"));
    page.unmount();
    expect(document.exitFullscreen).toHaveBeenCalledTimes(2);
    expect(root).not.toHaveAttribute("data-wall");
  });

  it("closes its stream while the tab is hidden, and opens one when it is back", async () => {
    await open();
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    expect(stream.opened[0]!.signal.aborted).toBe(true);
    hidden.mockReturnValue(false);
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    expect(stream.opened).toHaveLength(2);
  });

  it("connects again when a proxy says the server is restarting, not when it is refused", async () => {
    await open();
    act(() => stream.opened[0]!.end());
    await act(async () => void (await vi.advanceTimersByTimeAsync(5100)));
    act(() => stream.opened[1]!.refuse(new ApiError(502, "Bad gateway")));
    await flush();
    expect(screen.getByRole("status")).toHaveTextContent("Connecting again…");
    await act(async () => void (await vi.advanceTimersByTimeAsync(5100)));
    expect(stream.opened).toHaveLength(3);
    act(() => stream.opened[2]!.refuse(new ApiError(401, "Sign in again")));
    await act(async () => void (await vi.advanceTimersByTimeAsync(20_000)));
    expect(stream.opened).toHaveLength(3);
    expect(screen.getByRole("alert")).toHaveTextContent("Sign in again");
  });

  it("says when a person has too many Live pages open, waits, and starts on Retry", async () => {
    await open();
    act(() => stream.opened[0]!.end());
    await act(async () => void (await vi.advanceTimersByTimeAsync(5100)));
    const why = "You have 5 live views open (4 Live pages and 1 live search), the most one person can have at once. Close one, then retry."; // prettier-ignore
    act(() => stream.opened[1]!.refuse(new ApiError(409, why)));
    await act(async () => void (await vi.advanceTimersByTimeAsync(20_000)));
    expect(stream.opened).toHaveLength(2); // it does not keep asking
    expect(screen.getByRole("alert")).toHaveTextContent(/^Live did not load: You have 5 live views open .* then retry\.Retry$/); // prettier-ignore
    fireEvent.click(button("Retry"));
    expect(stream.opened).toHaveLength(3);
  });

  it("connects again after a drop, but not after its access changed, and shows no old name", async () => {
    await open();
    act(() => stream.opened[0]!.end());
    await act(async () => void (await vi.advanceTimersByTimeAsync(5100)));
    expect(stream.opened).toHaveLength(2);
    act(() => {
      stream.opened[1]!.send({ type: "end", reason: "access", message: "Your access changed" });
      stream.opened[1]!.end();
    });
    await act(async () => void (await vi.advanceTimersByTimeAsync(20_000)));
    expect(stream.opened).toHaveLength(2);
    expect(screen.queryByText("bob")).toBeNull();
    expect(screen.queryByText("sign-in failed")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent("Your access changed");
    fireEvent.click(button("Retry"));
    expect(stream.opened).toHaveLength(3);
  });
});

it("a usual minute is the median of the last 30", () => {
  expect(usualBad(SUMMARY)).toBe(0);
  expect(usualBad({ ...SUMMARY, bars: SUMMARY.bars.map(() => [9, 2]) })).toBe(12);
  expect(T0).toBeGreaterThan(0);
});
