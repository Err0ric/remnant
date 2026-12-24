import { afterEach, beforeEach, vi } from "vitest";
import { FlowFeed } from "@/features/flow/feed";
import type { FlowGroup, FlowSecond, Tag } from "@/lib/flow";

/** What the Flow tests share: made-up seconds, a canvas that counts, and a pinned clock. */
export const T0 = Date.parse("2026-12-01T12:00:00Z");
export const at = (s: number) => new Date(T0 + s * 1000).toISOString();
export function tag(change: Partial<Tag> = {}): Tag {
  return {
    source: "fw-edge", kind: "Network activity", outcome: null, high: false,
    who: "ws-0042", who_kind: "device", address: "10.20.1.5", ...change,
  }; // prettier-ignore
}
export const group = (n: number, change: Partial<Tag> = {}): FlowGroup => ({ ...tag(change), n, folded: 0 }); // prettier-ignore
export const BOB: Partial<Tag> = {
  source: "vpn", kind: "Authentication", outcome: "failed", who: "bob", who_kind: "person",
}; // prettier-ignore
export const second = (s: number, ...groups: FlowGroup[]): FlowSecond => ({
  t: at(s),
  n: groups.reduce((n, g) => n + g.n, 0),
  groups,
});
/** A canvas that only counts what is drawn: jsdom has none. */
export function fakeCanvas() {
  const calls = { clear: 0, stroke: 0, fill: 0 };
  const context = new Proxy({} as Record<string, unknown>, {
    get: (own, name) =>
      own[String(name)] ??
      (() => {
        if (name === "clearRect") calls.clear++;
        if (name === "stroke") calls.stroke++;
        if (name === "fillRect") calls.fill++;
      }),
  });
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
  return calls;
}

export function play(seconds: FlowSecond[], from = 30): FlowFeed {
  const feed = new FlowFeed();
  feed.begin(at(from + 75), 75);
  feed.add(seconds);
  return feed;
}

export function pinClock(): void {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2031-05-05T05:05:05Z")); // the viewer's clock is years off
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });
}
