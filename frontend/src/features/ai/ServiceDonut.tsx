import { useId, type ReactNode } from "react";

export interface DonutSlice {
  key: string;
  label: string;
  value: number;
  people: number;
  devices: number;
}

interface ServiceDonutProps {
  slices: DonutSlice[];
  /** What the donut counts, for screen readers ("events by service"). */
  summary: string;
  onPick: (key: string) => void;
}

// The three chart series (DESIGN.md 2, D263): more kinds than three add a hatch, never a
// fourth hue. Slices 4 to 6 repeat the hues hatched; Other is the neutral, crosshatched.
const HUES = ["--series-ice", "--series-graphite", "--series-neutral"];
const R = 40;
const C = 2 * Math.PI * R;

function hue(i: number, other: boolean): string {
  return `var(${other ? "--series-neutral" : HUES[i % 3]})`;
}

interface RowProps {
  other: boolean;
  onClick: () => void;
  children: ReactNode;
}

/** A legend row: a button that filters the table, or for Other (several services) text. */
function Row({ other, onClick, children }: RowProps) {
  // Swatch, name, and count on the first line; who used it under the name and the count,
  // so a long count never narrows it.
  const cls =
    "grid w-full grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-x-2 rounded px-1 py-0.5 text-left";
  return other ? (
    <div className={cls}>{children}</div>
  ) : (
    <button type="button" onClick={onClick} className={`${cls} hover:bg-surface-head`}>
      {children}
    </button>
  );
}

/** "3 people", "1 device not matched", "2 people, 1 device not matched": people and devices
 * not matched to a person are said apart, never added together (AI Watch's rule). */
function who(s: DonutSlice): string {
  const parts = [
    s.people || !s.devices
      ? `${s.people.toLocaleString()} ${s.people === 1 ? "person" : "people"}`
      : "",
    s.devices
      ? `${s.devices.toLocaleString()} ${s.devices === 1 ? "device" : "devices"} not matched`
      : "",
  ];
  return parts.filter(Boolean).join(", ");
}

/** Events by service as a donut with its legend; a slice or legend row opens its rows. */
export function ServiceDonut({ slices, summary, onPick }: ServiceDonutProps) {
  const id = useId().replace(/:/g, "");
  const total = slices.reduce((n, s) => n + s.value, 0);
  let at = 0;
  return (
    <div className="flex flex-wrap items-center gap-4">
      <svg viewBox="0 0 100 100" className="h-32 w-32 shrink-0" role="img" aria-label={summary}>
        <defs>
          <pattern id={`${id}-h`} width="4" height="4" patternUnits="userSpaceOnUse">
            <path d="M0 4L4 0" stroke="var(--surface)" strokeWidth="1.2" />
          </pattern>
          <pattern id={`${id}-x`} width="4" height="4" patternUnits="userSpaceOnUse">
            <path d="M0 4L4 0M0 0L4 4" stroke="var(--surface)" strokeWidth="0.9" />
          </pattern>
        </defs>
        <circle cx="50" cy="50" r={R} fill="none" stroke="var(--empty-fill)" strokeWidth="14" />
        {total > 0
          ? slices.map((s, i) => {
              const len = (s.value / total) * C;
              const other = s.key === "";
              const dash = `${len} ${C - len}`;
              const offset = -at;
              at += len;
              return (
                <g
                  key={s.key || "other"}
                  transform="rotate(-90 50 50)"
                  className={other ? undefined : "cursor-pointer"}
                  onClick={other ? undefined : () => onPick(s.key)}
                >
                  <title>{`${s.label}: ${s.value.toLocaleString()} events`}</title>
                  <circle
                    cx="50"
                    cy="50"
                    r={R}
                    fill="none"
                    stroke={hue(i, other)}
                    strokeWidth="14"
                    strokeDasharray={dash}
                    strokeDashoffset={offset}
                  />
                  {i >= 3 || other ? (
                    <circle
                      cx="50"
                      cy="50"
                      r={R}
                      fill="none"
                      stroke={`url(#${id}-${other ? "x" : "h"})`}
                      strokeWidth="14"
                      strokeDasharray={dash}
                      strokeDashoffset={offset}
                    />
                  ) : null}
                </g>
              );
            })
          : null}
      </svg>
      <ul className="min-w-40 flex-1 text-sm">
        {slices.map((s, i) => (
          <li key={s.key || "other"}>
            <Row other={s.key === ""} onClick={() => onPick(s.key)}>
              <svg aria-hidden viewBox="0 0 10 10" className="mt-1 h-2.5 w-2.5 shrink-0">
                <rect width="10" height="10" rx="1.5" fill={hue(i, s.key === "")} />
                {i >= 3 || s.key === "" ? (
                  <rect width="10" height="10" fill={`url(#${id}-${s.key === "" ? "x" : "h"})`} />
                ) : null}
              </svg>
              <span className="min-w-0">{s.label}</span>
              <span className="font-mono tabular-nums">{s.value.toLocaleString()}</span>
              <span
                className="col-span-2 col-start-2 text-xs text-text-secondary"
                title={s.devices ? "Devices are those not matched to a person" : undefined}
              >
                {who(s)}
              </span>
            </Row>
          </li>
        ))}
      </ul>
    </div>
  );
}
