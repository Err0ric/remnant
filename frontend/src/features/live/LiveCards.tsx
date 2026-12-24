import { Card } from "@/components/Card";
import { CardAction } from "@/components/CardAction";
import { EntityLink } from "@/components/EntityLink";
import { SeverityMark } from "@/components/SeverityMark";
import { When } from "@/components/When";
import type { AlertItem, StandingOut } from "@/lib/api";
import { navigate } from "@/lib/route";

const ROWS = 4;
const ENTITY = { person: "user", device: "host", address: "ip" } as const;
const ROW = "flex h-9 items-center gap-3 border-b border-border px-3 text-sm last:border-b-0";
const NONE = "px-3 py-2.5 text-sm text-text-secondary";

interface StandingOutCardProps {
  rows: StandingOut[];
  /** Sources quiet for longer than Health expects, and for how long. */
  quiet: ReadonlyMap<string, string>;
  /** The picture plays another moment: this card is still about now. */
  again: boolean;
}

/** Who failed or was denied far above their own usual, then the sources that went quiet. */
export function StandingOutCard({ rows, quiet, again }: StandingOutCardProps) {
  const silent = [...quiet].slice(0, Math.max(0, ROWS - rows.length));
  return (
    <Card
      title={again ? "Standing out now" : "Standing out"}
      note={again ? "not in the moment played above" : "last minute against the last 30 minutes"}
    >
      {rows.map((r) => (
        <div key={`${r.kind} ${r.who_kind} ${r.who}`} className={ROW}>
          <EntityLink
            kind={ENTITY[r.who_kind]}
            value={r.who}
            className="w-2/5 min-w-0 truncate font-mono"
          />
          <span className="shrink-0 tabular-nums text-warn">
            {r.n.toLocaleString("en-US")} failed or denied
          </span>
          <span className="min-w-0 truncate text-text-secondary">{r.kind}</span>
          <span className="ml-auto shrink-0 tabular-nums text-text-muted">
            usually {r.usual.toLocaleString("en-US")}
          </span>
        </div>
      ))}
      {silent.map(([source, since]) => (
        <div key={source} className={ROW}>
          <span className="w-2/5 min-w-0 truncate font-mono">{source}</span>
          <span className="text-warn">nothing received</span>
          <span className="ml-auto shrink-0 text-text-muted">for {since}</span>
        </div>
      ))}
      {rows.length || silent.length ? null : (
        <p className={NONE}>Nothing is above its usual level.</p>
      )}
    </Card>
  );
}

interface NewAlertsCardProps {
  alerts: AlertItem[];
}

/** The newest alerts of the last 30 minutes. */
export function NewAlertsCard({ alerts }: NewAlertsCardProps) {
  return (
    <Card
      title="Alerts just raised"
      action={<CardAction onClick={() => navigate("alerts")}>View all</CardAction>}
    >
      {alerts.slice(0, ROWS).map((a) => (
        <button
          key={a.item_id}
          type="button"
          onClick={() => navigate("alerts", `item=${a.item_id}`)}
          className={`${ROW} w-full text-left hover:bg-row-hover`}
        >
          <span className="w-24 shrink-0">
            {a.severity ? (
              <SeverityMark tone={a.severity} label={a.severity === "high" ? "High" : "Medium"} />
            ) : null}
          </span>
          <span className="min-w-0 truncate" title={a.title}>
            {a.title}
          </span>
          <When iso={a.created_at} className="ml-auto shrink-0 text-text-muted" />
        </button>
      ))}
      {alerts.length ? null : <p className={NONE}>No alerts in the last 30 minutes.</p>}
    </Card>
  );
}
