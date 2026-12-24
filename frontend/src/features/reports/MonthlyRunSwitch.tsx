import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { MouseEvent } from "react";
import { StateNotice } from "@/components/StateNotice";
import { Switch } from "@/components/Switch";
import { ApiError, api, type MonthlyRun } from "@/lib/api";
import { navigate, pathFor } from "@/lib/route";
import { monthWords } from "./links";
import { RunFailure, type Lost } from "./RunFailure";

function toReport(id: string) {
  return (e: MouseEvent) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    navigate("report", id);
  };
}

const ORDINAL: Record<string, string> = { one: "st", two: "nd", few: "rd", other: "th" };

/** "the 2nd at 4:00 PM UTC": when the run makes a month's report, in the install's zone. */
export function runsAt(iso: string, timeZone: string): string {
  const d = new Date(iso);
  const day = Number(d.toLocaleString("en-US", { day: "numeric", timeZone }));
  const rule = new Intl.PluralRules("en-US", { type: "ordinal" }).select(day);
  const time = d.toLocaleTimeString("en-US", {
    hour: "numeric",
    minute: "2-digit",
    timeZone,
    timeZoneName: "short",
  });
  return `the ${day}${ORDINAL[rule] ?? "th"} at ${time}`;
}

interface MonthlyRunSwitchProps {
  run: MonthlyRun;
  /** Last month's sources no longer kept, as the 38-day notice below counts them. */
  lost: Lost | undefined;
}

/** "Make the report each month" (ADR-0058 row 19), for Admins: the switch, who the run is
 * as (the Admin who last switched it on), and how last month's run stands, all as the
 * server says. A failed run is a state notice in the words Health uses (D236). Nothing is
 * sent anywhere. */
export function MonthlyRunSwitch({ run, lost }: MonthlyRunSwitchProps) {
  const client = useQueryClient();
  const change = useMutation({
    mutationFn: (on: boolean) => api.switchMonthlyRun(on),
    onSettled: () => void client.invalidateQueries({ queryKey: ["reports"] }),
  });
  const on = run.state !== "off";
  const when = run.opens_at ? ` on ${runsAt(run.opens_at, run.timezone)}` : "";
  return (
    <section
      aria-label="Monthly run"
      className="flex flex-col gap-2 rounded-card border border-border bg-surface px-3 py-2 text-sm"
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Switch
          checked={on}
          disabled={change.isPending}
          onChange={(v) => change.mutate(v)}
          label={<span className="font-semibold text-text">Make the report each month</span>}
        />
        <span className="text-text-secondary">
          {!on ? (
            `Off. When on, last month's report is made${when}, using your access.`
          ) : (
            <>
              Runs as {run.owner ?? "a removed account"}.{" "}
              {run.state === "made" && run.report_id ? (
                <>
                  The {monthWords(run.month)} report was made.{" "}
                  <a
                    href={pathFor("report", run.report_id)}
                    onClick={toReport(run.report_id)}
                    className="text-accent-text hover:underline"
                  >
                    Open it
                  </a>
                </>
              ) : run.state === "waiting" ? (
                (run.detail ?? "Waiting for its next check.")
              ) : null}
            </>
          )}
        </span>
      </div>
      {run.state === "failing" && run.failure ? (
        <StateNotice blind>
          <RunFailure failure={run.failure} lost={lost} />
        </StateNotice>
      ) : null}
      {change.error ? (
        <p role="alert" className="text-danger">
          {change.error instanceof ApiError ? change.error.message : "The change was not saved"}
        </p>
      ) : null}
    </section>
  );
}
