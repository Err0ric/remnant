import { type KeyboardEvent, type MouseEvent, useState } from "react";
import type { AlertItem, LiveSummary } from "@/lib/api";
import { localClock } from "@/lib/localTime";

const HEIGHT = 92;
const TOP = 26; // the heading, and the alert marks under it
const FOOT = 16; // the times
const MINUTE = 60_000;

interface TimeStripProps {
  summary: LiveSummary;
  /** Only the failed and denied ones, as the picture above. */
  badOnly: boolean;
  /** Where the picture is, in the server's time. */
  playhead: number;
  alerts: AlertItem[];
  onPlay: (at: number) => void;
}

/** The last 30 minutes, a bar for each 10 seconds; the lit minute is the one drawn above. A
 * click plays from the start of its bar, so a spike is seen to come; Left and Right move by a
 * bar and Enter plays. */
export function TimeStrip({ summary, badOnly, playhead, alerts, onPlay }: TimeStripProps) {
  // A moment, not a bar: every bar moves on when the strip is read again.
  const [peeked, setPeeked] = useState<number | null>(null);
  const start = Date.parse(summary.start);
  const span = Date.parse(summary.end) - start;
  const { bars, bar_s } = summary;
  const count = (i: number) => (badOnly ? bars[i]![1] : bars[i]![0]);
  const most = Math.max(1, ...bars.map((_, i) => count(i)));
  const room = HEIGHT - TOP - FOOT;
  const tall = (n: number) => (n ? Math.max(1.5, (n / most) * room) : 0);
  const x = (at: number) => `${((at - start) / span) * 100}%`;
  const within = (at: number) => at >= start && at <= start + span;
  // The strip is read every 10 seconds, so the picture runs a little past its end.
  const drawn = playhead - start - span < MINUTE / 2 ? Math.min(playhead, start + span) : playhead;
  const at = (i: number) => start + i * bar_s * 1000;
  const marks: number[] = [];
  for (let t = Math.ceil(start / (5 * MINUTE)) * 5 * MINUTE; t <= start + span; t += 5 * MINUTE)
    marks.push(t);
  const here = Math.min(
    bars.length - 1,
    Math.max(0, Math.floor((playhead - start) / bar_s / 1000)),
  );
  const setPeek = (i: number) => setPeeked(at(i));
  const peek =
    peeked === null
      ? null
      : Math.min(bars.length - 1, Math.max(0, Math.round((peeked - start) / bar_s / 1000)));
  const bar = peek ?? here;
  const says = (i: number) => {
    const [n, bad] = bars[i]!;
    return `${localClock(new Date(at(i)))}, ${n.toLocaleString("en-US")} events in ${bar_s} seconds, ${bad.toLocaleString("en-US")} failed or denied`;
  };
  const under = (e: MouseEvent) => {
    const box = e.currentTarget.getBoundingClientRect();
    const part = box.width ? (e.clientX - box.left) / box.width : 0;
    return Math.min(bars.length - 1, Math.max(0, Math.floor(part * bars.length)));
  };
  const onKey = (e: KeyboardEvent) => {
    if (e.key === "ArrowLeft") setPeek(Math.max(0, bar - 1));
    else if (e.key === "ArrowRight") setPeek(Math.min(bars.length - 1, bar + 1));
    else if (e.key === "Home") setPeek(0);
    else if (e.key === "End") setPeek(bars.length - 1);
    else if (e.key === "Enter" || e.key === " ") onPlay(at(bar));
    else return;
    e.preventDefault();
  };
  return (
    <div className="border-t border-border px-3">
      <div
        role="slider"
        tabIndex={0}
        aria-label="Last 30 minutes. Enter plays a moment again"
        aria-valuemin={0}
        aria-valuemax={bars.length - 1}
        aria-valuenow={bar}
        aria-valuetext={says(bar)}
        title={peek === null ? undefined : says(bar)}
        onMouseMove={(e) => setPeek(under(e))}
        onMouseLeave={() => setPeeked(null)}
        onBlur={() => setPeeked(null)}
        onKeyDown={onKey}
        onClick={(e) => onPlay(at(under(e)))}
        className="relative cursor-pointer focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
        style={{ height: HEIGHT }}
      >
        <span className="absolute left-0 top-1.5 text-xs text-text-secondary">
          Last 30 minutes. Click a moment to play it again
        </span>
        {within(drawn) ? (
          <span
            data-playhead=""
            className="absolute border-r-2 border-accent-text bg-accent-subtle"
            style={{
              left: x(Math.max(start, drawn - MINUTE)),
              right: `calc(100% - ${x(drawn)})`,
              top: TOP,
              bottom: FOOT,
            }}
          />
        ) : null}
        <svg
          aria-hidden
          preserveAspectRatio="none"
          viewBox={`0 0 ${bars.length} ${room}`}
          className="absolute inset-x-0 w-full"
          style={{ top: TOP, height: room }}
        >
          {bars.map(([, bad], i) => {
            const all = tall(count(i));
            const low = badOnly ? all : Math.min(all, tall(bad));
            return (
              <g key={at(i)}>
                <rect
                  x={i + 0.15}
                  width={0.7}
                  y={room - all}
                  height={all - low}
                  fill="var(--series-ice)"
                />
                <rect x={i + 0.15} width={0.7} y={room - low} height={low} fill="var(--warn)" />
              </g>
            );
          })}
        </svg>
        {peek === null ? null : (
          <span
            className="absolute w-px bg-text-secondary"
            style={{ left: x(at(peek) + (bar_s * 1000) / 2), top: TOP, bottom: FOOT }}
          />
        )}
        {alerts.map((a) =>
          within(Date.parse(a.created_at)) ? (
            <span
              key={a.item_id}
              title={`Alert: ${a.title}`}
              className="absolute h-2 w-2 -translate-x-1/2 bg-sev-h-solid"
              style={{ left: x(Date.parse(a.created_at)), top: TOP - 10 }}
            />
          ) : null,
        )}
        {marks.map((t) => (
          <span
            key={t}
            aria-hidden
            className="absolute bottom-0 -translate-x-1/2 text-xs tabular-nums text-text-muted first-of-type:translate-x-0"
            style={{ left: `clamp(1rem, ${x(t)}, calc(100% - 1rem))` }}
          >
            {localClock(new Date(t))}
          </span>
        ))}
      </div>
    </div>
  );
}
