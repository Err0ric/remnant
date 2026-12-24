import { useId, type MouseEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { EmptyState } from "@/components/EmptyState";
import { InlineError } from "@/components/InlineError";
import { Skeleton } from "@/components/Skeleton";
import { StateNotice } from "@/components/StateNotice";
import { When } from "@/components/When";
import { PageHeader, type HeaderAction } from "@/components/shell/PageHeader";
import { ApiError, api, type ReportList, type ReportOff, type ReportRow } from "@/lib/api";
import { navigate, pathFor } from "@/lib/route";
import { GenerateReport, lostIn } from "./GenerateReport";
import { MonthlyRunSwitch } from "./MonthlyRunSwitch";
import { monthWords } from "./links";
import { lostLine, lowerFirst } from "./RunFailure";

/** Reports the reader may not open, said once and never counted (D243). */
const RESTRICTED = "Some reports read sources you can't read. Ask an admin for access.";

/** Why Generate is off, beside it: the server's words, except sources no longer kept,
 * which the 38-day notice below lists once (chosen by the reason code, counted from the
 * notice's own fields). */
function offWords(off: ReportOff, list: ReportList): string {
  const lost = lostIn(list);
  const why =
    off.reason === "not_whole" && lost
      ? lostLine(lost, list.generate.month)
      : lowerFirst(off.detail);
  return `Generate report is off: ${why}.`;
}

/** Stored reports by month, in the server's order (newest month first). */
function byMonth(rows: ReportRow[]): [string, ReportRow[]][] {
  const out: [string, ReportRow[]][] = [];
  for (const r of rows) {
    const last = out[out.length - 1];
    if (last && last[0] === r.month) last[1].push(r);
    else out.push([r.month, [r]]);
  }
  return out;
}

function open(id: string) {
  return (e: MouseEvent) => {
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    navigate("report", id);
  };
}

/** Reports (ADR-0058 rows 12 and 17; ADR-0052 3.6, the Table template): one row per stored
 * report the reader may open, listed under its month, each opening the document. Admins and
 * Analysts get **Generate report** for last month, off with the server's reason when it
 * cannot be made now; on success the new report opens. Admins also get the monthly run's
 * switch and its state (row 19). */
export function ReportsPage() {
  const client = useQueryClient();
  const whyId = useId();
  const q = useQuery({ queryKey: ["reports"], queryFn: api.reports });
  const gen = useMutation({
    mutationFn: (month: string) => api.generateReport(month),
    onSuccess: (r) => navigate("report", r.report_id),
    // A refusal may mean the list's reason changed (another report started): read it again.
    onSettled: () => void client.invalidateQueries({ queryKey: ["reports"] }),
  });
  const d = q.data;
  const g = d?.generate;
  const primary: HeaderAction | undefined = g?.allowed
    ? {
        label: gen.isPending ? "Generating" : "Generate report",
        title: g.off && d ? offWords(g.off, d) : `Generate the report for ${monthWords(g.month)}`,
        describedBy: g.off ? whyId : undefined,
        disabled: Boolean(g.off) || gen.isPending,
        onClick: () => gen.mutate(g.month),
      }
    : undefined;
  const failed =
    gen.error instanceof ApiError
      ? gen.error.message
      : gen.error
        ? "The report was not generated"
        : null;
  return (
    <div className="flex min-w-0 flex-1 flex-col">
      <PageHeader title="Reports" primary={primary} />
      <div className="flex flex-col gap-3 px-5 py-3">
        {g?.allowed && g.off ? (
          // Why Generate is off, under the button: the server's words in full, wrapped.
          <p id={whyId} className="text-sm text-text-secondary">
            {d ? offWords(g.off, d) : null}
          </p>
        ) : null}
        {d?.monthly_run ? <MonthlyRunSwitch run={d.monthly_run} lost={lostIn(d)} /> : null}
        {d ? <GenerateReport list={d} failed={failed} /> : null}
        {d?.restricted ? <StateNotice>{RESTRICTED}</StateNotice> : null}
        {/* Every report hidden from this reader: the restricted note alone, no empty box. */}
        {d?.restricted && d.reports.length === 0 ? null : (
          <section className="overflow-hidden rounded-card border border-border bg-surface">
            {d ? (
              <List list={d} />
            ) : q.error ? (
              <InlineError
                what="Reports"
                error={q.error}
                onRetry={() => void q.refetch()}
                retrying={q.isFetching}
              />
            ) : (
              <Skeleton label="reports" rows={4} />
            )}
          </section>
        )}
      </div>
    </div>
  );
}

function List({ list }: { list: ReportList }) {
  if (list.reports.length === 0) return <EmptyState kind="default-empty" title="No reports yet." />;
  return (
    <table aria-label="Reports" className="w-full text-sm">
      <thead>
        <tr className="border-b border-border text-left text-text-secondary">
          <th className="w-px whitespace-nowrap px-3 py-2">Generated</th>
          <th className="w-px whitespace-nowrap px-3 py-2">By</th>
          <th className="px-3 py-2">Sources</th>
        </tr>
      </thead>
      {byMonth(list.reports).map(([month, rows]) => (
        <tbody
          key={month}
          aria-label={monthWords(month)}
          className="border-b border-border last:border-0"
        >
          <tr>
            <th
              colSpan={3}
              scope="rowgroup"
              className="px-3 pb-1 pt-2.5 text-left font-semibold text-text"
            >
              {monthWords(month)}
            </th>
          </tr>
          {rows.map((r) => (
            <tr
              key={r.report_id}
              onClick={open(r.report_id)}
              className="cursor-pointer hover:bg-surface-head"
            >
              <td className="whitespace-nowrap px-3 py-2">
                <a
                  href={pathFor("report", r.report_id)}
                  onClick={open(r.report_id)}
                  className="text-accent-text hover:underline"
                >
                  <When iso={r.generated_at} />
                </a>
              </td>
              <td className="px-3 py-2">{r.author ?? "Unknown"}</td>
              <td className="break-words px-3 py-2 font-mono text-text-secondary">
                <Sources mine={list.sources} read={r.sources} />
              </td>
            </tr>
          ))}
        </tbody>
      ))}
    </table>
  );
}

/** "All 3 sources" when a report read every source the reader has now, its list on hover;
 * otherwise the list. */
function Sources({ mine, read }: { mine: string[]; read: string[] }) {
  const all = mine.length > 0 && mine.length === read.length && mine.every((s) => read.includes(s));
  return all ? (
    <span title={read.join(", ")} className="font-sans">
      All {read.length} sources
    </span>
  ) : (
    <>{read.join(", ")}</>
  );
}
