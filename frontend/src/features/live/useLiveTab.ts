import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { FlowFeed } from "@/features/flow/feed";
import { api, ApiError, type LiveSummary } from "@/lib/api";
import { WINDOW_MS } from "@/lib/flow";
import { followLiveTab } from "@/lib/liveStream";

const AGAIN_MS = 5000;
const AFTER_ERROR_MS = 30_000; // the server gave up on its checks: give it longer
const KEPT_MS = 30 * 60_000 + 40_000; // how far back a moment can be played: the strip, and a little
const AHEAD_MS = 20_000; // a replay asks for its next minute this long before it needs it
const CHUNK_MS = 60_000;

interface Replay {
  feed: FlowFeed;
  /** Seconds before this are in the feed. */
  until: number;
  /** The live picture, standing still: paused, not played again. */
  still?: boolean;
}

const iso = (ms: number) => new Date(ms).toISOString();

/** The Live page's stream while the page is on screen, and what is played: now, or a moment
 * of the last 30 minutes again. The live seconds go on arriving during a replay. */
export function useLiveTab() {
  const [live, setLive] = useState(() => new FlowFeed());
  const [behind, setBehind] = useState<number | null>(null);
  const [summary, setSummary] = useState<LiveSummary | null>(null);
  const [state, setState] = useState<"starting" | "live" | "waiting" | "ended">("starting");
  const [error, setError] = useState<unknown>(null); // the connection's
  const [missed, setMissed] = useState<unknown>(null); // a moment's that did not load
  const [tries, setTries] = useState(0);
  const [replay, setReplay] = useState<Replay | null>(null);
  const [playing, setPlaying] = useState(true);
  // Counts the times another moment, or nothing, came on screen: not a Pause, nor Play after
  // it, nor a new connection.
  const [moment, setMoment] = useState(0);
  const paused = useRef(false);
  const access = useRef<string | null>(null); // the access of what is on screen
  const [page, setPage] = useState<string | null>(null); // this connection, while it is open

  useEffect(() => {
    let ctl: AbortController | null = null;
    let timer = 0;
    const clear = () => {
      paused.current = false;
      setPlaying(true);
      setReplay(null);
      setMoment((n) => n + 1);
      setSummary(null);
    };
    // One feed per connection: after a change of access no name from before it stays.
    const connect = () => {
      window.clearTimeout(timer);
      const own = new AbortController();
      const feed = new FlowFeed();
      ctl = own;
      let ended = false;
      let again = AGAIN_MS;
      followLiveTab(own.signal, (e) => {
        if (own.signal.aborted) return;
        if (e.type === "start") {
          // The viewer's access changed while the page was away: nothing from before.
          if (access.current !== null && access.current !== e.access) clear();
          access.current = e.access;
          feed.begin(e.now, e.behind_s);
          setLive(feed);
          setBehind(e.behind_s);
          setPage(e.page);
          setState("live");
          setError(null);
        } else if (e.type === "counts") feed.add(e.seconds);
        else if (e.type === "summary") setSummary(e);
        else if (e.reason === "error") {
          again = AFTER_ERROR_MS;
          setError(new ApiError(0, e.message));
        } else if (e.reason === "access") {
          ended = true;
          setPage(null);
          feed.freeze();
          clear();
          setLive(new FlowFeed());
          setState("ended");
          setError(new ApiError(0, e.message));
        }
      })
        .then(() => {
          if (own.signal.aborted || ended) return;
          setPage(null);
          feed.freeze();
          setState("waiting");
          timer = window.setTimeout(connect, again);
        })
        .catch((err: unknown) => {
          if (own.signal.aborted) return;
          setPage(null);
          feed.freeze();
          // A 5xx is a proxy in front of a server that is restarting: try again.
          if (err instanceof ApiError && err.status < 500) {
            setState("ended");
            setError(err);
          } else {
            setState("waiting");
            timer = window.setTimeout(connect, AGAIN_MS);
          }
        });
    };
    const leave = () => {
      window.clearTimeout(timer);
      ctl?.abort();
      ctl = null;
      setPage(null);
    };
    const seen = () => {
      if (document.hidden) leave();
      else if (!ctl) connect();
    };
    seen();
    document.addEventListener("visibilitychange", seen);
    return () => {
      document.removeEventListener("visibilitychange", seen);
      leave();
    };
  }, [tries]);

  // As they are now, for what a load that ends later may still change.
  const shown = useRef(replay);
  shown.current = replay;
  const loading = useRef(false);
  const load = useCallback(async (r: Replay, from: number, to: number) => {
    loading.current = true;
    try {
      const { seconds } = await api.liveSeconds(iso(from), iso(to));
      r.feed.add(seconds);
      r.until = to;
    } finally {
      loading.current = false;
    }
  }, []);

  const settle = useCallback(() => {
    paused.current = false;
    setReplay(null);
    setPlaying(true);
  }, []);
  const back = useCallback(() => {
    setMoment((n) => n + 1);
    settle();
  }, [settle]);
  /** Plays the last 30 minutes again from `at`, with the minute before it already there. */
  const play = useCallback(
    async (at: number) => {
      const second = Math.floor(at / 1000) * 1000;
      const last = live.playhead();
      if (second >= last - 8000) return settle();
      const r: Replay = { feed: new FlowFeed(), until: second };
      r.feed.seek(second, false);
      shown.current = r;
      paused.current = false;
      setReplay(r);
      setPlaying(true);
      setMissed(null);
      try {
        const to = Math.floor(Math.min(second + CHUNK_MS, last) / 1000) * 1000;
        await load(r, second - WINDOW_MS + 1000, to);
        if (shown.current?.feed !== r.feed) return;
        r.feed.seek(second, !paused.current); // Pause may have come while it loaded
        setReplay({ ...r });
      } catch (err) {
        if (shown.current?.feed !== r.feed) return;
        setMissed(err);
        setMoment((n) => n + 1);
        settle();
      }
    },
    [live, settle, load],
  );
  useEffect(() => {
    if (!replay || !playing) return;
    const timer = window.setInterval(() => {
      const { feed, until } = replay;
      if (document.hidden || loading.current || !feed.playing) return;
      if (feed.playhead() < until - AHEAD_MS) return;
      const to = Math.min(until + CHUNK_MS, live.playhead());
      if (to - until >= 1000)
        load(replay, until, Math.floor(to / 1000) * 1000).catch((err: unknown) => {
          if (shown.current?.feed !== feed) return;
          setMissed(err);
          if (!paused.current) back(); // Pause keeps what is drawn; Play asks again
        });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [replay, playing, live, load, back]);

  const feed = replay?.feed ?? live;
  const pause = useCallback(() => {
    const at = feed.playhead();
    paused.current = true;
    if (replay) replay.feed.freeze();
    else {
      // Stands on its own seconds, so the live ones go on without it.
      const still = new FlowFeed();
      still.seek(at, false);
      still.add([...live.flow.values()]);
      const held = [...live.flow.keys()];
      setReplay({ feed: still, until: Math.max(at, ...held.map((t) => t + 1000)), still: true });
    }
    setPlaying(false);
  }, [feed, live, replay]);
  const resume = useCallback(() => {
    const at = feed.playhead();
    // Paused for so long that the server no longer plays it.
    if (at < live.playhead() - KEPT_MS) back();
    else void play(at);
  }, [feed, live, play, back]);
  const jump = useCallback(
    (at: number) => {
      setMoment((n) => n + 1);
      return play(at);
    },
    [play],
  );
  const retry = useCallback(() => {
    setState("starting");
    setError(null);
    setMissed(null);
    setTries((n) => n + 1);
  }, []);

  return useMemo(
    () => ({
      feed, page, behind, summary, state, error: error ?? missed, playing, replaying: !!replay && !replay.still,
      moment, play: jump, pause, resume, back, retry,
    }),
    [feed, page, behind, summary, state, error, missed, playing, replay, moment, jump, pause, resume, back, retry],
  ); // prettier-ignore
}
