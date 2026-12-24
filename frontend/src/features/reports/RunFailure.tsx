import { When } from "@/components/When";
import type { FailingJob } from "@/lib/api";
import { monthWords } from "./links";

/** How many sources no longer keep the month, of how many, and whether a notice on the
 * page names them ("see below"). */
export interface Lost {
  count: number;
  total: number;
  named: boolean;
}

export function lowerFirst(s: string): string {
  return s.charAt(0).toLowerCase() + s.slice(1);
}

export function upperFirst(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** "all 12 sources no longer keep all of November 2026 (see below)", "1 source no longer
 * keeps ...": the one short line for sources no longer kept, whose list the 38-day notice
 * on Reports holds. */
export function lostLine(lost: Lost, month: string): string {
  const { count, total, named } = lost;
  const who =
    count > 1 && count === total
      ? `all ${count} sources no longer keep`
      : count === 1
        ? "1 source no longer keeps"
        : `${count} sources no longer keep`;
  return `${who} all of ${monthWords(month)}${named ? " (see below)" : ""}`;
}

/** Why the monthly run failed, chosen by the server's reason code, never read from its
 * words: sources no longer kept are the short line (`lost` from the page's own fields, or
 * else the run's counts); any other reason is the server's message, lower-cased as it
 * follows a colon. */
export function runReason(f: FailingJob, lost?: Lost): string {
  const month = f.extra?.month ?? "";
  if (f.extra?.reason === "not_whole") {
    const count = Number(f.extra.sources ?? "0");
    const counted = lost ?? { count, total: Number(f.extra.of ?? "0"), named: false };
    return counted.count > 0
      ? lostLine(counted, month)
      : `some sources no longer keep all of ${monthWords(month)}`;
  }
  return lowerFirst(f.message ?? "no message");
}

function tries(n: number): string {
  return n === 1 ? "once" : n === 2 ? "twice" : `${n} times`;
}

interface RunFailureProps {
  failure: FailingJob;
  /** Reports: the sources no longer kept, as its 38-day notice counts them. */
  lost?: Lost;
}

/** The monthly run's failure in words (ADR-0058 row 19, D236), the one way Reports and
 * Health say it, from the one record both read: retrying ("Failing since ..., tried N
 * times; trying again each hour.") or stopped ("Tried once on ... and stopped: ..."). */
export function RunFailure({ failure: f, lost }: RunFailureProps) {
  const month = monthWords(f.extra?.month ?? "");
  const reason = runReason(f, lost);
  if (f.extra?.stopped === "true")
    return (
      <>
        The {month} report could not be made. Tried {tries(f.count)} on <When iso={f.last_at} /> and
        stopped: {reason}.
      </>
    );
  return (
    <>
      The {month} report could not be made: {reason}. Failing since <When iso={f.since} />, tried{" "}
      {tries(f.count)}; trying again each hour.
    </>
  );
}
