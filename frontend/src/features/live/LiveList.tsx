import { X } from "lucide-react";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Card } from "@/components/Card";
import { CardAction } from "@/components/CardAction";
import { InlineError } from "@/components/InlineError";
import { Skeleton } from "@/components/Skeleton";
import type { FlowFeed } from "@/features/flow/feed";
import { ResultsTable } from "@/features/search/ResultsTable";
import type { LiveFilter, QueryResult } from "@/lib/api";
import { drillSql, openDrill } from "@/lib/drill";
import { WINDOW_MS, isBad } from "@/lib/flow";
import { useViewer } from "@/lib/viewer";
import { RepeatRow } from "./RepeatRow";
import { type Folded, foldRepeats } from "./repeats";
import { KEEP, type ListedEvent, useLiveList } from "./useLiveList";

const WHAT = "what happened";
const LABELS = { [WHAT]: "What happened" };
const DAY_MS = 86_400_000;
const TOP_BAR = 48;
const TEXT = "px-3 py-2.5 text-sm text-text-secondary";
const NO_SHAPES: ReadonlySet<string> = new Set();
const num = (n: number) => n.toLocaleString("en-US");

interface LiveListProps {
  feed: FlowFeed;
  /** The open page, once the picture is there: the list never holds that up. */
  page: string | null;
  filter: LiveFilter;
  /** What was clicked in the picture, in words. */
  name: string | null;
  /** Counts the times another moment came on screen: the list starts again. */
  moment: number;
  onClear: () => void;
  /** The High events of the last minute among those listed, and the list's columns. */
  onHigh?: (events: ListedEvent[], columns: string[]) => void;
}

/** A second with too many events lists some of them: how many of the last minute's are here. */
function busyLine(events: ListedEvent[]): string | null {
  const [first] = events;
  if (!first) return null;
  const minute = events.filter((e) => e.t > first.t - WINDOW_MS);
  const all = [...new Map(minute.map((e) => [e.t, e.of])).values()].reduce((n, of) => n + of, 0);
  if (all <= minute.length) return null;
  return `${num(minute.length)} of the last minute's ${num(all)} are listed, failed and denied first`;
}

/** The events themselves under the picture, newest at the top, each as the picture reaches
 * it, down to the raw line. While someone reads (the pointer or the keyboard on a row, a row
 * open, a later page, an order of their own, or the top scrolled away) nothing moves: new
 * ones wait behind "N new". What repeats all the time is folded into one row above them,
 * except in a list of what was clicked. */
export const LiveList = memo(function LiveList(props: LiveListProps) {
  const { feed, page, filter, name, moment, onClear, onHigh } = props;
  const { canRunSql = true } = useViewer();
  const [over, setOver] = useState(false);
  const [focused, setFocused] = useState(false);
  const [open, setOpen] = useState(false);
  const [reading, setReading] = useState(false);
  const [past, setPast] = useState(false);
  const [again, setAgain] = useState(0); // a new table: first page, nothing open, no order
  const [openRepeats, setOpenRepeats] = useState(false);
  const hold = over || focused || open || openRepeats || reading || past;
  const list = useLiveList(feed, canRunSql ? page : null, filter, moment, hold);
  const { events, columns, sources, drill, waiting, high } = list;
  useEffect(() => onHigh?.(high, columns), [onHigh, high, columns]);
  const [everyRow, setEveryRow] = useState(false);
  const shapes = useRef(NO_SHAPES);
  const folded = useMemo((): Folded => {
    if (everyRow || filter.pick || filter.high)
      return { repeats: [], rows: events, shapes: NO_SHAPES };
    return foldRepeats(columns, events, shapes.current);
  }, [columns, events, everyRow, filter]);
  useEffect(() => void (shapes.current = folded.shapes), [folded]);
  const hidden = events.length - folded.rows.length;
  const top = useRef<HTMLDivElement>(null);
  const release = useCallback(() => {
    setOpen(false);
    setOpenRepeats(false);
    setFocused(false);
    setAgain((n) => n + 1);
  }, []);
  // Other events, or another moment: what was read is gone.
  useEffect(release, [release, filter, moment]);
  useEffect(() => {
    if (!top.current || typeof IntersectionObserver === "undefined") return;
    const seen = new IntersectionObserver(
      ([e]) => e && setPast(!e.isIntersecting && e.boundingClientRect.top < TOP_BAR),
      { rootMargin: `-${TOP_BAR}px 0px 0px 0px` },
    );
    seen.observe(top.current);
    return () => seen.disconnect();
  }, []);
  const result = useMemo((): QueryResult => {
    const at = columns.indexOf("source_id") + 1;
    const put = <T,>(xs: T[], x: T) => [...xs.slice(0, at), x, ...xs.slice(at)];
    return {
      columns: put(columns, WHAT),
      rows: folded.rows.map((e) =>
        put(e.row, isBad(e.outcome) ? `${e.kind}, ${e.outcome}` : e.kind),
      ),
      row_count: folded.rows.length,
      truncated: false,
      elapsed_ms: 0,
      executed_sql: drill,
      sources,
    };
  }, [columns, folded, drill, sources]);
  const warn = useMemo(
    () => ({ column: WHAT, ids: new Set(events.filter((e) => isBad(e.outcome)).map((e) => e.id)) }),
    [events],
  );
  const busy = useMemo(() => busyLine(events), [events]);
  const show = () => {
    release();
    if (past) top.current?.scrollIntoView({ block: "start" });
  };
  const inLogs = () => {
    const from = new Date(events.at(-1)!.t).toISOString();
    const to = new Date(events[0]!.t + 1000).toISOString();
    openDrill({
      sql: drillSql({ sql: drill, from, to }),
      from,
      to,
      // Wider than the list: Logs goes by an event's own time, and a late one is drawn when
      // it arrived.
      reads: {
        from: new Date(Date.parse(from) - DAY_MS).toISOString(),
        to: new Date(Date.parse(to) + DAY_MS).toISOString(),
      },
      origin: name ? `Live > ${name}` : "Live",
    });
  };
  return (
    <div ref={top} className="min-w-0 scroll-mt-14">
      <Card
        title="Latest logs"
        note={
          !events.length
            ? null
            : (busy ??
              (events.length >= KEEP
                ? `newest first; the newest ${num(KEEP)} are kept here`
                : "newest first, in step with the picture"))
        }
        badge={
          name === null ? null : (
            <button
              type="button"
              aria-label={`Stop showing only ${name}`}
              onClick={onClear}
              className="flex h-6 items-center gap-1.5 rounded-full bg-accent-subtle pl-2.5 pr-1.5 text-sm text-accent-text"
            >
              {name}
              <X size={14} aria-hidden />
            </button>
          )
        }
        action={
          events.length ? (
            <span className="flex items-center gap-4">
              {hidden || everyRow ? (
                <CardAction
                  onClick={() => {
                    release();
                    setEveryRow(!everyRow);
                  }}
                >
                  {everyRow ? "Fold routine rows" : `${num(hidden)} routine rows folded. Show`}
                </CardAction>
              ) : null}
              {waiting ? <CardAction onClick={show}>{num(waiting)} new. Show</CardAction> : null}
              <CardAction onClick={inLogs}>Open in Logs</CardAction>
            </span>
          ) : null
        }
      >
        {/* Always there, so the pointer is known to leave also when the rows went away under it. */}
        <div
          onPointerEnter={(e) => setOver(e.pointerType !== "touch")}
          onPointerLeave={() => setOver(false)}
          onFocus={(e) => setFocused(e.target.matches(":focus-visible"))}
          onBlur={() => setFocused(false)}
        >
          {list.error ? (
            <InlineError what="The list" error={list.error} onRetry={list.retry} retrying={false} />
          ) : null}
          {!canRunSql ? (
            <p className={TEXT}>
              Your role cannot search Logs, so the events themselves are not listed.
            </p>
          ) : events.length ? (
            <ResultsTable
              key={again}
              result={result}
              view="parsed"
              compact
              pagesBelow
              counted
              labels={LABELS}
              warn={warn}
              fresh={list.fresh as Set<string>}
              onOpenChange={setOpen}
              onReading={setReading}
              lead={
                folded.repeats.length
                  ? (template, shown, width) => (
                      <RepeatRow
                        repeats={folded.repeats}
                        template={template}
                        columns={shown}
                        width={width}
                        what={WHAT}
                        open={openRepeats}
                        onOpen={setOpenRepeats}
                      />
                    )
                  : undefined
              }
            />
          ) : list.loaded ? (
            <p className={TEXT}>No events in the last minute. New ones are listed as they come.</p>
          ) : list.error ? null : (
            <Skeleton label="the latest logs" className="rounded-none border-0" />
          )}
        </div>
      </Card>
    </div>
  );
});
