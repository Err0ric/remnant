import { useQuery } from "@tanstack/react-query";
import { X } from "lucide-react";
import { useEffect, useState } from "react";
import { Card } from "@/components/Card";
import { CardAction } from "@/components/CardAction";
import { InlineError } from "@/components/InlineError";
import { Skeleton } from "@/components/Skeleton";
import { ResultsTable } from "@/features/search/ResultsTable";
import { type LivePick, api } from "@/lib/api";
import { openDrill } from "@/lib/drill";
import { useViewer } from "@/lib/viewer";

const NONE = new Set<string>();
const SETTLE_MS = 300;

interface LiveRowsProps {
  pick: LivePick;
  /** What was clicked, in words. */
  name: string;
  /** Its events, as the picture counted them. */
  count: number;
  onClear: () => void;
}

/** The newest events of what was clicked, as they were at the click, down to the raw line. */
export function LiveRows({ pick, name, count, onClear }: LiveRowsProps) {
  const { canRunSql = true } = useViewer();
  // The first pick is read at once; after it, only the one an arrow key held down stops at.
  const [settled, setSettled] = useState(pick);
  useEffect(() => {
    const timer = window.setTimeout(() => setSettled(pick), SETTLE_MS);
    return () => window.clearTimeout(timer);
  }, [pick]);
  const rows = useQuery({
    queryKey: ["live-rows", pick],
    queryFn: () => api.liveRows(pick),
    enabled: canRunSql && settled === pick,
    staleTime: Infinity,
  });
  const events = `${count.toLocaleString("en-US")} ${count === 1 ? "event" : "events"}`;
  const found = rows.data;
  return (
    <Card
      title={events}
      label="Rows of the picture"
      note={found && count > found.row_count ? `The newest ${found.row_count} are listed` : null}
      badge={
        <button
          type="button"
          aria-label={`Stop showing only ${name}`}
          onClick={onClear}
          className="flex h-6 items-center gap-1.5 rounded-full bg-accent-subtle pl-2.5 pr-1.5 text-sm text-accent-text"
        >
          {name}
          <X size={14} aria-hidden />
        </button>
      }
      action={
        found ? (
          <CardAction
            onClick={() =>
              openDrill({
                sql: found.drill,
                from: pick.start,
                to: pick.end,
                reads: { from: found.reads_from, to: found.reads_to },
                origin: `Live > ${name}`,
              })
            }
          >
            Open in Logs
          </CardAction>
        ) : null
      }
    >
      {!canRunSql ? (
        <p className="px-3 py-2.5 text-sm text-text-secondary">
          Your role cannot search Logs, so the events themselves are not listed.
        </p>
      ) : rows.isError ? (
        <InlineError
          what="These events"
          error={rows.error}
          onRetry={() => void rows.refetch()}
          retrying={rows.isFetching}
        />
      ) : found ? (
        <ResultsTable result={found} view="parsed" compact counted fresh={NONE} />
      ) : (
        <Skeleton label="events" className="rounded-none border-0" />
      )}
    </Card>
  );
}
