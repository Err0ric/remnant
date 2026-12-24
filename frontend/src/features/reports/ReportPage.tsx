import { useQuery } from "@tanstack/react-query";
import { useEffect } from "react";
import { InlineError } from "@/components/InlineError";
import { Skeleton } from "@/components/Skeleton";
import { StateNotice } from "@/components/StateNotice";
import { PageHeader } from "@/components/shell/PageHeader";
import { NotFoundPage } from "@/features/notfound/NotFoundPage";
import { ApiError, api, type Report, type ReportSection } from "@/lib/api";
import { PRODUCT_NAME } from "@/lib/branding";
import { localStamp } from "@/lib/localTime";
import { AiUsageCard } from "./AiUsageCard";
import { FunnelCard } from "./FunnelCard";
import { monthWords } from "./links";
import { RisksCard } from "./RisksCard";
import { SeverityCard } from "./SeverityCard";
import { SourcesCard } from "./SourcesCard";

const notFound = (e: unknown) => e instanceof ApiError && e.status === 404;

/** A stored Monthly report (ADR-0058 rows 1, 7, 10, 13, 17): a document, one column sized
 * for a printed page, read from its stored row only. A named exception to the five body
 * templates, like Ask AI (DESIGN.md 6.0). A report the reader may not open is not found.
 * Print (rows 11, 16) is the browser's own: the button only calls it, and `beforeprint`
 * writes the one `report.print` row, whichever way the print started. */
export function ReportPage({ id }: { id: string }) {
  const q = useQuery({
    queryKey: ["report", id],
    queryFn: () => api.report(id),
    retry: (n, e) => !notFound(e) && n < 2,
    staleTime: Infinity, // a stored report never changes
  });
  const loaded = q.data !== undefined;
  useEffect(() => {
    if (!loaded) return;
    // A failed audit post cannot stop a print the browser has already started.
    const audit = () => void api.printReport(id).catch(() => undefined);
    window.addEventListener("beforeprint", audit);
    return () => window.removeEventListener("beforeprint", audit);
  }, [id, loaded]);
  if (notFound(q.error)) return <NotFoundPage />;
  const r = q.data;
  return (
    <div className="flex min-w-0 flex-1 flex-col">
      <PageHeader
        title="Monthly report"
        secondary={r ? [{ label: "Print", onClick: () => window.print() }] : undefined}
      />
      <div data-report-document="" className="flex w-full max-w-[816px] flex-col gap-3 px-5 py-3">
        {r ? (
          <Document r={r} />
        ) : q.error ? (
          <InlineError
            what="The report"
            error={q.error}
            onRetry={() => void q.refetch()}
            retrying={q.isFetching}
          />
        ) : (
          <Skeleton label="the report" rows={12} />
        )}
      </div>
    </div>
  );
}

function Document({ r }: { r: Report }) {
  const by = (key: string): ReportSection =>
    r.text.sections.find((s) => s.key === key) ?? {
      key, title: key, sentences: [], notes: [], counted: "", changes: {},
    }; // prettier-ignore
  return (
    <>
      <header className="flex flex-col gap-1">
        <p className="text-sm text-text-secondary">{PRODUCT_NAME}</p>
        <h2 className="text-xl font-semibold text-text">{monthWords(r.month)}</h2>
        <dl className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-text-secondary">
          {[
            ["Numbers as of", localStamp(r.generated_at, r.timezone)],
            ["By", r.author ?? "Unknown"],
            ["Sources", String(r.figures.sources.length)],
            ["Time zone", r.timezone],
          ].map(([term, value]) => (
            <div key={term} className="flex gap-1">
              <dt>{term}</dt>
              <dd className="text-text">{value}</dd>
            </div>
          ))}
        </dl>
      </header>
      {r.text.header.map((line) => (
        <StateNotice key={line}>{line}</StateNotice>
      ))}
      <FunnelCard r={r} section={by("funnel")} />
      <SeverityCard r={r} section={by("detections")} />
      <AiUsageCard r={r} section={by("ai")} />
      <RisksCard section={by("risks")} />
      <SourcesCard r={r} section={by("sources")} />
      {/* Row 13: matches a paper copy to the stored report. */}
      <footer aria-label="Report id and hash" className="text-xs text-text-muted">
        Report <span className="font-mono">{r.report_id}</span>, figures hash{" "}
        <span className="font-mono">{r.hash_prefix}</span>
      </footer>
    </>
  );
}
