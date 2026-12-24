import { Card } from "@/components/Card";
import type { Report, ReportSection, ReportSourceMonth } from "@/lib/api";
import { Said } from "./Said";

interface SourcesCardProps {
  r: Report;
  section: ReportSection;
}

const monthName = (month: string) =>
  new Date(`${month}-15T12:00:00Z`).toLocaleDateString("en-US", { month: "long", timeZone: "UTC" });
const TH = "px-2 py-1 text-left";

/** The Silences cell, from the stored row only (ADR-0058 numbers row 13 and Sources). */
function silences(m: ReportSourceMonth, month: string): string {
  if (m.quiet_is_normal) return "Not judged for gaps";
  const sent = m.hours_with_events;
  const hours = m.silences.reduce((n, s) => n + s.hours, 0);
  const said = m.sent_nothing
    ? `Sent nothing in ${month}`
    : sent !== null
      ? `Sent events in only ${sent.toLocaleString("en-US")} ${sent === 1 ? "hour" : "hours"} of ${month}`
      : hours
        ? `${hours.toLocaleString("en-US")} hours`
        : null;
  const days = m.quiet_ok_days;
  if (!days) return said ?? "None";
  // Silences shorter than the marked days are not gaps, so they are not in the row.
  const span = `${days} ${days === 1 ? "day" : "days"}`;
  return said ? `${said}; quiet up to ${span} is normal` : `Quiet up to ${span} is normal`;
}

/** Sources (ADR-0058 sections table): one row per source with its events in the month and
 * its silences as stored, then the month's sentence, when a source was added, and where
 * quiet is normal; sending normally now is a small note. Each silence is said in words
 * once, in Top risks; the row gives its hours, or the plain fact when it was not judged. */
export function SourcesCard({ r, section }: SourcesCardProps) {
  const months = r.figures.health.months;
  return (
    <Card title={section.title} about={section.counted}>
      {months.length ? (
        <table
          data-figures=""
          aria-label="Sources in the month"
          className="mx-3 mt-3 w-[calc(100%-1.5rem)] text-sm"
        >
          <thead>
            <tr>
              {["Source", "Events in the month", "Silences"].map((h) => (
                <th key={h} className={TH}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {months.map((m) => (
              <tr key={m.source_id} className="border-t border-border">
                <td className="px-2 py-1 font-mono">{m.source_id}</td>
                <td className="px-2 py-1 tabular-nums">{m.events.toLocaleString("en-US")}</td>
                <td className="px-2 py-1 tabular-nums">{silences(m, monthName(r.month))}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      <Said section={section} />
    </Card>
  );
}
