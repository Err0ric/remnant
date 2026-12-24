import type { MouseEvent } from "react";
import { StateNotice } from "@/components/StateNotice";
import type { ReportList } from "@/lib/api";
import { navigate, pathFor } from "@/lib/route";
import { monthWords } from "./links";
import type { Lost } from "./RunFailure";

/** The 38-day notice's lists: sources keeping fewer than 38 days (named unless all do) and
 * sources no longer keeping last month though they keep enough now (`not_whole`). */
function lists(list: ReportList) {
  const short = list.keeps_fewer;
  const every = short.length > 0 && short.length === list.sources.length;
  const off = list.generate.off;
  const lost = off?.reason === "not_whole" ? off.not_whole.map((w) => w.source_id) : [];
  const gone = lost.filter((s) => !short.includes(s));
  return { short, every, lost, gone };
}

/** Last month's sources no longer kept, as the notice counts them; `named` when the notice
 * lists every one of them by name. Undefined when last month is not short of any. */
export function lostIn(list: ReportList): Lost | undefined {
  const { every, lost, short } = lists(list);
  if (!lost.length) return undefined;
  const named = !(every && lost.some((s) => short.includes(s)));
  return { count: lost.length, total: list.sources.length, named };
}

interface GenerateReportProps {
  list: ReportList;
  /** What the server said when generating failed, in its own words. */
  failed: string | null;
}

function toSources(e: MouseEvent) {
  if (e.metaKey || e.ctrlKey || e.shiftKey) return;
  e.preventDefault();
  navigate("sources");
}

/** The state notice before a month can be made (ADR-0058 row 3), for those who may
 * generate: sources that keep fewer than 38 days, as the server counts them (`keeps_fewer`
 * over `sources`), and a refusal. Why Generate is off now sits beside the button. */
export function GenerateReport({ list, failed }: GenerateReportProps) {
  if (!list.generate.allowed) return null;
  // Sources that no longer keep last month though they keep 38 days now: listed here only.
  const { short, every, gone } = lists(list);
  return (
    <>
      {short.length || gone.length ? (
        <StateNotice>
          Monthly reports need 38 days of events from every source.{" "}
          {!short.length
            ? ""
            : every
              ? `None of your ${short.length} sources keeps that long. `
              : `These keep fewer days: ${short.join(", ")}. `}
          {gone.length
            ? `These no longer keep all of ${monthWords(list.generate.month)}: ${gone.join(", ")}. `
            : ""}
          <a
            href={pathFor("sources")}
            onClick={toSources}
            className="text-accent-text hover:underline"
          >
            Change it in Sources
          </a>
        </StateNotice>
      ) : null}
      {failed ? (
        <p role="alert" className="text-sm text-danger">
          {failed}
        </p>
      ) : null}
    </>
  );
}
