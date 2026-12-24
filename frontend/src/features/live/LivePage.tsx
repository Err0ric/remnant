import { useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { FacetSelect, Segmented } from "@/components/FilterBar";
import { InlineError } from "@/components/InlineError";
import { KpiTile } from "@/components/KpiTile";
import { PageHeader } from "@/components/shell/PageHeader";
import { Skeleton } from "@/components/Skeleton";
import { FlowKey } from "@/features/flow/FlowKey";
import { FlowStage, rowName } from "@/features/flow/FlowStage";
import { useFlowView } from "@/features/flow/useFlowView";
import { lag } from "@/features/health/flow";
import { type AlertItem, type LivePick, type LiveSummary, type Overview, api } from "@/lib/api";
import { type Columns, type Pick, WINDOW_MS, badOf, isBad } from "@/lib/flow";
import { localClock, localSeconds } from "@/lib/localTime";
import { NewAlertsCard, StandingOutCard } from "./LiveCards";
import { LiveRows } from "./LiveRows";
import { TimeStrip } from "./TimeStrip";
import { useFullScreen } from "./useFullScreen";
import { useLiveTab } from "./useLiveTab";

const MAX_DASHES = 90;
const ALERTS = 20;
const QUIET_MS = 10 * 60_000;
const LAST_MS = 30 * 60_000;
const ALL = " all";

const num = (n: number) => n.toLocaleString("en-US");

/** Failed and denied in a usual minute: the median of the strip's 30. */
export function usualBad(s: LiveSummary): number {
  const each = 60 / s.bar_s;
  const minutes: number[] = [];
  for (let i = 0; i < s.bars.length; i += each)
    minutes.push(s.bars.slice(i, i + each).reduce((n, [, bad]) => n + bad, 0));
  minutes.sort((a, b) => a - b);
  const mid = minutes.length / 2;
  return Math.round(((minutes[Math.ceil(mid) - 1] ?? 0) + (minutes[Math.floor(mid)] ?? 0)) / 2);
}

/** The click as the server is asked for it: one second, or the minute on screen. */
function asked(p: Pick, cols: Columns, now: number, bad: boolean, only: string): LivePick {
  const key = (r: Pick["row"]) => (p.column === "who" && cols.whoBy === "who" ? r.key : r.name);
  const rows = p.row.rest ? cols[p.column].filter((r) => !r.rest) : [p.row];
  const second = Math.floor(now / 1000) * 1000 + 1000;
  const start = p.second ?? second - WINDOW_MS;
  const end = p.second === undefined ? second : p.second + 1000;
  return {
    column: p.column === "who" && cols.whoBy === "address" ? "address" : p.column,
    values: rows.map(key),
    rest: p.row.rest,
    bad,
    source: only === ALL ? null : only,
    start: new Date(start).toISOString(),
    end: new Date(end).toISOString(),
  };
}

/** How many sources are read, and those that sent nothing for QUIET_MS, for how long: the
 * one list the tile, the rows, and the card read. The overdue ones, which Health calls quiet
 * for them, come first; for the others silence can be usual. */
function quietSources(health: Overview | undefined) {
  const now = health?.generated_at ?? "";
  const reading = (health?.sources ?? []).filter(
    (s) => s.condition !== "paused" && s.condition !== "shared",
  );
  const late = new Set(health?.source_summary.quiet.map((q) => q.source_id));
  const since = (s: Overview["sources"][number]) =>
    [s.source_id, lag(s.last_event_at, now) ?? "all its time"] as const;
  const silent = reading
    .filter((s) => Date.parse(now) - Date.parse(s.last_event_at ?? "1970-01-01") >= QUIET_MS)
    .sort((a, b) => Date.parse(b.last_event_at ?? "") - Date.parse(a.last_event_at ?? "") || 0);
  const overdue = new Map(reading.filter((s) => late.has(s.source_id)).map(since));
  return { reading: reading.length, overdue, quiet: new Map([...overdue, ...silent.map(since)]) };
}

/** Live (ADR-0059): every source the viewer can read, as it happens; the last
 * 30 minutes under it; who is far above their usual; and the alerts just raised. */
export function LivePage() {
  const tab = useLiveTab();
  const wall = useFullScreen();
  const [badOnly, setBadOnly] = useState(false);
  const [only, setOnly] = useState(ALL);
  const [whoBy, setWhoBy] = useState<Columns["whoBy"]>("who");
  const overview = useQuery({
    queryKey: ["overview"],
    queryFn: api.overview,
    refetchInterval: 60_000,
  });
  const newest = useQuery({
    queryKey: ["alerts", "lines", ALERTS, "newest"],
    queryFn: () => api.alertLines(ALERTS, "newest"),
    refetchInterval: 15_000,
  });
  const { reading, quiet, overdue } = useMemo(() => quietSources(overview.data), [overview.data]);
  const quietRows = useMemo(
    () => (only === ALL ? quiet : new Map([...quiet].filter(([id]) => id === only))),
    [quiet, only],
  );
  const quietIds = useMemo(() => [...quietRows.keys()], [quietRows]);
  const feed = useMemo(
    () =>
      badOnly || only !== ALL
        ? tab.feed.only(
            (g) => (!badOnly || isBad(g.outcome)) && (only === ALL || g.source === only),
          )
        : tab.feed,
    [tab.feed, badOnly, only],
  );
  const { view, pick, setPick, setHover } = useFlowView(feed, whoBy, quietIds);
  const [open, setOpen] = useState<{ pick: LivePick; name: string; count: number } | null>(null);
  const choose = (p: Pick | null) => {
    setPick(p);
    if (!p) return setOpen(null);
    const at = view.cols[p.column].findIndex((r) => r.key === p.row.key && r.rest === p.row.rest);
    const mark = view.pic.marks[at]?.find((m) => m.second === p.second);
    const n =
      p.second === undefined ? (view.pic[p.column][at]?.n ?? 0) : mark ? mark.ok + mark.bad : 0;
    const when = p.second === undefined ? "" : ` at ${localSeconds(new Date(p.second))}`;
    setOpen({
      pick: asked(p, view.cols, view.now, badOnly, only),
      name: rowName(p.column, p.row, whoBy) + when,
      count: n,
    });
  };
  // Another moment, or other events: what was picked is no longer what is drawn.
  useEffect(() => {
    setPick(null);
    setOpen(null);
  }, [tab.moment, badOnly, only, setPick]);

  const { summary } = tab;
  // By the server's clock: this machine's can be wrong.
  const now = summary ? Date.parse(summary.end) + (tab.behind ?? 0) * 1000 : Infinity;
  const alerts: AlertItem[] = (newest.data?.items ?? []).filter(
    (a) => Date.parse(a.created_at) >= now - LAST_MS,
  );
  // The last minute is counted by the picture, so a name has one number on the page; while
  // it plays another moment, by the server.
  const standing = (summary?.standing_out ?? []).map((r) =>
    tab.replaying
      ? r
      : { ...r, n: badOf(tab.feed.flow, view.now, r.who, r.who_kind, r.kind) || r.n },
  );
  const { total } = view.pic;
  const rate = total.n / 60;
  const usual = summary ? usualBad(summary) : 0;
  const sources = overview.data?.sources ?? [];
  const [silent] = quiet;
  const where =
    tab.state === "waiting"
      ? "Connecting again…"
      : tab.state === "ended"
        ? "Live stopped"
        : !tab.playing
          ? `Paused at ${localSeconds(new Date(view.now))}`
          : tab.replaying
            ? `Playing ${localClock(new Date(view.now))} again`
            : tab.behind === null || !summary
              ? "Starting…"
              : `About ${tab.behind} s behind, at the pace it happened`;
  return (
    <div className="flex min-w-0 flex-1 flex-col" data-live-page="">
      <PageHeader
        title="Live"
        count={<span role="status">{where}</span>}
        secondary={[
          ...(tab.replaying ? [{ label: "Back to live", onClick: tab.back }] : []),
          tab.playing
            ? { label: "Pause", onClick: tab.pause, disabled: tab.state !== "live" }
            : { label: "Play", onClick: tab.resume },
          ...(wall.toggle
            ? [{ label: wall.height ? "Exit full screen" : "Full screen", onClick: wall.toggle }]
            : []),
        ]}
      />
      <div className="flex flex-col gap-3 px-5 py-3">
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <Segmented
            label="Events"
            value={badOnly ? "bad" : "all"}
            options={[
              { id: "all", label: "Everything" },
              { id: "bad", label: "Failed and denied" },
            ]}
            onChange={(id) => setBadOnly(id === "bad")}
          />
          <FacetSelect
            name="Source"
            value={only}
            options={[
              { id: ALL, label: "All" },
              ...sources.map((s) => ({ id: s.source_id, label: s.source_id })),
            ]}
            onChange={setOnly}
          />
          <FlowKey />
        </div>
        {tab.error ? (
          <InlineError
            what="Live"
            error={tab.error}
            onRetry={tab.retry}
            retrying={tab.state === "starting"}
          />
        ) : null}
        <section
          aria-label="Key numbers"
          className="grid grid-cols-2 gap-px overflow-hidden rounded-card border border-border bg-border lg:grid-cols-4"
        >
          <KpiTile
            label="Events a second"
            value={rate >= 10 ? num(Math.round(rate)) : rate.toFixed(1)}
            loading={!summary}
            context={badOnly ? "failed and denied only" : "over the last minute"}
          />
          <KpiTile
            label="Failed or denied"
            value={num(total.bad)}
            loading={!summary}
            tone={only === ALL && total.bad >= 5 * Math.max(2, usual) ? "warn" : "text"}
            context={
              only === ALL ? `in the last minute, usually ${num(usual)}` : "in the last minute"
            }
          />
          <KpiTile
            label={summary?.names_hidden ? "Devices active" : "People and devices active"}
            value={tab.replaying ? "Not counted" : num(summary?.active ?? 0)}
            tone={tab.replaying ? "muted" : "text"}
            loading={!summary}
            context={tab.replaying ? "while playing again" : "in the last minute, every source"}
          />
          <KpiTile
            label="Sources sending"
            value={`${reading - quiet.size} of ${reading}`}
            tone={overdue.size ? "warn" : "text"}
            loading={!overview.data}
            page="health"
            opens="Health"
            context={silent ? `${silent[0]} quiet for ${silent[1]}` : "none is quiet"}
          />
        </section>
        <section
          aria-label="Live flow"
          className="min-w-0 rounded-card border border-border bg-surface"
        >
          <FlowStage
            feed={feed}
            view={view}
            playing={tab.playing && feed.playing}
            pick={pick}
            onPick={choose}
            onHover={(p) => setHover(pick ? null : p)}
            onWhoBy={(by) => {
              if (pick?.column === "who") choose(null);
              setWhoBy(by);
            }}
            quiet={quietRows}
            height={wall.height}
            maxDashes={MAX_DASHES}
          />
          {summary ? (
            <TimeStrip
              summary={summary}
              badOnly={badOnly}
              playhead={view.now}
              alerts={alerts}
              onPlay={(at) => void tab.play(at)}
            />
          ) : (
            <div aria-hidden style={{ height: 93 }} className="border-t border-border" />
          )}
        </section>
        {open ? (
          <LiveRows {...open} onClear={() => choose(null)} />
        ) : (
          <div className="grid gap-3 lg:grid-cols-2">
            {summary ? (
              <>
                <StandingOutCard rows={standing} quiet={overdue} again={tab.replaying} />
                <NewAlertsCard alerts={alerts} />
              </>
            ) : (
              <>
                <Skeleton label="who stands out" />
                <Skeleton label="new alerts" />
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
