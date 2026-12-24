import { Card } from "@/components/Card";
import { SeverityMark, severityTone } from "@/components/SeverityMark";
import type { Report, ReportSection } from "@/lib/api";
import { Said } from "./Said";

interface SeverityCardProps {
  r: Report;
  section: ReportSection;
}

const LEVELS = ["critical", "high", "medium", "low", "informational", "none"] as const;
const LABEL: Record<(typeof LEVELS)[number], string> = {
  critical: "Critical",
  high: "High",
  medium: "Medium",
  low: "Low",
  informational: "Informational",
  none: "No level set",
};
const FILL: Record<string, string> = {
  critical: "bg-sev-c-solid",
  high: "bg-sev-h-solid",
  medium: "bg-sev-m-dot",
};

/** Detections by severity (ADR-0058 sections table): matched events by the highest level
 * that matched them, as horizontal bars that add up to the total, then the busiest rules.
 * The levels of rules, not the severity of alerts. Sentences alone when nothing matched. */
export function SeverityCard({ r, section }: SeverityCardProps) {
  const d = r.figures.detections;
  const floor = d.capped.length ? "at least " : "";
  // "No level set" only when a rule that matched has none (the sections table).
  const rows = LEVELS.filter((l) => l !== "none" || (d.by_top_level.none ?? 0) > 0);
  return (
    <Card title={section.title} about={section.counted}>
      {d.events > 0 ? (
        <div data-figures="" className="grid grid-cols-2 gap-6 px-3 pt-3">
          <ul aria-label="Matched events by level" className="flex flex-col gap-1.5 text-sm">
            {rows.map((level) => {
              const n = d.by_top_level[level] ?? 0;
              return (
                <li key={level} className="grid grid-cols-[110px_1fr_auto] items-center gap-2">
                  {level === "none" ? (
                    <span className="text-text">{LABEL[level]}</span>
                  ) : (
                    <SeverityMark tone={severityTone(level)} label={LABEL[level]} />
                  )}
                  <span className="h-2 rounded-sm bg-surface-head">
                    <span
                      data-level={level}
                      data-value={n}
                      className={`block h-2 rounded-sm ${FILL[level] ?? "bg-text-muted"}`}
                      style={{ width: `${(100 * n) / d.events}%` }}
                    />
                  </span>
                  <span className="text-right tabular-nums text-text">
                    {floor}
                    {n.toLocaleString("en-US")}
                  </span>
                </li>
              );
            })}
          </ul>
          <div className="text-sm">
            <p className="mb-1 text-text-secondary">Busiest rules, by matched events</p>
            <ol className="flex flex-col gap-1">
              {d.busiest.slice(0, 5).map(([title, n]) => (
                <li key={title} className="flex gap-2">
                  <span className="min-w-0 flex-1 truncate text-text" title={title}>
                    {title}
                  </span>
                  <span className="tabular-nums text-text">
                    {floor}
                    {n.toLocaleString("en-US")}
                  </span>
                </li>
              ))}
            </ol>
          </div>
        </div>
      ) : null}
      <Said section={section} />
    </Card>
  );
}
