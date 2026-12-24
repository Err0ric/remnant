import type { Cell } from "@/lib/api";
import { type Tag, WINDOW_MS } from "@/lib/flow";

const EACH = 5; // rows kept for one second of one group
const SECOND_CAP = 60; // and for one second in all

/** A row of the table, and what the picture counts it under. */
export interface FlowRow {
  row: Cell[];
  tag: Tag;
  second: number;
}

/** The rows a page keeps under the picture, newest first: the newest of each kind of event,
 * so a flood of one never pushes the others out. They wait for the playhead as the counts
 * do. */
export function addRows(
  have: FlowRow[],
  rows: Cell[][],
  tags: (Tag & { t: string })[],
  now: number,
): FlowRow[] {
  const got = rows.map((row, i) => {
    const { t, ...tag } = tags[i]!;
    return { row, tag, second: Date.parse(t) };
  });
  const kept = new Map<string, number>();
  const room = (key: string, most: number) => {
    const n = (kept.get(key) ?? 0) + 1;
    kept.set(key, n);
    return n <= most;
  };
  return [...got.reverse(), ...have]
    .filter((r) => r.second > now - WINDOW_MS)
    .sort((a, b) => b.second - a.second)
    .filter(
      (r) => room(`${r.second} ${JSON.stringify(r.tag)}`, EACH) && room(`${r.second}`, SECOND_CAP),
    );
}
