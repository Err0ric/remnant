import { Card } from "@/components/Card";
import { CardAction } from "@/components/CardAction";
import { KIND_LABEL } from "@/features/ai/rowKinds";
import { StatusBadge } from "@/features/ai/StatusBadge";
import { TrendChart, TrendLegend } from "@/features/dashboard/TrendChart";
import type { Report, ReportSection, ReportSession } from "@/lib/api";
import { aiUsage, follow, keptUntil, keptWords } from "./links";
import { Said } from "./Said";

interface AiUsageCardProps {
  r: Report;
  section: ReportSection;
}

const TH = "px-2 py-1 text-left";
const TD = "px-2 py-1";
const short = (day: string) =>
  new Date(`${day}T12:00:00Z`).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" }); // prettier-ignore

/** The sessions in their order, identical ones (same service, kind, flags, score, and day:
 * all that row 10 lets the report keep) listed once with how many there are. */
function grouped(sessions: ReportSession[]): { s: ReportSession; n: number }[] {
  const out: { s: ReportSession; n: number; key: string }[] = [];
  for (const s of sessions) {
    const key = JSON.stringify([s.service_id, s.kind, s.flags, s.score, s.day]);
    const same = out.find((g) => g.key === key);
    if (same) same.n += 1;
    else out.push({ s, n: 1, key });
  }
  return out;
}

/** AI usage (ADR-0058 rows 8 and 10): people and services, the busiest services with their
 * status, use per day (no dashed line: the month is compared in words), and the five
 * highest-scoring sessions as service, kind, flags with points, score, and day, never a
 * person or a device. Each day opens AI usage Activity on it while its events are kept. */
export function AiUsageCard({ r, section }: AiUsageCardProps) {
  const a = r.figures.ai;
  const at = (n: number) => `${a.panels_cut ? "at least " : ""}${n.toLocaleString("en-US")}`;
  const inUse = Object.values(a.approval).reduce((n, s) => n + s.services, 0);
  const used = a.sources.length > 0 && (inUse > 0 || a.people > 0);
  const first = `${r.month}-01`;
  const kept = keptUntil(r, first);
  const month = aiUsage(r);
  const series = [
    { key: "events", label: "Events", values: a.days.map((d) => d.events), color: "series-ice" },
    { key: "people", label: "People", values: a.days.map((d) => d.people), color: "series-graphite" },
  ]; // prettier-ignore
  // Flagged as dots on the days with flags, so it never hides under Events.
  const flagged = { key: "flagged", label: "Flagged", values: a.days.map((d) => d.flagged), color: "warn" }; // prettier-ignore
  return (
    <Card
      title={section.title}
      about={`${section.counted} A device with no matched person still counts under Devices.`}
      note={kept?.gone ? keptWords(first, kept) : undefined}
      action={
        used && !kept?.gone ? (
          <CardAction onClick={month.open} title="Activity reads the month to the minute">
            Open AI usage
          </CardAction>
        ) : undefined
      }
    >
      {used ? (
        <div data-figures="" className="flex flex-col gap-3 px-3 pt-3 text-sm">
          <div className="flex gap-8">
            {[
              ["People who used AI", a.people],
              ["Services in use", inUse],
            ].map(([label, n]) => (
              <div key={label} className="flex flex-col">
                <span className="text-text-secondary">{label}</span>
                <span className="text-xl font-semibold text-text">{at(Number(n))}</span>
              </div>
            ))}
          </div>
          <table aria-label="Busiest services" className="w-full">
            <thead>
              <tr>
                {["Service", "Status", "Events", "People matched", "Devices"].map((h) => (
                  <th key={h} className={TH}>
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {a.services.map((s) => (
                <tr key={s.service_id ?? "other"} className="border-t border-border">
                  <td className={TD}>{s.name}</td>
                  <td className={TD}>{s.status ? <StatusBadge status={s.status} /> : null}</td>
                  <td className={`${TD} tabular-nums`}>{at(s.events)}</td>
                  <td className={`${TD} tabular-nums`}>{at(s.people)}</td>
                  <td className={`${TD} tabular-nums`}>{at(s.devices)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <TrendChart
            bare
            title="Use per day"
            series={series}
            pointLabel={(i) => short(a.days[i]?.day ?? "")}
            axisLabel={(i) => short(a.days[i]?.day ?? "")}
            summary={`AI use per day in ${r.month}`}
            height={120}
            marks={flagged}
            legend={
              <TrendLegend
                items={[...series, flagged].map((s) => ({ label: s.label, color: s.color }))}
              />
            }
          />
          {a.sessions.length ? (
            <table aria-label="Highest-scoring sessions" className="w-full">
              <thead>
                <tr>
                  {["Service", "Kind", "Flags", "Score", "Day", "Sessions"].map((h) => (
                    <th key={h} className={TH}>
                      {h}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {grouped(a.sessions).map(({ s, n }, i) => {
                  const day = keptUntil(r, s.day);
                  const place = aiUsage(r, s.day);
                  const flags = Object.entries(s.flags).map(
                    ([k, p]) => `${r.flag_labels[k] ?? k} (${p})`,
                  );
                  return (
                    <tr key={`${s.service_id}${s.day}${i}`} className="border-t border-border">
                      <td className={TD}>{s.service}</td>
                      <td className={TD}>
                        {KIND_LABEL[s.kind as keyof typeof KIND_LABEL] ?? s.kind}
                      </td>
                      <td className={TD}>{flags.join(", ")}</td>
                      <td className={`${TD} tabular-nums`}>{s.score}</td>
                      <td className={TD}>
                        {day?.gone ? (
                          <span title={keptWords(s.day, day)}>{short(s.day)}</span>
                        ) : (
                          <a
                            href={place.href}
                            onClick={follow(place)}
                            title={day ? keptWords(s.day, day) : undefined}
                            className="text-accent-text hover:underline"
                          >
                            {short(s.day)}
                          </a>
                        )}
                      </td>
                      <td className={`${TD} tabular-nums`}>{n}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ) : null}
        </div>
      ) : null}
      <Said section={section} />
    </Card>
  );
}
