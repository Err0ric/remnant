import { type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import { EntityLink } from "@/components/EntityLink";
import { Segmented } from "@/components/FilterBar";
import { SeverityMark } from "@/components/SeverityMark";
import { cn } from "@/lib/cn";
import {
  type Arrival,
  type Columns,
  type Mark,
  type Pick,
  type Row,
  type Tally,
  due,
  matches,
  planDashes,
} from "@/lib/flow";
import { localSeconds } from "@/lib/localTime";
import { type Tints, type Travelling, advance, draw, launch, readColors, reroute } from "./draw";
import type { FlowFeed } from "./feed";
import { HEIGHT as USUAL, MIN_WIDTH, geometry } from "./geometry";
import type { FlowView } from "./useFlowView";

const LAUNCH_MS = 250;
/** The page was away for longer than this: what passed is counted, and not sent. */
const AWAY_MS = 2000;
const MARKS_TOP = 18; // a click below a lane's name is on a second of it
const HEADING = "absolute top-2.5 text-xs text-text-secondary";
const ENTITY = { person: "user", device: "host", address: "ip" } as const;

const count = (n: number) => n.toLocaleString("en-US");
const events = (n: number) => `${count(n)} ${n === 1 ? "event" : "events"}`;
const bad = (t: { bad: number }) => (t.bad ? `, ${count(t.bad)} failed or denied` : "");
const markWords = (m: Mark) =>
  `${localSeconds(new Date(m.second))}: ${events(m.ok + m.bad)}${bad(m)}`;
const badWord = (t: Tally) =>
  t.denied === t.bad ? "denied" : t.denied ? "failed or denied" : "failed";

export function rowName(column: Pick["column"], row: Row, whoBy: Columns["whoBy"]): string {
  if (!row.rest) return row.name;
  if (column === "source") return "Other sources";
  if (column === "kind") return "Other activity";
  return whoBy === "address" ? "Other addresses" : "Everyone else";
}

function useStill(): boolean {
  const query = "(prefers-reduced-motion: reduce)";
  const [still, setStill] = useState(() => window.matchMedia?.(query).matches ?? false);
  useEffect(() => {
    const media = window.matchMedia?.(query);
    const read = () => setStill(media.matches);
    media?.addEventListener("change", read);
    return () => media?.removeEventListener("change", read);
  }, []);
  return still;
}

interface FlowStageProps {
  feed: FlowFeed;
  view: FlowView & { focus: Pick | null };
  playing: boolean;
  pick: Pick | null;
  onPick: (pick: Pick | null) => void;
  onHover: (pick: Pick | null) => void;
  onWhoBy: (by: Columns["whoBy"]) => void;
  /** A click on how many are High (the Live page): lists them. */
  onHigh?: () => void;
  /** Higher than usual, with larger text: a screen on the wall. */
  height?: number;
  /** Quiet sources, and for how long: "33 min". */
  quiet?: ReadonlyMap<string, string>;
  /** Dashes on screen at once, at most (ADR-0059 row 14). */
  maxDashes: number;
}

/** The picture (ADR-0059): source, what happened, person or device. The canvas draws what
 * moves; every row and number is an element over it, read from the same counts. */
export function FlowStage(props: FlowStageProps) {
  const { feed, view, playing, pick, onPick, onHover, onWhoBy, onHigh, maxDashes, quiet } = props;
  const height = props.height ?? USUAL;
  const text = height > USUAL ? "text-md" : "text-sm";
  const { cols, pic } = view;
  const still = useStill();
  const box = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const [width, setWidth] = useState(MIN_WIDTH);
  useEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const watch = new ResizeObserver(() => setWidth(Math.max(MIN_WIDTH, el.clientWidth)));
    watch.observe(el);
    return () => watch.disconnect();
  }, []);
  const geo = useMemo(() => geometry(width, cols, height), [width, cols, height]);

  // What the frames read: the newest view, and the dashes on their way.
  const latest = useRef({ view, geo });
  const dashes = useRef<Travelling[]>([]);
  const tints = useRef<Tints>(new Map());
  const paint = useRef(() => {});
  useEffect(() => {
    const el = canvas.current;
    const c = el?.getContext("2d");
    if (!el || !c) return;
    const ratio = window.devicePixelRatio || 1;
    el.width = width * ratio;
    el.height = height * ratio;
    c.setTransform(ratio, 0, 0, ratio, 0, 0);
    paint.current = () => {
      const { view: v, geo: g } = latest.current;
      draw(c, height, {
        geo: g,
        cols: v.cols,
        pic: v.pic,
        now: feed.playhead(),
        colors: readColors(el),
        dashes: dashes.current,
        tints: tints.current,
        focused: !!v.focus,
        covers: (d) => !v.focus || matches(v.cols, v.focus, d, d.second),
        second: v.focus?.second,
      });
    };
    paint.current();
  }, [feed, width, height]);
  useEffect(() => {
    if (latest.current.geo !== geo)
      dashes.current = dashes.current.flatMap((d) => reroute(d, geo, cols) ?? []);
    latest.current = { view, geo };
    paint.current();
  }, [view, geo, cols]);

  useEffect(() => {
    if (!playing || still) {
      if (still) dashes.current = [];
      paint.current();
      return;
    }
    let frame = 0;
    let last = performance.now();
    let sent = feed.playhead();
    let held: Arrival[] = [];
    const step = (t: number) => {
      const now = feed.playhead();
      if (Math.abs(now - sent) > AWAY_MS) {
        sent = now;
        held = [];
      } else if (now - sent >= LAUNCH_MS) {
        const { view: v, geo: g } = latest.current;
        const arrivals = [...held, ...due(feed.flow, sent, now)];
        const plan = planDashes(arrivals, dashes.current.length, maxDashes);
        for (const d of plan.dashes) {
          const next = launch(d, g, v.cols);
          if (!next) continue;
          dashes.current.push(next);
          tints.current.set(`s${next.slots[0]}`, { left: 1, bad: false });
        }
        held = plan.held;
        sent = now;
      }
      dashes.current = advance(dashes.current, tints.current, Math.min(100, t - last));
      last = t;
      paint.current();
      frame = window.requestAnimationFrame(step);
    };
    const run = () => {
      window.cancelAnimationFrame(frame);
      if (!document.hidden) frame = window.requestAnimationFrame(step);
    };
    run();
    document.addEventListener("visibilitychange", run);
    return () => {
      window.cancelAnimationFrame(frame);
      document.removeEventListener("visibilitychange", run);
    };
  }, [feed, playing, still, maxDashes]);

  const [tip, setTip] = useState<{ lane: number; mark: Mark; x: number } | null>(null);
  const samePick = (a: Pick) =>
    pick?.column === a.column && pick.row.key === a.row.key && pick.second === a.second;
  const choose = (next: Pick) => onPick(samePick(next) ? null : next);
  /** The second under the pointer, or the one beside it: a mark is 7 pixels wide. */
  const markAt = (lane: number, e: MouseEvent): Mark | null => {
    const at = e.currentTarget.getBoundingClientRect();
    if (!e.clientX || e.clientY - at.top < MARKS_TOP) return null;
    const second = feed.playhead() - ((at.right - e.clientX) / geo.cell) * 1000;
    const near = (m: Mark) => Math.abs(m.second + 500 - second);
    const best = [...pic.marks[lane]!].sort((a, b) => near(a) - near(b))[0];
    return best && near(best) <= 1500 ? best : null;
  };
  const side = (column: "source" | "who", row: Row, i: number) => {
    const at = column === "source" ? geo.source : geo.who;
    const t = pic[column][i]!;
    const own = { column, row };
    const name = rowName(column, row, cols.whoBy);
    const silent = column === "source" && !row.rest && !t.n ? quiet?.get(row.name) : undefined;
    if (silent !== undefined)
      return (
        <div
          key={`quiet ${row.key}`}
          title={`${name}: nothing received for ${silent}`}
          style={{
            left: at.x,
            width: at.w,
            top: geo.rowTop(i, cols.source.length),
            height: geo.rowHeight,
          }}
          className={cn("absolute flex items-center px-2", text)}
        >
          <span className="min-w-0 truncate font-mono text-text-muted">{name}</span>
          <span className="ml-auto shrink-0 pl-2.5 text-text-muted">quiet {silent}</span>
        </div>
      );
    const entity = column === "who" && !row.rest && row.kind in ENTITY;
    return (
      <div
        key={`${column} ${row.rest ? "rest" : row.key}`}
        onMouseEnter={() => onHover(own)}
        onMouseLeave={() => onHover(null)}
        style={{
          left: at.x,
          width: at.w,
          top: geo.rowTop(i, cols[column].length),
          height: geo.rowHeight,
        }}
        className={cn(
          "absolute flex items-center rounded-sm px-2",
          text,
          !t.lit && "opacity-40",
          samePick(own) && "bg-row-selected shadow-[inset_2px_0_0_var(--accent-text)]",
        )}
      >
        <button
          type="button"
          aria-pressed={samePick(own)}
          aria-label={`${name}: ${events(t.n)}${bad(t)}`}
          title={`${events(t.n)}${bad(t)}. Click to see them.`}
          onClick={() => choose(own)}
          className="absolute inset-0 rounded-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
        />
        {entity ? (
          <EntityLink
            kind={ENTITY[row.kind as keyof typeof ENTITY]}
            value={row.name}
            className="relative min-w-0 truncate font-mono"
          />
        ) : (
          <span
            className={cn(
              "pointer-events-none min-w-0 truncate",
              row.rest ? "text-text-muted" : "font-mono",
            )}
          >
            {name}
          </span>
        )}
        <Numbers tally={t} />
      </div>
    );
  };
  // What the arrow keys stepped to, said to a screen reader.
  const lane = pick?.column === "kind" ? cols.kind.findIndex((r) => r.key === pick.row.key) : -1;
  const picked = pic.marks[lane]?.find((m) => m.second === pick?.second);
  return (
    <div ref={box} className="overflow-x-auto">
      <div
        role="group"
        aria-label="Events of the last minute, from source to person or device"
        data-flow-stage=""
        className="relative"
        style={{ width, height }}
      >
        <canvas
          ref={canvas}
          aria-hidden
          className="pointer-events-none absolute inset-0 h-full w-full"
        />
        <h3 className={HEADING} style={{ left: geo.source.x + 8 }}>
          Source, last minute
        </h3>
        <h3 className={HEADING} style={{ left: geo.lanes.x }}>
          What happened, last 60 seconds
        </h3>
        <div className="absolute right-3 top-1 text-sm">
          <Segmented
            label="Show who as"
            value={cols.whoBy}
            options={[
              { id: "who", label: "Person or device" },
              { id: "address", label: "Address" },
            ]}
            onChange={onWhoBy}
          />
        </div>
        <p className="sr-only" aria-live="polite">
          {picked ? markWords(picked) : ""}
        </p>
        {cols.source.map((r, i) => side("source", r, i))}
        {cols.kind.map((row, k) => {
          const t = pic.kind[k]!;
          const own = { column: "kind", row } as const;
          const name = rowName("kind", row, cols.whoBy);
          const step = (by: number) => {
            const seconds = pic.marks[k]!.map((m) => m.second).sort((a, b) => a - b);
            const from = samePick({ ...own, second: pick?.second })
              ? seconds.indexOf(pick?.second ?? -1)
              : -1;
            const next = seconds[from < 0 ? (by < 0 ? seconds.length - 1 : 0) : from + by];
            if (next !== undefined) onPick({ ...own, second: next });
          };
          return (
            <button
              key={row.rest ? "rest" : row.key}
              type="button"
              aria-pressed={pick?.column === "kind" && pick.row.key === row.key}
              aria-label={`${name}: ${events(t.n)}${bad(t)}`}
              title={`${events(t.n)}${bad(t)}. Click the name for all of them, a mark for its second.`}
              onMouseEnter={() => onHover(own)}
              onMouseLeave={() => {
                onHover(null);
                setTip(null);
              }}
              onMouseMove={(e) => {
                const mark = markAt(k, e);
                const x = e.clientX - e.currentTarget.getBoundingClientRect().left;
                setTip(mark && { lane: k, mark, x });
              }}
              onClick={(e) => {
                if (onHigh && (e.target as Element).closest("[data-high]")) onHigh();
                else choose({ ...own, second: markAt(k, e)?.second });
              }}
              onKeyDown={(e) => {
                if (e.key === "ArrowLeft") step(-1);
                else if (e.key === "ArrowRight") step(1);
                else return;
                e.preventDefault();
              }}
              style={{
                left: geo.lanes.x,
                width: geo.lanes.w,
                top: geo.laneTop(k) + 1,
                height: geo.laneHeight - 3,
              }}
              className={cn(
                "absolute flex items-start rounded-sm px-px text-left focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring",
                text,
                !t.lit && "opacity-40",
              )}
            >
              <span
                className={cn(
                  "min-w-0 truncate font-medium",
                  pick?.column === "kind" && pick.row.key === row.key && "text-accent-text",
                )}
              >
                {name}
              </span>
              <Numbers tally={t} high={onHigh ? "opens" : "counts"} />
            </button>
          );
        })}
        {cols.who.map((r, i) => side("who", r, i))}
        {tip ? (
          <div
            role="tooltip"
            style={{
              left: geo.lanes.x + Math.min(tip.x + 10, geo.lanes.w - 180),
              top: geo.laneY(tip.lane) + 14,
            }}
            className="pointer-events-none absolute z-10 whitespace-nowrap rounded border border-border-strong bg-surface-head px-2 py-1 text-sm"
          >
            {markWords(tip.mark)}
          </div>
        ) : null}
      </div>
    </div>
  );
}

interface NumbersProps {
  tally: Tally;
  /** Say how many are High. */
  high?: "counts" | "opens";
}

function Numbers({ tally, high }: NumbersProps) {
  const short = (n: number) =>
    n < 10_000 ? count(n) : `${(n / 1000).toLocaleString("en-US", { maximumFractionDigits: n < 100_000 ? 1 : 0 })}K`; // prettier-ignore
  return (
    <span className="pointer-events-none ml-auto flex shrink-0 gap-2.5 pl-2.5 tabular-nums">
      {high && tally.high ? (
        <span
          data-high=""
          title={high === "opens" ? "Click to list the High events" : undefined}
          className={cn("self-center", high === "opens" && "pointer-events-auto hover:underline")}
        >
          <SeverityMark tone="high" label={`${count(tally.high)} High`} />
        </span>
      ) : null}
      {tally.bad ? (
        <span className="text-warn">
          {short(tally.bad)} {badWord(tally)}
        </span>
      ) : null}
      <span>{short(tally.n)}</span>
    </span>
  );
}
