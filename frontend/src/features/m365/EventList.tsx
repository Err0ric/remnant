import { Skeleton } from "@/components/Skeleton";
import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { api, type M365Overview, type QueryResult } from "@/lib/api";
import { openDrill } from "@/lib/drill";
import { InlineError } from "@/components/InlineError";
import { SectionTitle } from "@/components/SectionTitle";
import { ResultsTable } from "@/features/search/ResultsTable";

interface EventListProps {
  title: string;
  /** The Search query behind the list, for Open in Logs. */
  sql: string;
  /** Which list the server runs (its SQL is built there, never sent from here). */
  list: keyof M365Overview["lists"];
  /** Sign-ins: the outcome class and kind picked. */
  filter?: { cls: string; mode: string };
  m: M365Overview;
  /** Filters shown in the header, beside the count. */
  controls?: ReactNode;
  /** What one row is, for the count beside the title: ["app consent", "app consents"]. */
  noun: readonly [string, string];
}

/** Headers for the columns the Microsoft 365 lists name in their server queries
 * (`app/search/m365.py`); schema columns keep the shared labels of the results table. */
const LABELS: Readonly<Record<string, string>> = {
  app: "App",
  app_id: "App ID",
  code: "Code",
  country: "Country",
  interactive: "Interactive",
  operation: "Operation",
  outcome: "Outcome",
  permissions: "Permissions",
  person: "Person",
  reason: "Reason",
  result: "Result",
  // status_id is "Status" in the shared columnLabel (lib/search.ts).
};
// Event ids of a consent: for Open in Logs, not a column to read.
const HIDDEN = ["event_ids"];

// Sign-ins only: columns the tab's own filters or title decide (Real failures,
// Interactive) or that are often empty, shown only when they differ between the rows
// returned.
const SAME_SAYS_NOTHING = ["outcome", "interactive", "severity_id"];

/** The list's hidden columns. On Sign-ins also the device (in each open row, as on the
 * person page) and each of `SAME_SAYS_NOTHING` that reads the same on every row (a column
 * of "·", or of "failed" under Real failures, says nothing, as the address page's Kind),
 * so the reason and app read whole at 1440px (polish pass, 2026-11-23). */
export function hiddenFor(r: QueryResult, list: string): string[] {
  if (list !== "sign_ins") return HIDDEN;
  const same = SAME_SAYS_NOTHING.filter((c) => {
    const i = r.columns.indexOf(c);
    return i >= 0 && r.rows.length > 1 && r.rows.every((row) => row[i] === r.rows[0]?.[i]);
  });
  return [...HIDDEN, "device_hostname", ...same];
}

/** One tab's events over the page window, in the Search table (ADR-0038 section 5). */
export function EventList({ title, sql, list, filter, m, controls, noun }: EventListProps) {
  const q = useQuery<QueryResult>({
    queryKey: ["m365-list", list, filter?.cls, filter?.mode, m.start, m.end],
    queryFn: () => api.m365List(list, m.start, m.end, filter),
  });
  return (
    <section aria-label={title} className="rounded-card border border-border bg-surface">
      <div className="flex flex-wrap items-center gap-3 border-b border-border px-3 py-2">
        <SectionTitle>{title}</SectionTitle>
        {q.data ? (
          <span className="text-sm text-text-muted">
            {q.data.row_count.toLocaleString()}
            {q.data.truncated ? "+" : ""} {q.data.row_count === 1 ? noun[0] : noun[1]}
          </span>
        ) : null}
        {controls}
        <button
          type="button"
          onClick={() =>
            openDrill({ sql, from: m.start, to: m.end, origin: `Microsoft 365 > ${title}` })
          }
          className="ml-auto text-sm text-accent-text hover:underline"
        >
          Open in Logs
        </button>
      </div>
      {q.isLoading ? (
        <Skeleton label="the events" rows={4} className="rounded-none border-0" />
      ) : q.isError ? (
        <InlineError
          what={title}
          error={q.error}
          onRetry={() => void q.refetch()}
          retrying={q.isFetching}
        />
      ) : q.data && q.data.row_count === 0 ? (
        <p className="p-3 text-sm text-text-secondary">Nothing in this window.</p>
      ) : q.data ? (
        <ResultsTable
          result={q.data}
          view="parsed"
          compact
          geo={q.data.geo}
          labels={LABELS}
          hidden={hiddenFor(q.data, list)}
          counted
          // Where the list has a Country column, the place goes on hover, as the person
          // page's list has it, and the width to the app names (polish pass, 2026-11-23).
          placeOnHover={q.data.columns.includes("country")}
          // A sign-in's reason gives way before its app name; other lists keep theirs.
          shrinkFirst={list === "sign_ins" ? "reason" : undefined}
        />
      ) : null}
    </section>
  );
}
