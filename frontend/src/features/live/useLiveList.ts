import { useCallback, useEffect, useRef, useState } from "react";
import type { FlowFeed } from "@/features/flow/feed";
import { ApiError, api, type Cell, type LiveFilter } from "@/lib/api";
import { WINDOW_MS } from "@/lib/flow";

export const KEEP = 5000; // rows kept while the page is open, newest at the top
const TICK_MS = 500; // as often as the numbers beside the picture
const FIRST_MS = 250; // also what an arrow key held down on the picture stops at
const STEP_MS = 5000;
const AHEAD_MS = 1000; // the next step is asked for this long before the picture is there
const AGAIN_MS = 20_000; // read once more: a line written late still finds its place
const LOST_MS = 3 * 60_000; // away for longer: the list starts again
const RETRY_MS = 5000;
const FRESH_MS = 1500;

export interface ListedEvent {
  id: string;
  /** The second (ms) the picture draws it in, and how many events that second has. */
  t: number;
  of: number;
  kind: string;
  outcome: string | null;
  row: Cell[];
}

/** OCSF: High is 4, Critical 5. */
const HIGH = 4;

interface Shown {
  columns: string[];
  events: ListedEvent[];
  drill: string;
  sources: string[];
}

const NOTHING: Shown = { columns: [], events: [], drill: "", sources: [] };
const NONE: ReadonlySet<string> = new Set();
const iso = (ms: number) => new Date(ms).toISOString();
const newer = (a: ListedEvent, b: ListedEvent) => b.t - a.t || (a.id < b.id ? 1 : -1);

/** The events the picture draws, as a list that grows at the pace it plays (ADR-0059 row 16):
 * a row comes when the playhead reaches its second, live, on Play again, or in a replay.
 * `restart` begins it again: another moment, or other events. `hold` keeps what is on
 * screen as it is; what comes meanwhile is only counted. */
export function useLiveList(
  feed: FlowFeed,
  /** The open page, or null while there is none, or the list has to wait. */
  page: string | null,
  filter: LiveFilter,
  restart: number,
  hold: boolean,
) {
  const [shown, setShown] = useState<Shown>(NOTHING);
  const [waiting, setWaiting] = useState(0);
  // The High ones of the last minute, also while `hold` keeps the rows as they are.
  const [high, setHigh] = useState<ListedEvent[]>([]);
  const [fresh, setFresh] = useState(NONE);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const now = useRef({ feed, page, hold });
  now.current = { feed, page, hold };
  const retry = useRef<() => void>(() => undefined);
  const key = JSON.stringify(filter);

  useEffect(() => {
    const wanted = JSON.parse(key) as LiveFilter;
    const only = wanted.pick?.second;
    let have: Shown = NOTHING; // also what the picture has not reached yet
    let on: ListedEvent[] = [];
    let ids: ReadonlySet<string> = NONE;
    let until: number | null = null; // read up to here
    let busy = false;
    let wait = 0; // after an error
    let over = false;
    let tint = 0;
    setShown(NOTHING);
    setWaiting(0);
    setHigh([]);
    setFresh(NONE);
    setLoaded(false);
    setError(null);

    const reveal = () => {
      const at = now.current.feed.playhead();
      const from = have.events.findIndex((e) => e.t <= at);
      const due = from < 0 ? [] : have.events.slice(from);
      const came = due.filter((e) => !ids.has(e.id));
      const severity = have.columns.indexOf("severity_id");
      const last = due.filter((e) => e.t > at - WINDOW_MS && Number(e.row[severity]) >= HIGH);
      setHigh((was) => (was.map((e) => e.id).join() === last.map((e) => e.id).join() ? was : last));
      if (now.current.hold && on.length) return setWaiting(came.length);
      setWaiting(0);
      if (!came.length) return;
      if (on.length) {
        setFresh(new Set(came.map((e) => e.id)));
        window.clearTimeout(tint);
        tint = window.setTimeout(() => setFresh(NONE), FRESH_MS);
      }
      on = due;
      ids = new Set(due.map((e) => e.id));
      setShown({ ...have, events: due });
    };

    /** The next piece to read, or null while the picture has not come near its end. */
    const next = (): [number, number] | null => {
      if (only !== undefined) return until === null ? [only, only + 1000] : null;
      const at = Math.floor(now.current.feed.playhead() / 1000) * 1000 + 1000;
      if (until !== null && at - until > LOST_MS) {
        have = NOTHING;
        on = [];
        ids = NONE;
        until = null;
      }
      if (until === null) return [at - WINDOW_MS, at];
      if (at + AHEAD_MS <= until) return null;
      const start = until - AGAIN_MS;
      return [start, Math.min(at + STEP_MS, start + WINDOW_MS)];
    };

    const read = async () => {
      const { page: open } = now.current;
      if (busy || !open || document.hidden || Date.now() < wait) return;
      const piece = next();
      if (!piece) return;
      busy = true;
      try {
        const got = await api.liveRows(open, wanted, iso(piece[0]), iso(piece[1]));
        if (over) return;
        until = piece[1];
        const idAt = got.columns.indexOf("event_id");
        const found = got.rows.map((row, i): ListedEvent => {
          const { t, ...rest } = got.placed[i]!;
          return { ...rest, id: String(row[idAt]), t: Date.parse(t), row };
        });
        // Read again, a second replaces itself: what it holds now is what is there.
        const kept = have.events.filter((e) => e.t < piece[0] || e.t >= piece[1]);
        const events = [...found, ...kept].sort(newer).slice(0, KEEP);
        have = { columns: got.columns, events, drill: got.drill, sources: got.sources };
        setLoaded(true);
        setError(null);
        reveal();
      } catch (err) {
        if (over) return;
        wait = Date.now() + RETRY_MS;
        const status = err instanceof ApiError ? err.status : 0;
        // This page's connection just ended: the next one asks.
        if (status === 409) return;
        if (status === 401 || status === 403) {
          // No longer theirs to see: nothing that was read stays.
          have = NOTHING;
          on = [];
          ids = NONE;
          until = null;
          setShown(NOTHING);
          setWaiting(0);
          setHigh([]);
        }
        setError(err);
      } finally {
        busy = false;
      }
    };
    retry.current = () => {
      wait = 0;
      void read();
    };
    const tick = () => {
      reveal();
      void read();
    };
    const first = window.setTimeout(tick, FIRST_MS);
    const timer = window.setInterval(tick, TICK_MS);
    return () => {
      over = true;
      window.clearTimeout(first);
      window.clearTimeout(tint);
      window.clearInterval(timer);
    };
  }, [key, restart]);

  return {
    ...shown,
    waiting,
    high,
    fresh,
    loaded,
    error,
    retry: useCallback(() => retry.current(), []),
  };
}
