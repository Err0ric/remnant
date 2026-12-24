import { EmptyState } from "@/components/EmptyState";
import { StateNotice } from "@/components/StateNotice";
import { When } from "@/components/When";
import { About } from "@/components/About";
import { Skeleton } from "@/components/Skeleton";
import { ChangePill } from "@/components/ChangePill";
import { createContext, useContext, type ReactNode } from "react";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { useQuery } from "@tanstack/react-query";
import {
  api,
  DASHBOARD_PARTS,
  type DashboardPart,
  type DashboardSections,
  type PageWindow,
  type SectionKpi,
  type SectionHistory,
  type SectionRow,
  type SectionSeries,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { navigate, pathFor } from "@/lib/route";
import { openDrill } from "@/lib/drill";
import { EntityLink } from "@/components/EntityLink";
import { Truncate } from "@/components/Truncate";
import { InlineError } from "@/components/InlineError";
import { useViewer } from "@/lib/viewer";
import { comparisonLabel, comparisonTime, previousPhrase } from "./pageWindow";
import { startIndex, TrendChart, TrendLegend } from "./TrendChart";
import { compareLine } from "./History";
import { Card } from "@/components/Card";
import { CardAction } from "@/components/CardAction";
import { PanelTitle } from "@/components/PanelTitle";
import { notCountedExtra, useSignInAbout } from "@/features/m365/signInCounting";
import { COUNTED } from "./counted";
import { KpiTile } from "@/components/KpiTile";
import { KpiEmpty } from "@/components/KpiEmpty";
import type { DashboardShape } from "./shape";
import { Slot } from "./slot";

/** The section around a card: its comparison state and what drill-throughs need. */
/** The window a section counts over: its start, now, and the start of the one before. */
export type Bounds = Pick<DashboardSections, "start" | "end" | "before">;

interface Ctx {
  history: SectionHistory;
  before: string;
  title: string;
  s: Bounds | null;
  /** Where the page is, for Search's origin line ("Dashboard", "Microsoft 365 > Overview"). */
  area: string;
}
const Compare = createContext<Ctx>({
  history: { compared: true, since: null },
  before: "",
  title: "",
  s: null,
  area: "Dashboard",
});

type Span = "now" | "before" | { from: string; to: string };

/** Opens a number's rows in Logs (ADR-0039): the page window, the window before, or one
 * chart point. Undefined when the server sent no query. */
export function useDrill() {
  const c = useContext(Compare);
  return (sql: string | null | undefined, label: string, span: Span = "now") => {
    if (!sql || !c.s) return undefined;
    const s = c.s;
    const [from, to] =
      span === "now"
        ? [s.start, s.end]
        : span === "before"
          ? [s.before, s.start]
          : [span.from, span.to];
    const where = c.title ? `${c.area} > ${c.title}` : c.area;
    return () => openDrill({ sql, from, to, origin: `${where} > ${label}` });
  };
}

export const DRILL =
  "cursor-pointer rounded-sm decoration-1 underline-offset-4 hover:underline focus-visible:outline focus-visible:outline-1 focus-visible:outline-focus-ring";

function bucketLabel(iso: string, w: PageWindow): string {
  const d = new Date(iso);
  return w === "24h"
    ? d.toLocaleTimeString("en-US", { hour: "numeric" })
    : d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

/** The change as a neutral pill beside the number: more is not good or bad by itself.
 * It opens the same search over the window before. */
function Delta({ kpi, label, noun }: { kpi: SectionKpi; label: string; noun: string }) {
  const { before } = useContext(Compare);
  const drill = useDrill();
  if (kpi.before === null) return null;
  const d = kpi.value - kpi.before;
  const open = drill(kpi.drill_before ?? kpi.drill, `${label} (${before})`, "before");
  const text = d === 0 ? "same" : `${d > 0 ? "↑" : "↓"} ${Math.abs(d).toLocaleString()}`;
  return (
    <ChangePill
      change={d}
      spoken={`${text} against the window before${open ? `; open its ${noun} in Logs` : ""}`}
      title={
        open ? `Open ${kpi.before.toLocaleString()} ${noun} from ${before} in Logs` : undefined
      }
      onOpen={open ?? undefined}
    />
  );
}

export interface KpiProps {
  label: string;
  kpi: SectionKpi | null;
  /** What the number counts, for "Open 12 events in Logs". */
  noun?: string;
  context?: ReactNode;
  /** A sub-line with its own list ("2 blocked"): opens `kpi.extra_drill`. */
  extra?: { text: string; label: string; noun: string };
  /** Shown instead of a number when the count needs a setting or a source. */
  empty?: ReactNode;
  /** "How this is counted", behind an (i) beside the label. Required: every number says
   * how it is counted (owner 2026-11-02). */
  about: string;
  /** What feeds this number is paused or stopped (D236): a zero would read as "nothing
   * happened", so it says "Not running" instead. A number above zero is still shown. */
  notRunning?: boolean;
}

export function Kpi({
  label,
  kpi,
  noun = "events",
  context,
  extra,
  empty,
  about,
  notRunning = false,
}: KpiProps) {
  const { history } = useContext(Compare);
  const drill = useDrill();
  const partial = !history.compared && kpi !== null && kpi.before !== null;
  const open = kpi ? drill(kpi.drill, label) : undefined;
  const openExtra = kpi && extra ? drill(kpi.extra_drill, extra.label) : undefined;
  const value = kpi ? (
    <span
      className={cn(
        "text-kpi tabular-nums min-[1500px]:text-kpi-lg",
        kpi.value === 0 ? "text-text-muted" : "text-text",
      )}
    >
      {kpi.value.toLocaleString()}
    </span>
  ) : null;
  return (
    <div data-kpi={label} className="flex min-w-0 flex-col gap-0.5 bg-surface px-3 py-2.5">
      <span className="flex min-w-0 items-start gap-1.5">
        <PanelTitle as="span" className="line-clamp-2 min-w-0" title={label}>
          {label}
        </PanelTitle>
        <About text={about} />
      </span>
      {kpi && notRunning && kpi.value === 0 ? (
        <span data-not-running="" className="py-1.5 text-md text-warn">
          Not running
        </span>
      ) : kpi ? (
        <span className="flex flex-wrap items-center gap-x-2">
          {open ? (
            <button
              type="button"
              data-drill=""
              onClick={open}
              title={`Open ${kpi.value.toLocaleString()} ${noun} in Logs`}
              aria-label={`${label}: ${kpi.value.toLocaleString()}. Open ${noun} in Logs`}
              className={DRILL}
            >
              {value}
            </button>
          ) : (
            value
          )}
          {partial ? null : <Delta kpi={kpi} label={label} noun={noun} />}
        </span>
      ) : (
        <KpiEmpty>{empty}</KpiEmpty>
      )}
      {openExtra && extra ? (
        <button
          type="button"
          data-drill=""
          onClick={openExtra}
          title={`Open ${extra.noun} in Logs`}
          className={cn(DRILL, "self-start text-left text-sm text-text-muted")}
        >
          {extra.text}
        </button>
      ) : null}
      {/* In full: every context here is a few fixed words or a short link. */}
      {context ? <span className="text-sm text-text-muted">{context}</span> : null}
    </div>
  );
}

export function SetCountries() {
  const { isAdmin } = useViewer();
  return isAdmin ? (
    <a
      href={pathFor("enrichment")}
      onClick={(e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey) return;
        e.preventDefault();
        navigate("enrichment");
      }}
      className="text-accent-text hover:underline"
    >
      Set approved countries
    </a>
  ) : (
    <>Approved countries not set</>
  );
}

/** Gives cards outside a Dashboard section what drill-throughs need. */
export function DrillScope({
  bounds,
  area,
  title = "",
  history = { compared: true, since: null },
  before,
  children,
}: {
  bounds: Bounds;
  area: string;
  title?: string;
  history?: SectionHistory;
  before: string;
  children: ReactNode;
}) {
  return (
    <Compare.Provider value={{ history, before, title, s: bounds, area }}>
      {children}
    </Compare.Provider>
  );
}

interface SectionProps {
  title: string;
  from?: string;
  s: Bounds;
  window: PageWindow;
  history: SectionHistory;
  /** The first row of the body: a sentence about the counting, or a state notice. */
  note?: ReactNode;
  /** A small status tag in the header: a fact about every number here. */
  badge?: ReactNode;
  /** The full list behind the section ("View all"). */
  action?: ReactNode;
  kpis: ReactNode;
  count: number;
  chart: ReactNode;
  table: ReactNode;
}

/** The page grammar: header, a KPI strip, then a chart and a top-N table. */
function Section({
  title,
  from,
  s,
  window,
  history,
  note,
  badge,
  action,
  kpis,
  count,
  chart,
  table,
}: SectionProps) {
  const before = previousPhrase(window);
  const compare = compareLine(history.compared, history.starts, before);
  return (
    <Compare.Provider value={{ history, before, title, s, area: "Dashboard" }}>
      <Card
        title={title}
        note={from ? `from ${from}. ${compare}` : compare}
        badge={badge}
        action={action}
      >
        {note ? <div className="border-b border-border px-3 py-1.5 text-sm">{note}</div> : null}
        <div
          className={cn(
            "grid gap-px bg-border",
            count === 4
              ? "grid-cols-2 lg:grid-cols-4"
              : "grid-cols-2 lg:grid-cols-[repeat(auto-fit,minmax(150px,1fr))]",
          )}
        >
          {kpis}
        </div>
        <div className="grid min-w-0 gap-4 border-t border-border p-3 lg:grid-cols-2 min-[1500px]:grid-cols-[3fr_2fr]">
          <div className="min-w-0">{chart}</div>
          <div className="min-w-0">{table}</div>
        </div>
      </Card>
    </Compare.Provider>
  );
}

const hourFmt = (d: Date) => d.toLocaleTimeString("en-US", { hour: "numeric" });
const dayFmt = (d: Date) => d.toLocaleDateString("en-US", { month: "short", day: "numeric" });

/** Failed sign-ins over the window: one amber line (failures are routine, not severity;
 * owner edit 2), hourly through 7 days, with the window before dashed. */
function FailedTrend({ s }: { s: DashboardSections }) {
  const drill = useDrill();
  const id = s.identity;
  if (!id) return null;
  const t = id.failed_trend;
  const hourly = s.window !== "30d";
  const at = (i: number) => new Date(t.points[i] ?? "");
  const rate = id.sign_ins ? ((id.failed.value / id.sign_ins) * 100).toFixed(1) : "0";
  const before = comparisonLabel(s.window);
  const name = (d: Date) => (hourly ? `${dayFmt(d)}, ${hourFmt(d)}` : dayFmt(d));
  const pointName = (i: number) => name(at(i));
  const begin = startIndex(t.points, id.history.since);
  return (
    <TrendChart
      title={`Failed sign-ins per ${hourly ? "hour" : "day"}`}
      // Where the data starts goes in the legend, not here: the caption stays one line at
      // 1280 px, as the skeleton's box assumes (fix list item 27).
      note={`${id.failed.value.toLocaleString()} of ${id.sign_ins.toLocaleString()} sign-ins failed (${rate}%)`}
      firstWithData={begin}
      partial="so far"
      series={[{ key: "failed", label: "Failed sign-ins", values: t.counts, color: "warn" }]}
      onOpen={(i) =>
        drill(id.failed.drill, `Failed sign-ins, ${pointName(i)}`, {
          from: t.points[i] ?? s.start,
          to: t.points[i + 1] ?? s.end,
        })?.()
      }
      previous={
        id.history.compared
          ? {
              label: before,
              values: t.before,
              pointLabel: (i) => name(comparisonTime(s.window, at(i))),
            }
          : undefined
      }
      pointLabel={(i) => (hourly ? `${dayFmt(at(i))}, ${hourFmt(at(i))}` : dayFmt(at(i)))}
      axisLabel={(i) => (s.window === "24h" ? hourFmt(at(i)) : dayFmt(at(i)))}
      summary={`Failed sign-ins per ${hourly ? "hour" : "day"}: ${id.failed.value.toLocaleString()} in this window${
        id.history.compared
          ? `, ${t.before.reduce((a, b) => a + b, 0).toLocaleString()} in the window before`
          : ""
      }`}
      legend={
        <TrendLegend
          items={[
            { label: "This window", color: "warn" },
            ...(id.history.compared ? [{ label: before, dashed: true }] : []),
            ...(begin !== undefined
              ? [{ label: `No data before ${dayFmt(at(begin))}`, hatch: true }]
              : []),
          ]}
        />
      }
    />
  );
}

interface MultiplesProps {
  title: string;
  series: SectionSeries[];
  buckets: string[];
  window: PageWindow;
  mono?: boolean;
  empty: string;
  /** What a row's name opens instead of its events (a rule opens Alerts > Rules on it);
   * the total then opens the events. */
  onName?: (label: string) => void;
  /** Rows whose counts are lower bounds, and the muted words said under their name
   * ("stopped at 1,000 matches"). */
  cut?: { rules: string[]; note: string };
}

/** Small multiples: one row of bars per host or rule on its own scale, with its peak and
 * total, instead of a stack of colors (severity colors stay reserved; call 5). */
function Multiples({ title, series, buckets, window, mono, empty, onName, cut }: MultiplesProps) {
  const drill = useDrill();
  return (
    <figure className="min-w-0">
      <figcaption className="mb-2 text-sm font-semibold">
        {title}{" "}
        <span className="font-normal text-text-muted">
          per {window === "24h" ? "hour" : "day"}, each row on its own scale
        </span>
      </figcaption>
      {series.length === 0 ? (
        <p className="text-sm text-text-secondary">{empty}</p>
      ) : (
        <table className="w-full text-sm">
          <thead className="sr-only">
            <tr>
              <th>Name</th>
              <th>Per {window === "24h" ? "hour" : "day"}</th>
              <th>Peak</th>
              <th>Total</th>
            </tr>
          </thead>
          <tbody>
            {series.map((s) => {
              const peak = Math.max(...s.counts);
              const total = s.counts.reduce((a, b) => a + b, 0);
              const open = drill(s.drill, `${title} > ${s.label}`);
              return (
                <tr
                  key={s.label}
                  data-row={s.label}
                  onClick={open}
                  className={cn(
                    "border-b border-border last:border-b-0",
                    open && "cursor-pointer hover:bg-surface-head",
                  )}
                >
                  <td
                    // A rule's name is a sentence: two lines before it is cut.
                    className={cn(
                      "max-w-0 py-1.5 pr-3",
                      !onName && "truncate",
                      mono && "font-mono",
                    )}
                    title={s.label}
                    style={{ width: "34%" }}
                  >
                    {onName ? (
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          onName(s.label);
                        }}
                        title={`Open the rule ${s.label}`}
                        className="line-clamp-2 max-w-full break-words text-left text-accent-text hover:underline"
                      >
                        {s.label}
                      </button>
                    ) : open ? (
                      <button
                        type="button"
                        data-drill=""
                        onClick={(e) => {
                          e.stopPropagation();
                          open();
                        }}
                        title={`Open ${total.toLocaleString()} events in Logs`}
                        className={cn(DRILL, "max-w-full truncate text-left")}
                      >
                        {s.label}
                      </button>
                    ) : (
                      s.label
                    )}
                    {cut?.rules.includes(s.label) ? (
                      <span data-cut="" className="block text-xs text-text-muted">
                        {cut.note}
                      </span>
                    ) : null}
                  </td>
                  <td className="py-1.5 pr-3" style={{ width: "46%" }}>
                    <div
                      role="img"
                      aria-label={`${s.label}: peak ${peak}, total ${total}`}
                      className="flex h-5 items-end gap-px"
                    >
                      {s.counts.map((n, i) => (
                        <div
                          key={buckets[i] ?? i}
                          title={`${bucketLabel(buckets[i] ?? "", window)}: ${n}`}
                          className={cn("min-w-0 flex-1", n ? "bg-accent" : "bg-border")}
                          style={{
                            height: n ? `${Math.max(12, (n / Math.max(1, peak)) * 100)}%` : "1px",
                          }}
                        />
                      ))}
                    </div>
                  </td>
                  <td className="whitespace-nowrap py-1.5 pr-3 text-right font-mono tabular-nums text-text-secondary">
                    peak {peak.toLocaleString()}
                  </td>
                  <td className="whitespace-nowrap py-1.5 text-right font-mono tabular-nums">
                    {onName && open ? (
                      <button
                        type="button"
                        data-drill=""
                        onClick={(e) => {
                          e.stopPropagation();
                          open();
                        }}
                        title={`Open ${total.toLocaleString()} events in Logs`}
                        className={DRILL}
                      >
                        {total.toLocaleString()}
                      </button>
                    ) : (
                      total.toLocaleString()
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </figure>
  );
}

interface TopProps {
  title: string;
  columns: string[];
  rows: SectionRow[];
  cells: (r: SectionRow) => ReactNode[];
  empty: string;
  /** Column widths (Tailwind classes, "" for the rest of the row); the column left without
   * one gets the free space. Fixed by default; with `fit`, the table lays out by content,
   * so a "w-px" column takes exactly its content's width and is never cut. */
  widths?: string[];
  fit?: boolean;
}

export function Top({ title, columns, rows, cells, empty, widths, fit = false }: TopProps) {
  return (
    <div className="min-w-0">
      <PanelTitle className="mb-2">{title}</PanelTitle>
      {rows.length === 0 ? (
        <p className="text-sm text-text-secondary">{empty}</p>
      ) : (
        // A fixed layout never scrolls, so a focused cut value can show itself whole. A table
        // that fits its content scrolls sideways only on a phone-width card, where its
        // uncut columns and the cut column's minimum may not fit (D257).
        <div className={widths ? (fit ? "max-md:overflow-x-auto" : undefined) : "overflow-x-auto"}>
          <table
            aria-label={title}
            className={cn("w-full text-sm", widths && !fit && "table-fixed")}
          >
            {widths ? (
              <colgroup>
                {widths.map((w, i) => (
                  <col key={i} className={w || undefined} />
                ))}
              </colgroup>
            ) : null}
            <thead>
              <tr className="border-b border-border text-left text-text-secondary">
                {columns.map((c, i) => (
                  <th
                    key={c}
                    className={cn("py-1 pr-3", i === columns.length - 1 && "pr-0 text-right")}
                  >
                    {c}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr
                  key={`${r.kind}:${r.label}:${r.detail}`}
                  data-row={r.label}
                  className="border-b border-border last:border-b-0"
                >
                  {cells(r).map((c, i, all) => (
                    <td
                      key={i}
                      className={cn(
                        // A column that fits its content is never cut; the others are. A cut
                        // value clips itself, and its focus note may leave the cell.
                        fit && widths?.[i] === "w-px"
                          ? "whitespace-nowrap py-1.5 pr-3"
                          : cn(
                              // In a fitted table the cut column keeps its value's minimum
                              // width; `max-w-0` would let the table take it all away.
                              !fit && "max-w-0",
                              "truncate py-1.5 pr-3 has-[[data-truncate]]:overflow-visible",
                            ),
                        i === all.length - 1 && "pr-0 text-right font-mono tabular-nums",
                      )}
                    >
                      {c}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function Identity({ s }: { s: DashboardSections }) {
  const about = useSignInAbout();
  const id = s.identity;
  if (!id) return <Empty title="Identity">{EMPTY.identity}</Empty>;
  const kpis = [
    <Kpi
      key="f"
      label="Failed sign-ins"
      kpi={id.failed}
      noun="failed sign-ins"
      about={about}
      extra={notCountedExtra(id.failed.extra, id.failed_other)}
    />,
    <Kpi
      key="o"
      label="Sign-ins outside approved countries"
      kpi={id.outside}
      about={COUNTED.outside}
      context={id.outside ? "Successful sign-ins, by GeoIP of the address" : undefined}
      empty={<SetCountries />}
    />,
    <Kpi
      key="i"
      label="Risky mail rules"
      kpi={id.inbox_rules}
      about={COUNTED.mailRules}
      noun="rules"
      context="Hiding, deleting, or forwarding outside the domain"
      extra={
        id.inbox_rules.extra != null
          ? {
              text: `${id.inbox_rules.extra.toLocaleString()} organizing`,
              label: "Organizing mail rules",
              noun: "rules",
            }
          : undefined
      }
    />,
    <Kpi
      key="c"
      label="App consents"
      kpi={id.consents}
      about={COUNTED.consents}
      noun="consents"
      extra={
        id.consents.extra
          ? {
              text: `${id.consents.extra.toLocaleString()} blocked`,
              label: "Blocked app consents",
              noun: "blocked consents",
            }
          : undefined
      }
    />,
    <Kpi
      key="r"
      label="Admin role grants"
      kpi={id.role_grants}
      noun="changes"
      about={COUNTED.roleGrants}
    />,
    <Kpi
      key="a"
      label="Conditional Access edits"
      kpi={id.ca_edits}
      noun="changes"
      about={COUNTED.caEdits}
    />,
  ];
  return (
    <Section
      title="Identity"
      s={s}
      from="Microsoft 365"
      window={s.window}
      history={id.history}
      action={<CardAction onClick={() => navigate("m365", "sign-ins")}>View all</CardAction>}
      kpis={kpis}
      count={kpis.length}
      chart={<FailedTrend s={s} />}
      table={
        <Top
          title="Top failing users"
          columns={["User", "Failed"]}
          rows={id.top_failing}
          cells={(r) => [
            <EntityLink key="u" kind="user" value={r.label} className="font-mono" />,
            r.count.toLocaleString(),
          ]}
          empty="No failed sign-ins in this window."
        />
      }
    />
  );
}

/** Attacks and access asks for company egress while none is listed; the skeleton draws it
 * too, from the Overview, so the KPI row does not move down when the answer comes. */
function EgressNote() {
  const { isAdmin } = useViewer();
  return (
    <span className="text-text-secondary">
      Company egress addresses are not listed, so office addresses count as external.{" "}
      {isAdmin ? (
        <button
          type="button"
          onClick={() => navigate("enrichment")}
          className="text-accent-text hover:underline"
        >
          Add internal networks
        </button>
      ) : null}
    </span>
  );
}

function Attacks({ s }: { s: DashboardSections }) {
  const a = s.attacks;
  if (!a) return <Empty title="Attacks and access">{EMPTY.attacks}</Empty>;
  const kpis = [
    <Kpi
      key="f"
      label="External sign-in failures"
      kpi={a.failures}
      about={COUNTED.externalFailures}
      context="SSH, Windows, VPN, and other logins"
    />,
    <Kpi
      key="a"
      label="Attacking addresses"
      kpi={a.addresses}
      noun="addresses"
      about={COUNTED.attackingAddresses}
    />,
    <Kpi
      key="c"
      label="Countries"
      kpi={a.countries}
      noun="countries"
      empty="Needs a GeoIP file"
      about={COUNTED.countries}
    />,
    <Kpi
      key="v"
      label="VPN logins outside approved countries"
      kpi={a.vpn_outside}
      about={COUNTED.vpnOutside}
      empty={a.has_vpn ? <SetCountries /> : "No VPN logs"}
    />,
  ];
  return (
    <Section
      title="Attacks and access"
      s={s}
      window={s.window}
      history={a.history}
      action={<ViewRows sql={a.failures?.drill} label="External sign-in failures" />}
      note={!s.has_public ? <EgressNote /> : undefined}
      kpis={kpis}
      count={kpis.length}
      chart={
        <Multiples
          title="Failures by host"
          series={a.by_host}
          buckets={s.buckets}
          window={s.window}
          mono
          empty="No failures from external addresses in this window."
        />
      }
      table={<TopSources s={s} rows={a.top_sources} />}
    />
  );
}

/** View all for a section whose list is a search: the section's own drill, opened in Logs
 * over the page window (ADR-0039), as its numbers are. Nothing when the server sent none. */
function ViewRows({ sql, label }: { sql: string | null | undefined; label: string }) {
  const open = useDrill()(sql, label);
  return open ? <CardAction onClick={open}>View all</CardAction> : null;
}

// Why an address has no country (app.search.dashboard.unplaced).
const NOT_IN_GEOIP = "Not in GeoIP file";
const UNPLACED = new Set(["Not an address", "Not a public address", NOT_IN_GEOIP, "No GeoIP file"]);

/** Top sources by country and network. Addresses with no country say why, and when the
 * GeoIP file does not list them, admins are offered the update (owner 2026-10-30). */
function TopSources({ s, rows }: { s: DashboardSections; rows: SectionRow[] }) {
  const { isAdmin } = useViewer();
  const drill = useDrill();
  const missing = rows.find((r) => r.label === NOT_IN_GEOIP);
  const fileDate = s.geoip_date
    ? new Date(s.geoip_date).toLocaleDateString("en-US", {
        month: "short",
        day: "numeric",
        year: "numeric",
        timeZone: "UTC",
      })
    : null;
  return (
    <div className="min-w-0">
      <Top
        title="Top sources"
        columns={["Country", "Network", "Addresses", "Failures"]}
        // Country and the numbers take their content's width and are never cut; the
        // network gets what is left and is the column that is cut (D257).
        widths={["w-px", "", "w-px", "w-px"]}
        fit
        rows={rows}
        cells={(r) => {
          const [network = "", addresses = ""] = r.detail.split("|");
          const why = UNPLACED.has(r.label);
          const open = drill(r.drill, `Top sources > ${r.label}${network ? `, ${network}` : ""}`);
          const place = why ? (
            <span
              key="c"
              className="text-text-secondary"
              title={
                r.label === NOT_IN_GEOIP && fileDate
                  ? `Public addresses the GeoIP file (installed ${fileDate}) does not list`
                  : r.label
              }
            >
              {r.label}
            </span>
          ) : (
            r.label
          );
          return [
            open ? (
              <button
                key="c"
                type="button"
                data-drill=""
                onClick={open}
                title={`Open ${r.count.toLocaleString()} events in Logs`}
                className={cn(DRILL, "max-w-full truncate text-left")}
              >
                {place}
              </button>
            ) : (
              place
            ),
            network ? (
              // Never narrower than 96px: the column the table cuts, not one it drops.
              <Truncate key="n" value={network} kind="name" className="min-w-24 font-mono" />
            ) : (
              <span key="n" className="font-mono">
                {why ? "" : "Unknown"}
              </span>
            ),
            <span key="a" className="font-mono tabular-nums">
              {addresses}
            </span>,
            r.count.toLocaleString(),
          ];
        }}
        empty="No external failures in this window."
      />
      {missing ? (
        <p role="note" className="mt-2 text-sm text-text-secondary">
          {Number(missing.detail.split("|")[1] ?? 0).toLocaleString()} addresses are not in the
          GeoIP file{fileDate ? ` (installed ${fileDate})` : ""}.{" "}
          {isAdmin ? (
            <button
              type="button"
              onClick={() => navigate("enrichment")}
              className="text-accent-text hover:underline"
            >
              Update GeoIP
            </button>
          ) : (
            "An admin can update it in Settings > Enrichment."
          )}
        </p>
      ) : null}
    </div>
  );
}

/** Detections with no rule enabled: someone who can enable one is offered Enable rules.
 * The Overview says so before the section's answer, so the page draws this at its own
 * height from the first paint (fix list 2026-11-16 item 27). */
function NoRules() {
  const { isAdmin } = useViewer();
  return (
    <Card title="Detections">
      <EmptyState
        kind="not-set-up"
        title={EMPTY.detections}
        action={isAdmin ? { label: "Enable rules", onClick: () => navigate("rules") } : undefined}
      />
    </Card>
  );
}

interface LowerBoundsProps {
  /** The rules a run of which kept only part of its matches, in this window and before. */
  now: string[];
  before: string[];
  /** "the previous 7 days" */
  previous: string;
  /** "stopped at 1,000 matches" */
  stopped: string;
}

/** The card's counts are lower bounds: a run of each rule named kept only part of its
 * matches (ADR-0058 question 17), in this window or in the one the changes compare
 * against. "At least" in the header, which window and rules on hover. */
function LowerBounds({ now, before, previous, stopped }: LowerBoundsProps) {
  const part = (rules: string[]) =>
    `${rules.length} ${rules.length === 1 ? "rule" : "rules"} ${stopped}: ${rules.join(", ")}.`;
  const sentence = [
    now.length ? `In this window, ${part(now)} Counts on this card are lower bounds.` : "",
    before.length
      ? `In ${previous}, ${part(before)} The changes compare against lower bounds.`
      : "",
  ]
    .filter(Boolean)
    .join(" ");
  return (
    <span
      data-lower-bounds=""
      title={sentence}
      className="whitespace-nowrap rounded-badge border border-warn px-1.5 py-px text-xs text-warn"
    >
      At least<span className="sr-only">: {sentence}</span>
    </span>
  );
}

/** Detections (DESIGN.md 6.3, ADR-0052): matched events, the rules that matched, and the
 * hosts and people involved. When the system paused detection (D236) the header says so and
 * a zero reads "Not running". With no rule enabled an administrator is offered Enable rules. */
function Detections({ s }: { s: DashboardSections }) {
  const d = s.detections;
  // The Overview the page already has (Needs you reads the same answer).
  const overview = useQuery({ queryKey: ["overview"], queryFn: api.overview, staleTime: 60_000 });
  // Only rule schedules feed this section; a paused saved-search schedule does not blind it.
  const stopped = (overview.data?.paused ?? []).filter((p) => p.kind === "rule" && !p.by_person);
  const blind = stopped.length > 0;
  if (!d) return <NoRules />;
  // One source for the 1,000: the tag's hover and the chart's rows say the same words.
  const cutNote = `stopped at ${d.kept_per_run.toLocaleString()} matches`;
  const kpis = [
    <Kpi
      key="m"
      label="Matched events"
      notRunning={blind}
      kpi={d.matches}
      noun="matched events"
      about={COUNTED.ruleMatches}
      context={
        d.matches.extra !== null && d.matches.extra !== undefined
          ? `${d.matches.extra.toLocaleString()} rule ${d.matches.extra === 1 ? "match" : "matches"}`
          : undefined
      }
    />,
    <Kpi
      key="r"
      label="Rules that matched"
      notRunning={blind}
      kpi={d.rules_matched}
      about={COUNTED.rulesMatched}
      noun="matches"
      context={
        d.rules_matched.extra !== null ? (
          <button
            type="button"
            data-drill=""
            onClick={() => navigate("rules")}
            title="Open the rules"
            className={DRILL}
          >
            of {d.rules_matched.extra.toLocaleString()} enabled
          </button>
        ) : undefined
      }
    />,
    <Kpi
      key="h"
      label="Hosts involved"
      notRunning={blind}
      kpi={d.hosts}
      noun="hosts"
      about={COUNTED.hostsInvolved}
    />,
    <Kpi
      key="u"
      label="People involved"
      notRunning={blind}
      kpi={d.users}
      noun="people"
      about={COUNTED.usersInvolved}
    />,
  ];
  return (
    <Section
      title="Detections"
      s={s}
      window={s.window}
      history={d.history}
      action={<CardAction onClick={() => navigate("rules")}>View all</CardAction>}
      note={
        blind ? (
          <StateNotice blind>
            Detection is not running for {stopped.length}{" "}
            {stopped.length === 1 ? "schedule" : "schedules"}:{" "}
            {stopped.map((p) => p.name).join(", ")}.
          </StateNotice>
        ) : undefined
      }
      badge={
        d.capped.length || d.capped_before.length ? (
          <LowerBounds
            now={d.capped}
            before={d.capped_before}
            previous={previousPhrase(s.window)}
            stopped={cutNote}
          />
        ) : undefined
      }
      kpis={kpis}
      count={kpis.length}
      chart={
        <Multiples
          title="Matches by rule"
          series={d.by_rule}
          buckets={s.buckets}
          window={s.window}
          empty={blind ? "Not running." : "No rule matched in this window."}
          // A rule's name opens Alerts > Rules filtered by that name; its total opens the events.
          onName={(rule) => navigate("rules", `rule=${encodeURIComponent(rule)}`)}
          cut={{ rules: d.capped, note: cutNote }}
        />
      }
      table={
        <Top
          title="Hosts and people involved"
          columns={["Kind", "Name", "Rules", "Last match", "Matches"]}
          // Kind and the numbers take their content's width; the name is the column cut.
          widths={["w-px", "", "w-px", "w-px", "w-px"]}
          fit
          rows={d.involved}
          cells={(r) => [
            <span key="k" className="text-text-muted">
              {r.kind === "host" ? "Host" : "Person"}
            </span>,
            <EntityLink
              key="v"
              kind={r.kind === "host" ? "host" : "user"}
              value={r.label}
              className="font-mono"
            />,
            <span key="r" className="font-mono tabular-nums">
              {r.rules ?? ""}
            </span>,
            <When key="l" iso={r.last} />,
            r.count.toLocaleString(),
          ]}
          empty={blind ? "Not running." : "No hosts or people in this window's matches."}
        />
      }
    />
  );
}

type Part = DashboardPart;
const PART_NAME: Record<Part, string> = {
  identity: "Identity",
  attacks: "Attacks and access",
  detections: "Detections",
};

/** Each section's box on a first visit, from 1024 px, by window: the taller of its loaded
 * heights on the synthetic demo and the synthetic 30-day lake at 1280 and 1440 px, so a
 * first visit never moves. Later visits take the height it had loaded last time (`Slot`). */
const FALLBACK: Record<Part, Record<PageWindow, number>> = {
  // Risky mail rules' context line takes three lines at 1280 and 1440 px, shown in full.
  identity: { "24h": 429, "7d": 429, "30d": 429 },
  attacks: { "24h": 419, "7d": 419, "30d": 419 },
  detections: { "24h": 211, "7d": 403, "30d": 403 },
};

/** The labels of each section's KPI cards, drawn while its answer is on the way. */
/** Each section's KPI cards while its answer is on the way: label and (i), so the labels
 * wrap as they will loaded and the values start where they will. */
const TILES: Record<Part, [string, string | null][]> = {
  identity: [
    ["Failed sign-ins", null],
    ["Sign-ins outside approved countries", COUNTED.outside],
    ["Risky mail rules", COUNTED.mailRules],
    ["App consents", COUNTED.consents],
    ["Admin role grants", COUNTED.roleGrants],
    ["Conditional Access edits", COUNTED.caEdits],
  ],
  attacks: [
    ["External sign-in failures", COUNTED.externalFailures],
    ["Attacking addresses", COUNTED.attackingAddresses],
    ["Countries", COUNTED.countries],
    ["VPN logins outside approved countries", COUNTED.vpnOutside],
  ],
  detections: [
    ["Matched events", COUNTED.ruleMatches],
    ["Rules that matched", COUNTED.rulesMatched],
    ["Hosts involved", COUNTED.hostsInvolved],
    ["People involved", COUNTED.usersInvolved],
  ],
};

/** A section while its answer is on the way: its card, title, the header parts that do not
 * depend on the answer, the egress note when the Overview says it will be there, and its KPI
 * cards in their final places, then the chart and table area as one block. */
function PartSkeleton({ part, egress }: { part: Part; egress: boolean }) {
  const tiles = TILES[part];
  const signIns = useSignInAbout();
  return (
    <Card
      title={PART_NAME[part]}
      note={part === "identity" ? "from Microsoft 365." : undefined}
      action={
        part === "identity" ? (
          <CardAction onClick={() => navigate("m365", "sign-ins")}>View all</CardAction>
        ) : part === "detections" ? (
          <CardAction onClick={() => navigate("rules")}>View all</CardAction>
        ) : undefined
      }
      // The chart area fills what the box leaves, so nothing is cut at its foot.
      className="overflow-hidden [&>div:last-child]:flex [&>div:last-child]:flex-col"
    >
      {part === "attacks" && !egress ? (
        <div className="border-b border-border px-3 py-1.5 text-sm">
          <EgressNote />
        </div>
      ) : null}
      <div
        className={cn(
          "grid gap-px bg-border",
          tiles.length === 4
            ? "grid-cols-2 lg:grid-cols-4"
            : "grid-cols-2 lg:grid-cols-[repeat(auto-fit,minmax(150px,1fr))]",
        )}
      >
        {tiles.map(([t, about]) => (
          <KpiTile key={t} label={t} value="" about={about ?? signIns} loading />
        ))}
      </div>
      <div className="min-h-0 flex-1 border-t border-border p-3">
        <Skeleton label={PART_NAME[part]} block="h-full" className="h-full" />
      </div>
    </Card>
  );
}

const EMPTY: Record<Part, string> = {
  identity: "No Microsoft 365 sign-ins in this window.",
  attacks: "No sign-in failures from external addresses in this window.",
  detections: "No rules are enabled.",
};

/** A section whose answer has nothing to show: its message centered on a muted body, in
 * the box it had while loading, so it reads as a state, not a gap. */
export function Empty({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card
      title={title}
      className="[&>div:last-child]:flex [&>div:last-child]:items-center [&>div:last-child]:justify-center [&>div:last-child]:bg-empty-fill"
    >
      <div data-empty="good-zero" className="px-3 py-3 text-sm text-text-secondary">
        {children}
      </div>
    </Card>
  );
}

/** Attacks and access when every source it counts went quiet before the window before: its
 * compact empty card from the first paint. Its answer still loads; should it have
 * something after all (a sign-in to this server from outside), the section shows it. */
function QuietAttacks({ window }: { window: PageWindow }) {
  const q = useQuery({
    queryKey: ["dashboard-sections", window, "attacks"],
    queryFn: () => api.dashboardSections(window, "attacks"),
    refetchInterval: 300_000,
  });
  return q.data?.attacks ? (
    <Attacks s={q.data} />
  ) : (
    <Empty title={PART_NAME.attacks}>{EMPTY.attacks}</Empty>
  );
}

/** One section, loaded on its own so a slow one holds up only itself, in its `Slot`. */
function Part({ window, part, egress }: { window: PageWindow; part: Part; egress: boolean }) {
  const q = useQuery({
    queryKey: ["dashboard-sections", window, part],
    queryFn: () => api.dashboardSections(window, part),
    refetchInterval: 300_000,
  });
  const s = q.data;
  return (
    <Slot name={`${part}:${window}`} fallback={FALLBACK[part][window]} loaded={Boolean(s)}>
      {s ? (
        part === "identity" ? (
          <Identity s={s} />
        ) : part === "attacks" ? (
          <Attacks s={s} />
        ) : (
          <Detections s={s} />
        )
      ) : q.isError ? (
        <section
          aria-label={PART_NAME[part]}
          className="rounded-card border border-border bg-surface"
        >
          <InlineError
            what={PART_NAME[part]}
            error={q.error}
            onRetry={() => void q.refetch()}
            retrying={q.isFetching}
          />
        </section>
      ) : (
        <PartSkeleton part={part} egress={egress} />
      )}
    </Slot>
  );
}

/** Identity, Attacks and access, and Detections (ADR-0038 edit 10), each shown only when
 * the viewer has its source (`shape`, known before any number), each loading on its own. */
export function Sections({
  window,
  shape,
  empty,
  egress,
}: {
  window: PageWindow;
  shape: DashboardShape;
  /** What the quick reads already say is empty (`knownEmpty`): drawn at its own height. */
  empty: { detections: boolean; attacks: boolean };
  /** A company egress is listed (the Overview's `egress_listed`). */
  egress: boolean;
}) {
  // The parts in DASHBOARD_PARTS the viewer has; the page declares all of them to the audit
  // log, which may list more than was asked for, never less.
  const { isAdmin } = useViewer();
  const has: Record<Part, boolean> = {
    identity: shape.m365,
    attacks: shape.other,
    detections: shape.any,
  };
  return (
    <>
      {DASHBOARD_PARTS.filter((part) => has[part]).map((part) => (
        <ErrorBoundary key={part} label={PART_NAME[part]}>
          {part === "detections" && empty.detections ? (
            // Only someone who can enable a rule is told (as before item 27): a section
            // that offers nothing to do is not drawn for the others.
            isAdmin ? (
              <NoRules />
            ) : null
          ) : part === "attacks" && empty.attacks ? (
            <QuietAttacks window={window} />
          ) : (
            <Part window={window} part={part} egress={egress} />
          )}
        </ErrorBoundary>
      ))}
    </>
  );
}

export { About };
