import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import { SILENT_MS, followLive, followLiveTab } from "@/lib/liveStream";

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** A connection that stays open, and what the page heard on it. */
function open() {
  let send!: (text: string) => void;
  let drop!: () => void;
  const body = new ReadableStream<Uint8Array>({
    start: (c) => {
      send = (text) => c.enqueue(new TextEncoder().encode(text));
      drop = () => c.error(new DOMException("", "AbortError"));
    },
  });
  vi.spyOn(globalThis, "fetch").mockImplementation((_, init) => {
    init!.signal!.addEventListener("abort", drop); // as a browser ends an aborted answer
    return Promise.resolve(new Response(body, { status: 200 }));
  });
  const heard: string[] = [];
  const ended = vi.fn();
  void followLiveTab(new AbortController().signal, (e) => heard.push(e.type)).then(ended);
  return { send, heard, ended };
}

it("goes on while the server only pings, and ends when it says nothing at all", async () => {
  const { send, heard, ended } = open();
  await vi.advanceTimersByTimeAsync(0);
  send('event: counts\ndata: {"seconds": []}\n\n');
  for (let i = 0; i < 4; i++) {
    await vi.advanceTimersByTimeAsync(SILENT_MS - 1000);
    send(": ping\n\n");
  }
  await vi.advanceTimersByTimeAsync(SILENT_MS - 1000);
  expect(heard).toEqual(["counts"]);
  expect(ended).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1500);
  expect(ended).toHaveBeenCalledOnce();
});

it("ends when the server never answers at all", async () => {
  vi.spyOn(globalThis, "fetch").mockImplementation(
    (_, init) =>
      new Promise((_, refuse) =>
        init!.signal!.addEventListener("abort", () => refuse(new DOMException("", "AbortError"))),
      ),
  );
  const ended = vi.fn();
  followLiveTab(new AbortController().signal, () => {}).then(ended, ended);
  await vi.advanceTimersByTimeAsync(SILENT_MS - 1000);
  expect(ended).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1500);
  expect(ended).toHaveBeenCalledOnce();
  expect(ended.mock.calls[0]![0]).not.toBeInstanceOf(ApiError); // so the page tries again
});

it("rejects with the status when the server refuses", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("", { status: 502 }));
  const refused = followLiveTab(new AbortController().signal, () => {});
  await expect(refused).rejects.toMatchObject({ status: 502 });
  await expect(refused).rejects.toBeInstanceOf(ApiError);
});

it("every live search of a window names it, so the next takes the place of the one before", async () => {
  const asked: (string | null)[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation((url) => {
    asked.push(new URL(String(url), "http://x.test").searchParams.get("window"));
    return Promise.resolve(new Response("", { status: 200 }));
  });
  const o = { sql: "SELECT 1", signal: new AbortController().signal, onEvent: () => {} };
  await Promise.all([followLive(o), followLive(o)]);
  expect(asked[0]).toMatch(/^[0-9a-f-]{32,36}$/);
  expect(asked[1]).toBe(asked[0]);
});
