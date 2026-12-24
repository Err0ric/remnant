import { ApiError, errorWords, type Cell, type LiveSummary } from "@/lib/api";
import { newId } from "@/lib/api/core";
import type { FlowSecond, Tag } from "@/lib/flow";

/** One server-sent event from `/api/search/live` (ADR-0036). */
export type LiveEvent =
  | {
      type: "start";
      stream_id: string;
      since: string;
      limit_s: number;
      poll_s: number;
      /** The server's time, and how far behind it Flow plays (ADR-0059). */
      now: string;
      behind_s: number;
    }
  | {
      type: "rows";
      columns: string[];
      rows: Cell[][];
      cursor: { t: string; ids: string[] };
      /** With counts: what each row is counted under, in the rows' order. */
      groups?: (Tag & { t: string })[];
    }
  | { type: "counts"; seconds: FlowSecond[] }
  | {
      type: "lag";
      sources: {
        source: string;
        newest: string | null;
        age_s: number | null;
        pull_every_s: number | null;
      }[];
    }
  | { type: "notice"; message: string }
  | { type: "end"; reason: string; message: string };

export interface LiveOptions {
  sql: string;
  sources?: string[];
  /** Resume: start after this cursor (Pause ends the stream on the server, row 12). */
  since?: string;
  after?: string[];
  /** A new stream starts this many minutes back (the table fills while sources catch up). */
  fillMinutes?: number;
  /** Also exact counts per second, and a flood is counted instead of stopping (Flow). */
  counts?: boolean;
  signal: AbortSignal;
  onEvent: (e: LiveEvent) => void;
}

/** Split an SSE body into (event, data) pairs; comments (keep-alives) are skipped. */
export function parseSse(chunk: string): { rest: string; events: [string, string][] } {
  const events: [string, string][] = [];
  const blocks = chunk.split("\n\n");
  const rest = blocks.pop() ?? "";
  for (const block of blocks) {
    let name = "message";
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (line.startsWith("event: ")) name = line.slice(7);
      else if (line.startsWith("data: ")) data.push(line.slice(6));
    }
    if (data.length) events.push([name, data.join("\n")]);
  }
  return { rest, events };
}

/** This window, which has one live search at a time: another view, Resume, or another query
 * takes the place of the one before, which the server may not have seen to be left yet. */
const WINDOW = newId();

/** Follow a row query. Resolves when the stream ends (an `end` event, a dropped
 * connection, or Pause/Stop aborting it); rejects with ApiError when it never starts
 * (a group query, or a third live search). Uses fetch so a refusal's reason is readable. */
export async function followLive(o: LiveOptions): Promise<void> {
  const q = new URLSearchParams({ q: o.sql, client: "browser", window: WINDOW });
  for (const s of o.sources ?? []) q.append("sources", s);
  if (o.since) q.set("since", o.since);
  else if (o.fillMinutes) q.set("fill_minutes", String(o.fillMinutes));
  if (o.counts) q.set("counts", "true");
  for (const id of o.after ?? []) q.append("after", id);
  await follow(`/api/search/live?${q.toString()}`, o.signal, o.onEvent);
}

/** One server-sent event of the Live page, `/api/live/stream` (ADR-0059). */
export type LiveTabEvent =
  | {
      type: "start";
      now: string;
      behind_s: number;
      /** This open page, for the list of its events. */
      page: string;
      /** The same as before while the viewer's access is. */
      access: string;
    }
  | { type: "counts"; seconds: FlowSecond[] }
  | ({ type: "summary" } & LiveSummary)
  | { type: "end"; reason: "access" | "error" | "restart"; message: string };

/** The server says something at every check, 2 seconds apart. Silent for this long, the
 * connection is dead or its checks fail: well before the picture, 75 seconds behind, has
 * played what it holds. */
export const SILENT_MS = 30_000;

/** Follow the Live page's counts; resolves and rejects as `followLive`, and ends as a
 * dropped connection does when nothing arrives for SILENT_MS. */
export function followLiveTab(
  signal: AbortSignal,
  onEvent: (e: LiveTabEvent) => void,
): Promise<void> {
  return follow("/api/live/stream", signal, onEvent, SILENT_MS);
}

async function follow<E>(
  url: string,
  signal: AbortSignal,
  onEvent: (e: E) => void,
  silentMs?: number,
) {
  // Silence ends the request as a drop does, also before the server has answered at all.
  const own = new AbortController();
  const stop = () => own.abort();
  let silent = 0;
  const heard = () => {
    window.clearTimeout(silent);
    if (silentMs) silent = window.setTimeout(stop, silentMs);
  };
  if (signal.aborted) stop();
  signal.addEventListener("abort", stop);
  heard();
  try {
    const res = await fetch(url, {
      credentials: "same-origin",
      headers: { Accept: "text/event-stream" },
      signal: own.signal,
    });
    if (!res.ok || !res.body) {
      const { detail, code } = await errorWords(res);
      throw new ApiError(res.status, detail, code);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      let chunk: ReadableStreamReadResult<Uint8Array>;
      try {
        chunk = await reader.read();
      } catch {
        return; // aborted or dropped: a stop (row 3)
      }
      if (chunk.done) return;
      heard();
      const parsed = parseSse(buffer + decoder.decode(chunk.value, { stream: true }));
      buffer = parsed.rest;
      for (const [name, data] of parsed.events) {
        try {
          onEvent({ type: name, ...(JSON.parse(data) as object) } as E);
        } catch {
          // a malformed event is skipped
        }
      }
    }
  } finally {
    window.clearTimeout(silent);
    signal.removeEventListener("abort", stop);
  }
}
