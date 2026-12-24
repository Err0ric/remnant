import { useCallback, useEffect, useRef, useState } from "react";
import {
  type Columns,
  type Pick,
  type Picture,
  type Row,
  WINDOW_MS,
  picture,
  rankRows,
} from "@/lib/flow";
import type { FlowFeed } from "./feed";

const REFRESH_MS = 500;
const RERANK_MS = 6000;
const LANES = 7;
const ROWS = 9;

const QUIET_ROWS = 3;
const NONE: readonly string[] = [];

/** The ranked sources, and below them the quiet ones that sent nothing in the window. */
function withQuiet(quiet: readonly string[], rank: (slots: number) => Row[]): Row[] {
  const silent = (rows: Row[]) =>
    quiet.filter((q) => !rows.some((r) => !r.rest && r.name === q)).slice(0, QUIET_ROWS);
  const all = rank(ROWS);
  const rows = all.length + silent(all).length > ROWS ? rank(ROWS - silent(all).length) : all;
  const shown = silent(rows).slice(0, ROWS - rows.length);
  return [...rows, ...shown.map((q): Row => ({ key: ` ${q}`, name: q, kind: "", rest: false }))];
}

export interface FlowView {
  now: number;
  cols: Columns;
  pic: Picture;
}

/** The numbers beside the picture, read again twice a second while the page is on screen.
 * Rows change places at most every 6 seconds, and never while one is picked or pointed at,
 * so nothing moves under the reader. */
export function useFlowView(
  feed: FlowFeed,
  whoBy: Columns["whoBy"],
  /** Sources that went quiet: they keep a row while nothing comes from them. */
  quiet: readonly string[] = NONE,
) {
  const [pick, setPick] = useState<Pick | null>(null);
  const [hover, setHover] = useState<Pick | null>(null);
  const kept = useRef<{ cols: Columns; at: number; feed: FlowFeed } | null>(null);
  const read = useCallback((): FlowView & { focus: Pick | null } => {
    const now = feed.playhead();
    // Other events, or another moment: the rows start again.
    const was = kept.current?.feed === feed ? kept.current : null;
    const same = was?.cols.whoBy === whoBy;
    const hold = !!was && (!!pick || !!hover || Math.abs(now - was.at) < RERANK_MS);
    const cols: Columns = {
      source: withQuiet(quiet, (slots) => {
        const had = was?.cols.source.filter((r) => r.rest || !quiet.includes(r.name));
        return rankRows(feed.flow, now, "source", slots, had, hold);
      }),
      kind: rankRows(feed.flow, now, "kind", LANES, was?.cols.kind, hold),
      who: rankRows(feed.flow, now, whoBy, ROWS, same ? was.cols.who : [], hold && same),
      whoBy,
    };
    kept.current = { cols, at: hold ? was.at : now, feed };
    // A picked second that has drifted off no longer lights anything.
    const gone = pick?.second !== undefined && pick.second <= now - WINDOW_MS;
    const focus = (gone ? null : pick) ?? hover;
    return { now, cols, focus, pic: picture(feed.flow, now, cols, focus) };
  }, [feed, whoBy, quiet, pick, hover]);
  const [view, setView] = useState(read);
  useEffect(() => {
    const refresh = () => {
      if (!document.hidden) setView(read());
    };
    refresh();
    const timer = window.setInterval(refresh, REFRESH_MS);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [read]);
  return { view, pick, setPick, setHover };
}
