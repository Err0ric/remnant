import { ChevronDown } from "lucide-react";
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { SeverityMark } from "@/components/SeverityMark";
import { Skeleton } from "@/components/Skeleton";
import type { AlertItem, KeepsFailing, StandingOut } from "@/lib/api";
import { cn } from "@/lib/cn";
import { WINDOW_MS } from "@/lib/flow";
import {
  HighPanel,
  KeepFailingPanel,
  NewAlertsPanel,
  UnusualPanel,
  aboveUsual,
  networkName,
  unnamedHigh,
} from "./LiveCards";
import type { HighGroup } from "./highs";

const COLUMNS =
  "grid-cols-1 sm:grid-cols-2 xl:grid-cols-[minmax(0,1.25fr)_minmax(0,1.45fr)_minmax(0,1.35fr)_minmax(0,0.75fr)]";
const CELL = "flex h-[38px] w-full min-w-0 items-center gap-2 bg-surface px-3 text-left text-sm";
const NAMED_MS = 2000; // a High event that is counted has its row by then
const num = (n: number) => n.toLocaleString("en-US");

/** True once `on` has been so for `ms`. */
function useLasting(on: boolean, ms: number): boolean {
  const [lasted, setLasted] = useState(false);
  useEffect(() => {
    if (!on) return setLasted(false);
    const timer = setTimeout(() => setLasted(true), ms);
    return () => clearTimeout(timer);
  }, [on, ms]);
  return on && lasted;
}

type Part = "high" | "keeping" | "unusual" | "alerts";
/** Where each panel opens under the strip: at its own part's edge, never past the page's. */
const PLACE: Record<Part, string> = {
  high: "left-0",
  keeping: "left-0 sm:left-auto sm:right-0 xl:left-[26%] xl:right-auto",
  unusual: "left-0 xl:left-auto xl:right-0",
  alerts: "right-0",
};

/** "+6": short, so what it follows keeps the room. */
function More({ n }: { n: number }) {
  return (
    <span className="shrink-0 tabular-nums text-text-muted" title={`and ${num(n)} more`}>
      <span aria-hidden>+{num(n)}</span>
      <span className="sr-only">and {num(n)} more</span>
    </span>
  );
}

interface LiveStripProps {
  /** False before the first numbers: nothing is claimed. */
  loaded: boolean;
  rows: StandingOut[];
  /** Sources quiet for longer than Health expects, and for how long. */
  quiet: ReadonlyMap<string, string>;
  /** The picture plays another moment: the strip is still about now. */
  again: boolean;
  /** The playhead. */
  now: number;
  high: number;
  named: HighGroup[];
  /** Null for a viewer who may not search Logs. */
  onHigh: (() => void) | null;
  keeping: KeepsFailing[];
  moreKeeping: boolean;
  onNetwork: (k: KeepsFailing) => void;
  alerts: AlertItem[];
  /** The most alerts that are read: with this many there can be more. */
  alertsMost: number;
  /** What the list is of, when something was clicked. */
  listed: string | null;
}

/** What needs a look, in one line (two by two below 1280px) under the picture that never changes height, so the log
 * rows right under it stay where they are (ADR-0059, row 21): the High events, who keeps
 * failing to sign in, what is not as usual, and the alerts just raised. A part with
 * something in it opens its details over the list; what is clicked there is listed. */
export function LiveStrip(props: LiveStripProps) {
  const { loaded, quiet, again, now, onHigh, keeping, onNetwork, alerts, listed } = props;
  const high = again ? 0 : props.high;
  const named = again ? [] : props.named.filter((h) => h.t > now - WINDOW_MS);
  const rows = aboveUsual(props.rows, keeping);
  // Timed here and not in the panel, which is new each time it opens.
  const waited = useLasting(unnamedHigh(high, named) > 0, NAMED_MS);
  const [open, setOpen] = useState<Part | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const panelId = useId();
  const close = () => {
    box.current?.querySelector<HTMLElement>("[aria-expanded=true]")?.focus();
    setOpen(null);
  };
  useEffect(() => {
    if (!open) return;
    panel.current?.scrollIntoView?.({ block: "nearest" });
    const away = (e: MouseEvent) => {
      if (!box.current?.contains(e.target as Node)) setOpen(null);
    };
    document.addEventListener("mousedown", away);
    return () => document.removeEventListener("mousedown", away);
  }, [open]);
  // Another moment on screen: the first two parts are not there.
  useEffect(() => setOpen(null), [again]);
  if (!loaded)
    return (
      <Skeleton
        label="what needs a look"
        className="h-[114px] sm:h-[79px] xl:h-10"
        block="m-3 h-3 w-1/4 rounded"
      />
    );

  const cell = (part: Part, some: boolean, chosen: boolean, body: ReactNode) =>
    some || open === part ? (
      <button
        type="button"
        data-live-part={part}
        aria-expanded={open === part}
        aria-controls={open === part ? panelId : undefined}
        onClick={() => setOpen(open === part ? null : part)}
        className={cn(
          CELL,
          "hover:bg-row-hover focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-focus-ring",
          (chosen || open === part) && "bg-row-selected",
        )}
      >
        {body}
        <ChevronDown
          size={14}
          aria-hidden
          className={cn("ml-auto shrink-0 text-text-muted", open === part && "rotate-180")}
        />
      </button>
    ) : (
      <div data-live-part={part} className={cn(CELL, "text-text-muted")}>
        <span className="truncate">{body}</span>
      </div>
    );

  const [first] = named;
  const otherHigh = first ? high - first.n : 0;
  const gotIn = keeping.reduce((n, k) => n + k.accepted, 0);
  const names = keeping.map((k) => `${networkName(k)} ${num(k.n)}`).join(", ");
  const [top] = rows;
  const [silent] = quiet;
  const otherUnusual = rows.length + quiet.size - 1;
  const [newest] = alerts;
  const worst = alerts.some((a) => a.severity === "high")
    ? "high"
    : alerts.some((a) => a.severity)
      ? "medium"
      : "info";
  return (
    <div
      ref={box}
      className="relative"
      onKeyDown={(e) => {
        if (e.key !== "Escape" || !open) return;
        e.preventDefault();
        close();
      }}
    >
      <section
        aria-label={again ? "Needs a look now" : "Needs a look"}
        className={cn(
          "grid gap-px overflow-hidden rounded-card border border-border bg-border",
          COLUMNS,
        )}
      >
        {again ? (
          <div className={cn(CELL, "text-text-muted sm:col-span-2")}>
            <span className="truncate">What needs a look now, not in the moment played above</span>
          </div>
        ) : (
          <>
            {cell(
              "high",
              high > 0,
              listed === "High",
              high > 0 ? (
                <>
                  <SeverityMark tone="high" label={`${num(high)} High`} className="shrink-0" />{" "}
                  {first ? (
                    <span className="min-w-0 truncate" title={first.message}>
                      {first.message}
                      {first.host ? (
                        <span className="text-text-secondary">
                          {" on "}
                          {first.host}
                        </span>
                      ) : null}
                    </span>
                  ) : null}{" "}
                  {first && otherHigh > 0 ? <More n={otherHigh} /> : null}
                </>
              ) : (
                "No High events"
              ),
            )}
            {cell(
              "keeping",
              keeping.length > 0,
              keeping.some((k) => networkName(k) === listed),
              keeping.length ? (
                <>
                  <span className="shrink-0 text-warn">Keep failing</span>{" "}
                  {gotIn ? (
                    <SeverityMark tone="high" label={`${num(gotIn)} got in`} className="shrink-0" />
                  ) : null}{" "}
                  <span className="min-w-0 truncate font-mono tabular-nums" title={names}>
                    {keeping.map((k, i) => (
                      <span key={k.network}>
                        {i ? ", " : ""}
                        {networkName(k)} <span className="text-text-muted">{num(k.n)}</span>
                      </span>
                    ))}
                  </span>
                </>
              ) : (
                "Nobody keeps failing to sign in"
              ),
            )}
          </>
        )}
        {cell(
          "unusual",
          rows.length + quiet.size > 0,
          false,
          top || silent ? (
            <>
              <span className="shrink-0 text-warn">{top ? "Above usual" : "Quiet"}</span>{" "}
              <span className="min-w-0 truncate font-mono" title={top ? top.who : silent![0]}>
                {top ? top.who : silent![0]}
              </span>{" "}
              {top ? (
                // Its own box, so the "…" of a long name never takes room for a count.
                <span className="shrink-0 font-mono tabular-nums text-text-muted xl:hidden min-[1366px]:inline">
                  {num(top.n)}
                </span>
              ) : null}{" "}
              {otherUnusual > 0 ? <More n={otherUnusual} /> : null}
            </>
          ) : (
            "Nothing unusual"
          ),
        )}
        {cell(
          "alerts",
          alerts.length > 0,
          false,
          newest ? (
            <>
              <SeverityMark
                tone={worst}
                label={`${alerts.length}${alerts.length >= props.alertsMost ? "+" : ""} new ${alerts.length === 1 ? "alert" : "alerts"}`}
                className="shrink-0"
              />{" "}
              {/* Where four parts share the line, only a wide page has room for it. */}
              <span
                className="min-w-0 truncate text-text-secondary xl:hidden min-[1800px]:block"
                title={newest.title}
              >
                {newest.title}
              </span>
            </>
          ) : (
            "No new alerts"
          ),
        )}
      </section>
      {open ? (
        <div
          ref={panel}
          id={panelId}
          className={cn(
            "absolute top-full z-30 mt-1 w-full max-w-[35rem] scroll-mb-3 rounded-card shadow-lg",
            PLACE[open],
          )}
        >
          {open === "high" ? (
            <HighPanel
              now={now}
              high={high}
              named={named}
              waited={waited}
              listed={listed === "High"}
              onHigh={
                onHigh &&
                (() => {
                  close();
                  onHigh();
                })
              }
            />
          ) : open === "keeping" ? (
            <KeepFailingPanel
              keeping={keeping}
              more={props.moreKeeping}
              listed={listed}
              onNetwork={(k) => {
                close();
                onNetwork(k);
              }}
            />
          ) : open === "unusual" ? (
            <UnusualPanel rows={rows} quiet={quiet} />
          ) : (
            <NewAlertsPanel alerts={alerts} />
          )}
        </div>
      ) : null}
    </div>
  );
}
