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

/** Which events the list under the picture is of: those of the page's filters, or of them
 * only what was clicked. */
export interface LiveFilter {
  bad: boolean;
  source: string | null;
  pick: {
    column: "source" | "kind" | "who" | "address";
    /** A who as "person alice"; with `rest`, the rows it is none of. */
    values: string[];
    rest: boolean;
    /** One second (ms), where a mark was clicked. */
    second?: number;
  } | null;
}

export interface LiveRows extends QueryResult {
  /** For each row, the second the picture draws it in, how many events that second has (a
   * flood lists only some), its lane, and its outcome. */
  placed: { t: string; of: number; kind: string; outcome: string | null }[];
  /** The same events for Logs, with `{from}` and `{to}` to fill. */
  drill: string;
}

export default {
  liveSeconds: (start: string, end: string) =>
    request<{ seconds: FlowSecond[] }>(`/api/live/seconds?${new URLSearchParams({ start, end })}`),
  /** Up to a minute of the list's events, for the open Live page `page`. */
  liveRows: (page: string, f: LiveFilter, start: string, end: string) => {
    const q = new URLSearchParams({ page, start, end });
    if (f.pick) {
      q.set("column", f.pick.column);
      for (const v of f.pick.values) q.append("value", v);
      if (f.pick.rest) q.set("rest", "true");
    }
    if (f.bad) q.set("bad", "true");
    if (f.source !== null) q.set("source", f.source);
    return request<LiveRows>(`/api/live/rows?${q}`);
  },
};
