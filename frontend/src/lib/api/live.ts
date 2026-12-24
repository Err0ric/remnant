import type { FlowSecond } from "@/lib/flow";
import { request } from "./core";
import type { QueryResult } from "./search";

/** Who failed or was denied far above their own usual in the last minute. */
export interface StandingOut {
  kind: string;
  who: string;
  who_kind: "person" | "device" | "address";
  n: number;
  /** The median of their own last 30 minutes, a minute. */
  usual: number;
}

/** The last 30 minutes up to the playhead (ADR-0059 row 12), read every 10 seconds. */
export interface LiveSummary {
  start: string;
  end: string;
  bar_s: number;
  /** Events, and those that failed or were denied, oldest bar first. */
  bars: [number, number][];
  /** People and devices in the last minute. */
  active: number;
  /** Names are left out for this viewer: devices and addresses only. */
  names_hidden: boolean;
  standing_out: StandingOut[];
}

/** What a click in the picture asks for: rows of one column, in a time. */
export interface LivePick {
  column: "source" | "kind" | "who" | "address";
  /** A who as "person alice"; with `rest`, the rows it is none of. */
  values: string[];
  rest: boolean;
  bad: boolean;
  source: string | null;
  start: string;
  end: string;
}

export interface LiveRows extends QueryResult {
  /** The same events for Logs, and the range to read them in: a late event is drawn when it
   * arrived, and Logs goes by its own time. */
  drill: string;
  reads_from: string;
  reads_to: string;
}

export default {
  liveSeconds: (start: string, end: string) =>
    request<{ seconds: FlowSecond[] }>(`/api/live/seconds?${new URLSearchParams({ start, end })}`),
  liveRows: (p: LivePick) => {
    const q = new URLSearchParams({ column: p.column, start: p.start, end: p.end });
    for (const v of p.values.length ? p.values : [""]) q.append("value", v);
    if (p.rest) q.set("rest", "true");
    if (p.bad) q.set("bad", "true");
    if (p.source !== null) q.set("source", p.source);
    return request<LiveRows>(`/api/live/rows?${q}`);
  },
};
