import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LivePage, usualBad } from "@/features/live/LivePage";
import { LiveStrip } from "@/features/live/LiveStrip";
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
  keep_failing: { more: false, rows: [] },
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
    fireEvent.click(button(/^Above usual bob 3 and 1 more/));
    const out = within(screen.getByRole("region", { name: "Not as usual" }));
    expect(out.getByText("3 failed or denied")).toBeVisible(); // as beside bob in the picture
    expect(out.getByText("usually 1")).toBeVisible();
    expect(out.getByText("nothing received")).toBeVisible(); // dns alone
    expect(screen.getByText("No new alerts")).toBeVisible();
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
    const now = within(screen.getByRole("region", { name: "Needs a look now" }));
    expect(now.getByText(/not in the moment played above$/)).toBeVisible();
    expect(now.queryByText("No High events")).toBeNull(); // not claimed of another moment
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
    expect(screen.getByRole("region", { name: "Needs a look" })).toBeVisible();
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
    fireEvent.click(button("1 new alert Alert new"));
    const raised = within(screen.getByRole("region", { name: "Alerts just raised" }));
    expect(raised.getByText("Alert new")).toBeVisible();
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

const KEEPS = {
  network: "203.0.113", addresses: 9, address: null, n: 721, accepted: 0, minutes: 30,
  users: ["root", "admin"], users_n: 5, hosts: ["web-01"], hosts_n: 1,
}; // prettier-ignore
const TRIES = {
  ...BOB,
  who: "203.0.113.24",
  who_kind: "address",
  address: "203.0.113.24",
} as const;

describe("what needs a look", () => {
  const again = (seconds: ReturnType<typeof second>[], keeps = [KEEPS]) => {
    const { send } = stream.opened.at(-1)!;
    act(() => {
      send({ type: "counts", seconds });
      send({ type: "summary", ...SUMMARY, keep_failing: { more: false, rows: keeps } });
    });
    return flush();
  };
  const strip = () => within(screen.getByRole("region", { name: "Needs a look" }));
  /** Opens a part of the strip, and gives its details. */
  const details = (part: RegExp, title: string) => {
    fireEvent.click(strip().getByRole("button", { name: part }));
    return within(screen.getByRole("region", { name: title }));
  };

  it("calls out who keeps failing to sign in, in the strip and beside the count", async () => {
    await open();
    await again([second(12, group(33, TRIES))]);
    const card = details(/^Keep failing.*203\.0\.113\.x 721/, "Keep failing to sign in");
    expect(card.getByText("721 failed")).toBeVisible();
    expect(card.getByText(/all 30 minutes, as root, admin and 3 more on web-01/)).toBeVisible();
    expect(card.getByText("none got in")).toBeVisible();
    const numbers = within(screen.getByRole("region", { name: "Key numbers" }));
    expect(numbers.getByText("33 keep failing")).toHaveClass("text-warn");
    fireEvent.click(button("List the events of 203.0.113.x"));
    await flush();
    expect(screen.queryByRole("region", { name: "Keep failing to sign in" })).toBeNull(); // the rows are in view
    expect(vi.mocked(api.liveRows).mock.lastCall![1].pick).toEqual({
      column: "network", values: ["203.0.113"], rest: false,
    }); // prettier-ignore
    fireEvent.click(button("Stop showing only 203.0.113.x"));
    await again([], [{ ...KEEPS, accepted: 2 }]);
    expect(strip().getByText("2 got in").closest("[data-severity]")).toHaveAttribute(
      "data-severity",
      "high",
    );
  });

  it.each([
    [4, "and 1 other"],
    [5, "and 2 others"],
  ])("shows three of %i who keep failing, and counts the rest: %s", async (n, rest) => {
    await open();
    const nets = Array.from({ length: n }, (_, i) => ({ ...KEEPS, network: `10.20.${i}` }));
    await again([], nets);
    const card = details(/^Keep failing/, "Keep failing to sign in");
    expect(card.getAllByText("721 failed")).toHaveLength(3);
    expect(card.getByText(rest)).toBeVisible();
  });

  it("says one attacker once, and keeps who else is above their usual", async () => {
    await open();
    const { send } = stream.opened.at(-1)!;
    const who = { kind: "Authentication", who_kind: "address", n: 9, usual: 0 } as const;
    act(() =>
      send({
        type: "summary", ...SUMMARY, keep_failing: { more: false, rows: [{ ...KEEPS, network: "10.20.3" }] },
        standing_out: [{ ...who, who: "10.20.3.24" }, { ...who, who: "10.20.33.3" }],
      }),
    ); // prettier-ignore
    await flush();
    const card = details(/^Above usual 10\.20\.33\.3/, "Not as usual");
    expect(card.queryByRole("link", { name: "10.20.3.24" })).toBeNull();
    expect(card.getByRole("link", { name: "10.20.33.3" })).toBeVisible();
  });

  it("names the High events, and lists them on a click", async () => {
    await open();
    const lines = [
      [14, 4, "I/O error 71"],
      [13, 4, "I/O error 70"],
      [13, 1, "all fine"],
    ] as const;
    vi.mocked(api.liveRows).mockImplementation(async (_page, _filter, from, to) => {
      const found = lines.filter(([s]) => at(s) >= from && at(s) < to);
      return {
        columns: ["severity_id", "device_hostname", "message", "event_id"],
        rows: found.map(([, severity, text]) => [severity, "db-02", text, `id ${text}`]),
        placed: found.map(([s]) => ({ t: at(s), of: 2, kind: "Other", outcome: null })),
        row_count: found.length, truncated: false, elapsed_ms: 1, executed_sql: "", sources: [],
        drill: "",
      } as LiveRows; // prettier-ignore
    });
    const high = { kind: "Other", high: true, who: "db-02" };
    await again([second(13, group(1, high)), second(14, group(2, high))], []);
    await act(async () => void (await vi.advanceTimersByTimeAsync(6000)));
    expect(strip().getByText("3 High")).toBeVisible();
    const card = details(/^3 High/, "High events");
    expect(card.getByText("I/O error 71")).toBeVisible();
    expect(card.getByText("2 times")).toBeVisible();
    expect(card.getByText("and 1 more")).toBeVisible(); // counted, and not among the rows
    expect(card.queryByText("all fine")).toBeNull();
    const badge = document.querySelector("[data-flow-stage] [data-high]")!;
    fireEvent.click(badge);
    await flush();
    expect(vi.mocked(api.liveRows).mock.lastCall![1]).toMatchObject({ high: true, pick: null });
    expect(button("Stop showing only High")).toBeVisible();
    expect(strip().getByTitle("I/O error 71")).toBeVisible(); // read for the strip alone now
  });

  it("does not say one more for the moment before a High event has its row", async () => {
    const high = (t: number) => ({
      key: "a", n: 1, t: T0 + t * 1000, message: "disk failed", host: "db-02", kind: "Other", critical: false,
    }); // prettier-ignore
    const strip = (n: number) => (
      <LiveStrip
        loaded again={false} now={T0} high={n} named={[high(-3)]} onHigh={() => {}} rows={[]}
        quiet={new Map()} keeping={[]} moreKeeping={false} onNetwork={() => {}} alerts={[]}
        alertsMost={20} listed={null}
      />
    ); // prettier-ignore
    const { rerender } = render(strip(1));
    const more = () =>
      within(screen.getByRole("region", { name: "High events" })).queryByText("and 1 more");
    // Counted, not yet named, and the details opened at that very moment.
    rerender(strip(2));
    fireEvent.click(button(/^2 High/));
    expect(more()).toBeNull();
    await flush();
    expect(more()).toBeNull();
    await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
    expect(more()).toBeVisible(); // it stays without one
    // Opened again, it is there from the start: the time without a name is not new.
    fireEvent.click(button(/^2 High/));
    fireEvent.click(button(/^2 High/));
    expect(more()).toBeVisible();
    rerender(strip(1));
    expect(more()).toBeNull();
  });

  it("opens one part at a time, and closes on Escape or a click elsewhere", async () => {
    await open();
    await again([second(13, group(1, { kind: "Other", high: true }))]);
    const high = strip().getByRole("button", { name: /^1 High/ });
    fireEvent.click(high);
    expect(high).toHaveAttribute("aria-expanded", "true");
    details(/^Keep failing/, "Keep failing to sign in");
    expect(screen.queryByRole("region", { name: "High events" })).toBeNull();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    const keeps = strip().getByRole("button", { name: /^Keep failing/ });
    fireEvent.keyDown(keeps, { key: "Escape" });
    expect(keeps).toHaveFocus();
    expect(keeps).toHaveAttribute("aria-expanded", "false");
    details(/^1 High/, "High events");
    fireEvent.mouseDown(document.body);
    expect(screen.queryByRole("region", { name: "High events" })).toBeNull();
  });

  it("is a line of the same four parts when nothing needs a look", async () => {
    vi.mocked(api.overview).mockResolvedValue({
      ...HEALTH, source_summary: { ...HEALTH.source_summary, quiet: [] },
    }); // prettier-ignore
    await open();
    act(() => stream.opened.at(-1)!.send({ type: "summary", ...SUMMARY, standing_out: [] }));
    await flush();
    for (const none of ["No High events", "Nobody keeps failing to sign in", "Nothing unusual", "No new alerts"])
      expect(strip().getByText(none)).toBeVisible(); // prettier-ignore
    expect(strip().queryByRole("button")).toBeNull();
  });

  it("counts the High events for someone who may not search Logs", async () => {
    await open(false);
    await again([second(13, group(1, { kind: "Other", high: true }))], []);
    expect(
      details(/^1 High/, "High events").getByText(/^Your role cannot search Logs/),
    ).toBeVisible();
  });
});

it("a usual minute is the median of the last 30", () => {
  expect(usualBad(SUMMARY)).toBe(0);
  expect(usualBad({ ...SUMMARY, bars: SUMMARY.bars.map(() => [9, 2]) })).toBe(12);
  expect(T0).toBeGreaterThan(0);
});
