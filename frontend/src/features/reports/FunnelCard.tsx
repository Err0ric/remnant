import { ArrowRight } from "lucide-react";
import { Card } from "@/components/Card";
import type { Report, ReportSection } from "@/lib/api";
import { follow, handling, keptUntil, keptWords, logs, type Place } from "./links";
import { Said } from "./Said";

interface FunnelCardProps {
  r: Report;
  section: ReportSection;
}

interface Step {
  key: string;
  label: string;
  value: string;
  place?: Place;
  hint?: string;
}

/** From events to open alerts (ADR-0058 row 15): four numbers in a row with arrows, never
 * a narrowing shape and no percentages, since alerts do not all come from rule matches.
 * Each with its month before. Events open Logs while the month's first day is kept;
 * alerts outlive retention and always open Alerts > Handling. */
export function FunnelCard({ r, section }: FunnelCardProps) {
  const { detections: d, alerts: a, health } = r.figures;
  const first = `${r.month}-01`;
  const kept = keptUntil(r, first);
  const said = kept && keptWords(first, kept);
  const n = (v: number) => v.toLocaleString("en-US");
  // A month-before line a sentence already says ("No comparison yet: ...") is said once.
  const change = (key: string) => {
    const line = section.changes[key];
    return line && !section.sentences.includes(line) ? line : "";
  };
  const steps: Step[] = [
    {
      key: "events",
      label: "Events stored",
      value: n(health.events),
      ...(kept?.gone ? {} : { place: logs(r), hint: said ?? undefined }),
    },
    {
      key: "matched",
      label: "Matched by a detection rule",
      value: d.capped.length ? `at least ${n(d.events)}` : n(d.events),
    },
    // A zero stays plain, as the Handling page's counts do.
    {
      key: "alerts",
      label: "Alerts raised",
      value: n(a.opened),
      place: a.opened ? handling(r) : undefined,
    },
    {
      key: "still_open",
      label: "Of those, still open",
      value: n(a.opened_open),
      place: a.opened_open ? handling(r) : undefined,
    },
  ];
  return (
    <Card title={section.title} about={section.counted}>
      <ol data-figures="" className="grid grid-cols-4 gap-6 px-3 pt-3">
        {steps.map((s, i) => (
          <li key={s.key} className="relative flex min-w-0 flex-col gap-0.5">
            {i > 0 ? (
              <ArrowRight
                data-arrow=""
                aria-hidden
                className="absolute -left-5 top-6 h-4 w-4 text-text-muted print:top-12"
              />
            ) : null}
            {/* On paper a label may wrap: two lines each, so the four values line up. */}
            <span className="text-sm text-text-secondary print:min-h-10">{s.label}</span>
            {s.place ? (
              <a
                href={s.place.href}
                onClick={follow(s.place)}
                title={s.hint}
                className="text-xl font-semibold text-accent-text hover:underline"
              >
                <span data-number="">{s.value}</span>
              </a>
            ) : (
              <span data-number="" className="text-xl font-semibold text-text">
                {s.value}
              </span>
            )}
            {change(s.key) ? (
              <span className="text-xs text-text-muted">{change(s.key)}</span>
            ) : null}
          </li>
        ))}
      </ol>
      {kept?.gone && said ? <p className="px-3 pt-2 text-xs text-text-muted">{said}</p> : null}
      <Said section={section} />
    </Card>
  );
}
