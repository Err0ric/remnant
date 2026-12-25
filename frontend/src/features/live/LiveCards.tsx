import type { ReactNode } from "react";
import { Card } from "@/components/Card";
import { CardAction } from "@/components/CardAction";
import { EntityLink } from "@/components/EntityLink";
import { SeverityMark } from "@/components/SeverityMark";
import { When } from "@/components/When";
import type { AlertItem, KeepsFailing, StandingOut } from "@/lib/api";
import { cn } from "@/lib/cn";
import { inNetwork } from "@/lib/flow";
import { navigate } from "@/lib/route";
import type { HighGroup } from "./highs";

const ROWS = 4;
const ENTITY = { person: "user", device: "host", address: "ip" } as const;
const ROW = "flex h-9 items-center gap-3 border-b border-border px-3 text-sm last:border-b-0";
const NONE = "px-3 py-2.5 text-sm text-text-secondary";

const ITEM = "relative border-b border-border px-3 py-2 text-sm last:border-b-0 hover:bg-row-hover";
const KEEPING = 3;
const num = (n: number) => n.toLocaleString("en-US");

/** "root", "root and admin", "root, admin and 3 more". */
function some(names: string[], all: number): string {
  const more = all - names.length;
  return more > 0 ? `${names.join(", ")} and ${num(more)} more` : names.join(" and ");
}

export const networkName = (k: KeepsFailing) => k.address ?? `${k.network}.x`;

function ago(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  return s < 2 ? "just now" : `${s} s ago`;
}

interface ItemProps {
  /** What a click lists, in words. */
  opens: string;
  pressed: boolean;
  onClick: () => void;
  children: ReactNode;
}

/** Two lines about one thing; a click anywhere but on its link lists its events. */
function Item({ opens, pressed, onClick, children }: ItemProps) {
  return (
    <div className={cn(ITEM, pressed && "bg-row-selected")}>
      <button
        type="button"
        aria-label={opens}
        aria-pressed={pressed}
        onClick={onClick}
        className="absolute inset-0 focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
      />
      <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-3">{children}</div>
    </div>
  );
}

/** How many of the High events counted are not among those the panel names. */
export const unnamedHigh = (high: number, named: HighGroup[]) =>
  high - named.slice(0, ROWS).reduce((n, h) => n + h.n, 0);

interface HighPanelProps {
  /** The playhead. */
  now: number;
  /** How many High and Critical events the last minute has, and those that were read. */
  high: number;
  named: HighGroup[];
  /** Some have been without a name for a while: say how many. The picture counts an event a
   * moment before its row is here, and a line that comes and goes would move the panel. */
  waited: boolean;
  /** Null for a viewer who may not search Logs: they are counted, not named. */
  onHigh: (() => void) | null;
  /** The list under the picture is of these. */
  listed: boolean;
}

/** The High events of the last minute, the same ones together. */
export function HighPanel({ now, high, named, waited, onHigh, listed }: HighPanelProps) {
  const known = named.slice(0, ROWS);
  const unnamed = unnamedHigh(high, named);
  const more = unnamed > 0 && (waited || !known.length);
  return (
    <Card title="High events" note="last minute">
      {high ? null : <p className={NONE}>No High events in the last minute.</p>}
      {known.map((h) => (
        <Item
          key={h.key}
          opens={`List the High events: ${h.message}`}
          pressed={listed}
          onClick={() => onHigh?.()}
        >
          <span className="truncate" title={h.message}>
            {h.message}
          </span>
          <span className="text-right">{h.n === 1 ? "once" : `${num(h.n)} times`}</span>
          <span className="flex min-w-0 text-text-secondary">
            {h.host ? (
              <EntityLink kind="host" value={h.host} className="relative truncate font-mono" />
            ) : null}
            <span className="truncate">
              {h.host ? ", " : ""}
              {h.kind}
              {h.critical ? ", Critical" : ""}
            </span>
          </span>
          <span className="text-right tabular-nums text-text-muted">{ago(now - h.t)}</span>
        </Item>
      ))}
      {more ? (
        <p className={NONE}>
          {!onHigh
            ? "Your role cannot search Logs, so they are not named."
            : known.length
              ? `and ${num(unnamed)} more`
              : "Reading them…"}
        </p>
      ) : null}
    </Card>
  );
}

interface KeepFailingPanelProps {
  /** The most first. */
  keeping: KeepsFailing[];
  /** There are more than the server lists. */
  more: boolean;
  onNetwork: (k: KeepsFailing) => void;
  /** What the list under the picture is of, when something was clicked. */
  listed: string | null;
}

/** Internet addresses that keep failing to sign in, however long it has gone on. */
export function KeepFailingPanel({ keeping, more, onNetwork, listed }: KeepFailingPanelProps) {
  const hidden = keeping.length - KEEPING;
  return (
    <Card title="Keep failing to sign in" note="last 30 minutes">
      {keeping.length ? null : <p className={NONE}>Nobody keeps failing to sign in.</p>}
      {keeping.slice(0, KEEPING).map((k) => (
        <Item
          key={k.network}
          opens={`List the events of ${networkName(k)}`}
          pressed={listed === networkName(k)}
          onClick={() => onNetwork(k)}
        >
          <span className="min-w-0 truncate">
            {k.address ? (
              <EntityLink kind="ip" value={k.address} className="relative font-mono" />
            ) : (
              <span className="font-mono">{networkName(k)}</span>
            )}
            {k.addresses > 1 ? (
              <span className="text-text-secondary"> {num(k.addresses)} addresses</span>
            ) : null}
          </span>
          <span className="text-right tabular-nums text-warn">{num(k.n)} failed</span>
          {/* How long first: in a narrow card the end is what is cut. */}
          <span className="line-clamp-2 text-text-secondary [overflow-wrap:anywhere]">
            {k.minutes >= 30 ? "all 30 minutes" : `for ${k.minutes} minutes`}
            {k.users.length || k.hosts.length ? "," : ""}
            {k.users.length ? ` as ${some(k.users, k.users_n)}` : ""}
            {k.hosts.length ? ` on ${some(k.hosts, k.hosts_n)}` : ""}
          </span>
          <span className="text-right">
            {k.accepted ? (
              <SeverityMark tone="high" label={`${num(k.accepted)} got in`} />
            ) : (
              <span className="text-text-muted">none got in</span>
            )}
          </span>
        </Item>
      ))}
      {hidden > 0 ? (
        <p className={NONE}>
          and {num(hidden)}
          {more ? " or more" : ""} {hidden === 1 && !more ? "other" : "others"}
        </p>
      ) : null}
    </Card>
  );
}

/** Who is above their usual, said once: who keeps failing to sign in is not here too. */
export function aboveUsual(rows: StandingOut[], keeping: KeepsFailing[]): StandingOut[] {
  return rows.filter(
    (r) =>
      r.kind !== "Authentication" ||
      r.who_kind !== "address" ||
      !keeping.some((k) => inNetwork(r.who, k.network)),
  );
}

interface UnusualPanelProps {
  rows: StandingOut[];
  /** Sources quiet for longer than Health expects, and for how long. */
  quiet: ReadonlyMap<string, string>;
}

/** Who failed or was denied far above their own usual, and the sources that went quiet. */
export function UnusualPanel({ rows, quiet }: UnusualPanelProps) {
  const silent = [...quiet].slice(0, Math.max(0, ROWS - rows.length));
  const unsaid = quiet.size - silent.length;
  return (
    <Card title="Not as usual" note="last minute against the last 30 minutes">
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
      {unsaid > 0 ? (
        <p className={NONE}>
          and {num(unsaid)} more quiet {unsaid === 1 ? "source" : "sources"}, on Health
        </p>
      ) : null}
      {rows.length || quiet.size ? null : <p className={NONE}>Nothing is above its usual level.</p>}
    </Card>
  );
}

interface NewAlertsPanelProps {
  alerts: AlertItem[];
}

/** The newest alerts of the last 30 minutes. */
export function NewAlertsPanel({ alerts }: NewAlertsPanelProps) {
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
