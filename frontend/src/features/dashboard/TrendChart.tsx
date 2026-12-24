import { PanelTitle } from "@/components/PanelTitle";
import { useId, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { cn } from "@/lib/cn";

/** One layer of a trend. `color` is a token name from tokens.css ("warn", "local-tx"). */
export interface TrendSeries {
  key: string;
  label: string;
  values: number[];
  color: string;
}

interface TrendChartProps {
  title: ReactNode;
  note?: ReactNode;
  /** Parts of one total when `stacked`: each is its own line and the hover adds them up. */
  series: TrendSeries[];
  stacked?: boolean;
  /** The same points one window earlier: a dashed line. `label` says what it is ("Same
   * hour last week"), `pointLabel` the time of the point compared ("Oct 26, 8 PM"). */
  previous?: { label: string; values: number[]; pointLabel?: (i: number) => string };
  /** Hover text for a point ("Oct 24, 3 PM") and the axis text ("Oct 24"). */
  pointLabel: (i: number) => string;
  axisLabel: (i: number) => string;
  /** Points after this index have no data yet: hatched, no line drawn. */
  lastWithData?: number;
  /** Points before this index are before the data starts: hatched, no line drawn, so a
   * source that began mid-window is not drawn as zeros (owner, 2026-10-31). */
  firstWithData?: number;
  /** The last point is still filling (today, this hour): its segment is dashed and its
   * label says so ("so far"). */
  partial?: string;
  /** What the chart counts, for screen readers ("failed sign-ins per hour"). */
  summary: string;
  legend?: ReactNode;
  height?: number;
  /** Opens a point's rows (ADR-0039): click, or Enter on the focused point. */
  onOpen?: (i: number) => void;
  /** The title and note are drawn by the card around the chart: no caption here. */
  bare?: boolean;
  /** Extra lines for a point's tooltip ("Top user: erin@example.com (12)"). */
  details?: (i: number) => { label: string; value: string }[];
  /** Counts per day as bars side by side, one group per point (owner, 2026-11-16): a
   * count has no value between two days, so no line is drawn. `previous` is not drawn. */
  bars?: boolean;
  /** Counts drawn as a dot on each point above zero, along the bottom of the plot on the
   * same x scale as the lines, never a line (the Monthly report's Flagged). In the tooltip. */
  marks?: TrendSeries;
}

/** The first point whose bucket holds `since` (when data starts), or undefined when the
 * data covers every point. `points` are bucket starts, oldest first. */
export function startIndex(points: string[], since: string | null | undefined): number | undefined {
  if (!since || !points.length) return undefined;
  const t = new Date(since).getTime();
  if (t <= new Date(points[0] ?? "").getTime()) return undefined;
  const i = points.findIndex((_, k) => new Date(points[k + 1] ?? "9999").getTime() > t);
  return i > 0 ? i : undefined;
}

/** Whether the last point is drawn as still filling (a dashed segment, an outlined bar):
 * only with `partial`, data up to the last point, and more than one point with data. A
 * legend that names it asks the same question. */
export function stillFilling(
  n: number,
  partial: string | undefined,
  lastWithData?: number,
  firstWithData?: number,
): boolean {
  const last = Math.min(n - 1, lastWithData ?? n - 1);
  const begin = Math.max(0, Math.min(last, firstWithData ?? 0));
  return Boolean(partial) && last === n - 1 && last > begin;
}

/** The stretch with no data: the chart's hatched area and its legend swatch. */
const HATCH = "repeating-linear-gradient(135deg, var(--border) 0 1px, transparent 1px 6px)";

const W = 1000; // viewBox width; the plot stretches to its box, strokes do not scale

/** Round a chart's top up to 1, 2, or 5 times a power of ten, so ticks read easily. */
export function niceTop(n: number): number {
  const p = 10 ** Math.floor(Math.log10(Math.max(1, n)));
  return ([1, 2, 5, 10].find((m) => m * p >= n) ?? 10) * p;
}

/** Monotone tangents (Fritsch and Carlson) per point, in value per step: the curve never
 * overshoots its points, so a count never dips below zero between two hours. */
function tangents(y: number[]): number[] {
  const n = y.length;
  const m = new Array<number>(n).fill(0);
  if (n < 2) return m;
  const d = y.slice(1).map((v, i) => v - (y[i] ?? 0));
  m[0] = d[0] ?? 0;
  m[n - 1] = d[n - 2] ?? 0;
  for (let i = 1; i < n - 1; i++) {
    const a = d[i - 1] ?? 0;
    const b = d[i] ?? 0;
    m[i] = a * b <= 0 ? 0 : (a + b) / 2;
  }
  for (let i = 0; i < n - 1; i++) {
    const di = d[i] ?? 0;
    if (di === 0) {
      m[i] = 0;
      m[i + 1] = 0;
      continue;
    }
    const a = (m[i] ?? 0) / di;
    const b = (m[i + 1] ?? 0) / di;
    const s = a * a + b * b;
    if (s > 9) {
      const t = 3 / Math.sqrt(s);
      m[i] = t * a * di;
      m[i + 1] = t * b * di;
    }
  }
  return m;
}

/** Cubic segments through the points, forward or backward, without the opening move. */
function segments(
  xs: number[],
  v: number[],
  m: number[],
  y: (n: number) => number,
  backward = false,
): string {
  const out: string[] = [];
  const idx = xs.map((_, i) => i);
  if (backward) idx.reverse();
  for (let k = 0; k < idx.length - 1; k++) {
    const i = idx[k] as number;
    const j = idx[k + 1] as number;
    const dx = ((xs[j] as number) - (xs[i] as number)) / 3;
    const step = j > i ? 1 : -1;
    out.push(
      `C${(xs[i] as number) + dx},${y((v[i] as number) + (step * (m[i] as number)) / 3)} ` +
        `${(xs[j] as number) - dx},${y((v[j] as number) - (step * (m[j] as number)) / 3)} ` +
        `${xs[j]},${y(v[j] as number)}`,
    );
  }
  return out.join(" ");
}

/** A short area chart for the Dashboard (owner 2026-10-30): at most 160 px tall, smooth
 * monotone curves, values on hover or with the arrow keys, an optional stack, and the
 * window before as a faint dashed line; or, with `bars`, grouped bars per point. */
export function TrendChart({
  title,
  note,
  series,
  stacked = false,
  previous,
  pointLabel,
  axisLabel,
  lastWithData,
  firstWithData,
  partial,
  summary,
  legend,
  height = 140,
  onOpen,
  details,
  bare = false,
  bars = false,
  marks,
}: TrendChartProps) {
  const n = Math.max(0, ...series.map((s) => s.values.length));
  const last = Math.min(n - 1, lastWithData ?? n - 1);
  const begin = Math.max(0, Math.min(last, firstWithData ?? 0));
  const open = stillFilling(n, partial, lastWithData, firstWithData);
  const label = (i: number) => `${pointLabel(i)}${open && i === n - 1 ? ` (${partial})` : ""}`;
  const [at, setAt] = useState<number | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const tipId = useId();
  const h = Math.min(160, height);

  // Lines only, no area fill (DESIGN.md 4): the parts of a stack are separate lines, each at
  // its own value, with the legend naming them; the tooltip still gives their total.
  const layers = series.map((s) => s.values.slice(begin, last + 1));
  const layerM = layers.map(tangents);
  const prev = previous?.values.slice(0, n) ?? [];
  const top = niceTop(Math.max(2, ...layers.flatMap((l) => l), ...(prev.length ? prev : [0])));
  const x = (i: number) => (n <= 1 ? W / 2 : (i / (n - 1)) * W);
  const y = (v: number) => h - (Math.max(0, v) / top) * h;
  const xs = Array.from({ length: last - begin + 1 }, (_, i) => x(begin + i));
  const has = (i: number) => i >= begin && i <= last;
  // Bars sit in the middle of their slot; line points run edge to edge.
  const pct = (i: number) =>
    bars ? ((i + 0.5) / Math.max(1, n)) * 100 : n <= 1 ? 50 : (i / (n - 1)) * 100;
  const edge = (i: number) => (bars ? (i / Math.max(1, n)) * 100 : pct(i));

  const indexAt = (clientX: number): number | null => {
    const r = box.current?.getBoundingClientRect();
    if (!r || r.width === 0 || n === 0) return null;
    const f = (clientX - r.left) / r.width;
    const i = bars ? Math.floor(f * n) : Math.round(f * (n - 1));
    return Math.max(0, Math.min(n - 1, i));
  };
  const pick = (clientX: number) => {
    const i = indexAt(clientX);
    if (i !== null) setAt(i);
  };
  const onKey = (e: KeyboardEvent) => {
    const go = (i: number) => {
      e.preventDefault();
      setAt(Math.max(0, Math.min(n - 1, i)));
    };
    if (e.key === "ArrowLeft") go((at ?? n) - 1);
    else if (e.key === "ArrowRight") go((at ?? -1) + 1);
    else if (e.key === "Home") go(0);
    else if (e.key === "End") go(n - 1);
    else if (e.key === "Escape") setAt(null);
    else if (e.key === "Enter" && onOpen && at !== null && has(at)) {
      e.preventDefault();
      onOpen(at);
    }
  };

  const rows =
    at === null
      ? []
      : !has(at)
        ? [
            {
              key: "none",
              label: at < begin ? "Before the data starts" : "No data yet",
              value: null as number | null,
              color: "",
            },
          ]
        : [
            ...(marks ? [marks] : []).map((s) => ({
              key: s.key,
              label: s.label,
              value: s.values[at] ?? 0,
              color: s.color,
            })),
            ...[...series].reverse().map((s) => ({
              key: s.key,
              label: s.label,
              value: s.values[at] ?? 0,
              color: s.color,
            })),
          ];
  const total = at !== null && has(at) ? series.reduce((a, s) => a + (s.values[at] ?? 0), 0) : 0;
  const prevName = (i: number) =>
    previous?.pointLabel
      ? `${previous.label} (${previous.pointLabel(i)})`
      : (previous?.label ?? "");
  const tipText =
    at === null
      ? ""
      : `${label(at)}: ${rows.map((r) => (r.value === null ? r.label : `${r.label} ${r.value.toLocaleString()}`)).join(", ")}${
          stacked && has(at) ? `, total ${total.toLocaleString()}` : ""
        }${previous && prev[at] !== undefined ? `, ${prevName(at)} ${prev[at].toLocaleString()}` : ""}${
          details
            ? details(at)
                .map((d) => `, ${d.label} ${d.value}`)
                .join("")
            : ""
        }`;
  const mid = Math.floor((n - 1) / 2);

  return (
    <figure className="min-w-0">
      {bare ? null : (
        <figcaption className="mb-1 flex flex-wrap items-baseline gap-x-2">
          <PanelTitle as="span">{title}</PanelTitle>
          {note ? <span className="text-sm text-text-muted">{note}</span> : null}
        </figcaption>
      )}
      {legend ? <div className="mb-1.5">{legend}</div> : null}
      <div className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-2">
        <div
          aria-hidden="true"
          className="flex flex-col justify-between text-right font-mono text-xs tabular-nums text-text-muted"
          style={{ height: h }}
        >
          <span className="-mt-1.5">{top.toLocaleString()}</span>
          <span>{(top / 2).toLocaleString()}</span>
          <span className="-mb-1.5">0</span>
        </div>
        <div
          ref={box}
          role="img"
          tabIndex={0}
          aria-label={`${summary}. Use the arrow keys for values${onOpen ? ", Enter to open a point in Logs" : ""}.`}
          data-drill={onOpen ? "" : undefined}
          onClick={(e) => {
            if (!onOpen) return;
            pick(e.clientX);
            const i = indexAt(e.clientX);
            if (i !== null && has(i)) onOpen(i);
          }}
          aria-describedby={at !== null ? tipId : undefined}
          onPointerMove={(e) => pick(e.clientX)}
          onPointerLeave={() => setAt(null)}
          onBlur={() => setAt(null)}
          onKeyDown={onKey}
          className={cn(
            "relative border-b border-l border-border outline-none focus-visible:ring-1 focus-visible:ring-focus-ring",
            onOpen && "cursor-pointer",
          )}
          style={{ height: h }}
        >
          <div
            aria-hidden="true"
            className="absolute inset-x-0 top-1/2 border-t border-dashed border-border"
          />
          {begin > 0 ? (
            <div
              aria-hidden="true"
              className="absolute inset-y-0 left-0"
              style={{
                width: `${edge(begin)}%`,
                backgroundImage: HATCH,
              }}
            />
          ) : null}
          {last < n - 1 ? (
            <div
              aria-hidden="true"
              className="absolute inset-y-0 right-0"
              style={{
                left: `${edge(bars ? last + 1 : last)}%`,
                backgroundImage: HATCH,
              }}
            />
          ) : null}
          {bars ? (
            <div aria-hidden="true" className="absolute inset-0 flex">
              {Array.from({ length: n }, (_, i) => (
                <div
                  key={i}
                  className={cn(
                    "flex h-full flex-1 items-end justify-center gap-px px-0.5",
                    at === i && "bg-row-selected",
                  )}
                >
                  {has(i)
                    ? series.map((s) => {
                        const v = Math.max(0, s.values[i] ?? 0);
                        // Today, still filling: an outline, as the line's dashed last part.
                        const soFar = open && i === n - 1;
                        return (
                          <span
                            key={s.key}
                            data-bar={s.key}
                            data-value={v}
                            className="w-full max-w-[10px]"
                            style={{
                              height: `${(v / top) * 100}%`,
                              background: soFar ? "transparent" : `var(--${s.color})`,
                              border: soFar && v > 0 ? `1px dashed var(--${s.color})` : undefined,
                            }}
                          />
                        );
                      })
                    : null}
                </div>
              ))}
            </div>
          ) : (
            <svg
              aria-hidden="true"
              viewBox={`0 0 ${W} ${h}`}
              preserveAspectRatio="none"
              className="absolute inset-0 h-full w-full overflow-visible"
            >
              {prev.length > 1 ? (
                <path
                  d={`M${x(0)},${y(prev[0] ?? 0)} ${segments(
                    prev.map((_, i) => x(i)),
                    prev,
                    tangents(prev),
                    y,
                  )}`}
                  fill="none"
                  stroke="var(--text-muted)"
                  strokeWidth={1.5}
                  strokeDasharray="5 3"
                  vectorEffect="non-scaling-stroke"
                />
              ) : null}
              {xs.length > 1
                ? layers.map((l, k) => {
                    const s = series[k] as TrendSeries;
                    const m = layerM[k] as number[];
                    const upper = `M${xs[0]},${y(l[0] ?? 0)} ${segments(xs, l, m, y)}`;
                    // A still-filling last point: the line up to the one before is solid,
                    // the last segment dashed.
                    const k1 = xs.length - 1;
                    const solid = open
                      ? `M${xs[0]},${y(l[0] ?? 0)} ${segments(xs.slice(0, k1), l.slice(0, k1), m.slice(0, k1), y)}`
                      : upper;
                    return (
                      <g key={s.key}>
                        <path
                          d={solid}
                          fill="none"
                          stroke={`var(--${s.color})`}
                          strokeWidth={1.5}
                          vectorEffect="non-scaling-stroke"
                        />
                        {open ? (
                          <path
                            d={`M${xs[k1 - 1]},${y(l[k1 - 1] ?? 0)} L${xs[k1]},${y(l[k1] ?? 0)}`}
                            fill="none"
                            stroke={`var(--${s.color})`}
                            strokeWidth={1.5}
                            strokeDasharray="3 3"
                            vectorEffect="non-scaling-stroke"
                          />
                        ) : null}
                      </g>
                    );
                  })
                : null}
            </svg>
          )}
          {marks?.values.map((v, i) =>
            v > 0 && has(i) ? (
              <span
                key={i}
                aria-hidden="true"
                data-mark={marks.key}
                data-point={i}
                className="absolute bottom-1 size-2 -translate-x-1/2 rounded-full"
                style={{ left: `${pct(i)}%`, background: `var(--${marks.color})` }}
              />
            ) : null,
          )}
          {at !== null ? (
            <>
              {bars ? null : (
                <div
                  aria-hidden="true"
                  className="absolute inset-y-0 border-l border-border-strong"
                  style={{ left: `${pct(at)}%` }}
                />
              )}
              {has(at) && !bars
                ? layers.map((l, k) => (
                    <span
                      key={series[k]?.key ?? k}
                      aria-hidden="true"
                      className="absolute size-2 -translate-x-1/2 -translate-y-1/2 rounded-full border border-surface"
                      style={{
                        left: `${pct(at)}%`,
                        top: `${(y(l[at - begin] ?? 0) / h) * 100}%`,
                        background: `var(--${series[k]?.color ?? "text"})`,
                      }}
                    />
                  ))
                : null}
              <div
                id={tipId}
                role="tooltip"
                className={cn(
                  "pointer-events-none absolute top-1 z-10 rounded border border-border-strong bg-surface-head px-2 py-1.5 text-sm shadow",
                  pct(at) > 60 ? "-translate-x-[calc(100%+8px)]" : "translate-x-2",
                )}
                style={{ left: `${pct(at)}%` }}
              >
                <span className="sr-only">{tipText}</span>
                <div aria-hidden="true">
                  <div className="mb-0.5 whitespace-nowrap font-semibold">{label(at)}</div>
                  {rows.map((r) => (
                    <div key={r.key} className="flex items-center gap-2 whitespace-nowrap">
                      {r.color ? (
                        <span
                          className="inline-block size-2 rounded-sm"
                          style={{ background: `var(--${r.color})` }}
                        />
                      ) : null}
                      <span className="text-text-secondary">{r.label}</span>
                      {r.value !== null ? (
                        <span className="ml-auto pl-3 font-mono tabular-nums">
                          {r.value.toLocaleString()}
                        </span>
                      ) : null}
                    </div>
                  ))}
                  {details
                    ? details(at).map((d) => (
                        <div key={d.label} className="flex gap-2 whitespace-nowrap">
                          <span className="text-text-secondary">{d.label}</span>
                          <span className="ml-auto pl-3 font-mono">{d.value}</span>
                        </div>
                      ))
                    : null}
                  {stacked && has(at) ? (
                    <div className="flex gap-2 whitespace-nowrap border-t border-border pt-0.5">
                      <span className="text-text-secondary">Total</span>
                      <span className="ml-auto font-mono tabular-nums">
                        {total.toLocaleString()}
                      </span>
                    </div>
                  ) : null}
                  {onOpen && has(at) ? (
                    <div className="mt-0.5 whitespace-nowrap text-xs text-accent-text">
                      Open{" "}
                      {stacked ? total.toLocaleString() : (rows[0]?.value ?? 0).toLocaleString()}{" "}
                      events in Logs
                    </div>
                  ) : null}
                  {previous && prev[at] !== undefined ? (
                    <div className="flex gap-2 whitespace-nowrap text-text-muted">
                      <span>{prevName(at)}</span>
                      <span className="ml-auto pl-3 font-mono tabular-nums">
                        {prev[at].toLocaleString()}
                      </span>
                    </div>
                  ) : null}
                </div>
              </div>
            </>
          ) : null}
        </div>
        <span />
        <div className="mt-1 flex justify-between font-mono text-xs tabular-nums text-text-muted">
          <span>{n ? axisLabel(0) : ""}</span>
          {n > 2 ? <span>{axisLabel(mid)}</span> : null}
          <span>{n ? axisLabel(n - 1) : ""}</span>
        </div>
      </div>
    </figure>
  );
}

/** A swatch legend: solid for a series, dashed for the window before. */
export function TrendLegend({
  items,
}: {
  /** `outline`: an outlined swatch, for a bar still filling (today, so far). `hatch`: the
   * chart's hatched stretch, for where it has no data. */
  items: {
    label: ReactNode;
    color?: string;
    dashed?: boolean;
    outline?: boolean;
    hatch?: boolean;
  }[];
}) {
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-text-secondary">
      {items.map((it, i) => (
        <li key={i} className="flex items-center gap-1.5">
          {it.dashed ? (
            <span
              aria-hidden="true"
              className="inline-block w-4 border-t-2 border-dashed border-text-muted"
            />
          ) : it.hatch ? (
            <span
              aria-hidden="true"
              className="inline-block size-2.5 rounded-sm border border-border"
              style={{ backgroundImage: HATCH }}
            />
          ) : it.outline ? (
            <span
              aria-hidden="true"
              className="inline-block size-2.5 rounded-sm border border-dashed border-text-secondary"
            />
          ) : (
            <span
              aria-hidden="true"
              className="inline-block size-2.5 rounded-sm"
              style={{ background: `var(--${it.color ?? "text"})` }}
            />
          )}
          {it.label}
        </li>
      ))}
    </ul>
  );
}
