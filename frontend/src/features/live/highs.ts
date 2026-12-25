import type { ListedEvent } from "./useLiveList";

/** High events of the last minute that say the same but for their numbers, from one host. */
export interface HighGroup {
  key: string;
  n: number;
  /** The second (ms) of the newest, and what it says. */
  t: number;
  message: string;
  host: string;
  kind: string;
  critical: boolean;
}

const CRITICAL = 5;

/** Newest first, as the events come. */
export function groupHigh(columns: string[], events: ListedEvent[]): HighGroup[] {
  const [text, host, severity] = ["message", "device_hostname", "severity_id"].map((c) => columns.indexOf(c)) as [number, number, number]; // prettier-ignore
  const out = new Map<string, HighGroup>();
  for (const e of events) {
    const message = String(e.row[text] ?? "") || e.kind;
    const from = String(e.row[host] ?? "");
    const key = JSON.stringify([e.kind, from, message.replace(/\d+/g, "#")]);
    const critical = Number(e.row[severity]) >= CRITICAL;
    const have = out.get(key);
    if (have) {
      have.n++;
      have.critical ||= critical;
    } else out.set(key, { key, n: 1, t: e.t, message, host: from, kind: e.kind, critical });
  }
  return [...out.values()];
}
