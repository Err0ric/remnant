import { X } from "lucide-react";
import { useMemo, useState } from "react";
import { ResultsTable } from "@/features/search/ResultsTable";
import type { QueryResult } from "@/lib/api";
import { type Columns, type Pick, matches } from "@/lib/flow";
import { localSeconds } from "@/lib/localTime";
import { FlowKey } from "./FlowKey";
import { FlowStage, rowName } from "./FlowStage";
import type { FlowFeed } from "./feed";
import type { FlowRow } from "./rows";
import { useFlowView } from "./useFlowView";

const LISTED = 50; // rows under the picture
const FLOOD_PER_S = 100;

const count = (n: number) => n.toLocaleString("en-US");
const events = (n: number) => `${count(n)} ${n === 1 ? "event" : "events"}`;

interface FlowViewProps {
  feed: FlowFeed;
  playing: boolean;
  rows: FlowRow[];
  /** The search the rows belong to; its own rows are the Table's. */
  result: QueryResult;
  maxDashes: number;
}

interface Frozen {
  rows: FlowRow[];
  n: number;
}

/** Flow on Logs (ADR-0059): the picture, what it adds up to, and the newest rows of what is
 * picked, down to the raw line. */
export function FlowView({ feed, playing, rows, result, maxDashes }: FlowViewProps) {
  const [whoBy, setWhoBy] = useState<Columns["whoBy"]>("who");
  const { view, pick, setPick, setHover } = useFlowView(feed, whoBy);
  // While a row is open, or one second is picked, the list is as it was then: it drifts out
  // of the last minute while it is read.
  const [frozen, setFrozen] = useState<Frozen | null>(null);
  const covered = (p: Pick | null) =>
    rows.filter((r) => r.second <= view.now && (!p || matches(view.cols, p, r.tag, r.second)));
  const live = { rows: covered(pick), n: view.pic.picked };
  const list = frozen ?? live;
  const { total } = view.pic;
  const choose = (next: Pick | null) => {
    setPick(next);
    if (next?.second === undefined) return setFrozen(null);
    const lane = view.cols.kind.findIndex((r) => r.key === next.row.key);
    const mark = view.pic.marks[lane]?.find((m) => m.second === next.second);
    setFrozen({ rows: covered(next), n: mark ? mark.ok + mark.bad : 0 });
  };
  const shown = useMemo(() => list.rows.slice(0, LISTED).map((r) => r.row), [list.rows]);
  const perSecond = Math.round(total.n / 60);
  const chip = pick
    ? rowName(pick.column, pick.row, whoBy) +
      (pick.second === undefined ? "" : ` at ${localSeconds(new Date(pick.second))}`)
    : null;
  return (
    <div className="flex min-w-0 flex-col">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-border px-3 py-1.5 text-sm text-text-secondary">
        <span data-flow-total="" className="tabular-nums">
          {events(total.n)} in the last minute, {count(total.bad)} failed or denied
        </span>
        <FlowKey />
      </div>
      <FlowStage
        feed={feed}
        view={view}
        playing={playing}
        pick={pick}
        onPick={choose}
        onHover={(p) => setHover(pick ? null : p)}
        onWhoBy={(by) => {
          if (pick?.column === "who") choose(null);
          setWhoBy(by);
        }}
        maxDashes={maxDashes}
      />
      {perSecond >= FLOOD_PER_S ? (
        <p className="border-l-2 border-t border-border border-l-warn px-3 py-1.5 text-sm text-text-secondary">
          About {count(perSecond)} events a second. Each dash stands for many events; the counts
          stay exact, and the rows below are the newest of each.
        </p>
      ) : null}
      <section aria-label="Rows of the picture" className="border-t border-border">
        <div className="flex h-10 items-center gap-3 px-3 text-sm">
          <h3 className="font-semibold">{pick ? events(list.n) : "Newest events"}</h3>
          {chip ? (
            <button
              type="button"
              aria-label={`Stop showing only ${chip}`}
              onClick={() => choose(null)}
              className="flex h-6 items-center gap-1.5 rounded-full bg-accent-subtle pl-2.5 pr-1.5 text-accent-text"
            >
              {chip}
              <X size={14} aria-hidden />
            </button>
          ) : null}
          {pick && list.n > shown.length ? (
            <span className="text-text-muted">
              {shown.length
                ? `The newest ${shown.length} are listed`
                : "None of them is among the newest rows sent to this page"}
            </span>
          ) : null}
        </div>
        {shown.length ? (
          <ResultsTable
            result={{ ...result, rows: shown, row_count: shown.length, truncated: false }}
            view="parsed"
            compact
            counted
            fresh={NONE}
            onOpenChange={(open) => {
              if (open) setFrozen((was) => was ?? live);
              else if (pick?.second === undefined) setFrozen(null);
            }}
          />
        ) : pick ? null : (
          <p className="px-3 pb-3 text-sm text-text-secondary">
            {total.n
              ? "Rows are listed from the events that arrive after Live started."
              : "Nothing in the last minute."}
          </p>
        )}
      </section>
    </div>
  );
}

const NONE = new Set<string>();
