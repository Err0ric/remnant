import type { MouseEvent } from "react";
import type { Report } from "@/lib/api";
import { localDayBounds } from "@/lib/localTime";
import { navigate, pathFor, type PageId } from "@/lib/route";
import { goToSearch, searchUrl } from "@/lib/searchUrl";

/** "November 2026" for "2026-11". */
export function monthWords(month: string): string {
  return new Date(`${month}-15T12:00:00Z`).toLocaleDateString("en-US", {
    month: "long",
    year: "numeric",
    timeZone: "UTC",
  });
}

/** Where a figure of a stored report opens (ADR-0058 rows 3 and 10): a page that takes a
 * range, on the month or on one day, while that day's events are still kept. */
export interface Place {
  href: string;
  open: () => void;
}

const DAY = 86_400_000;

/** "November 14", for a "YYYY-MM-DD" day. */
export function dayWords(day: string): string {
  const at = new Date(`${day}T12:00:00Z`);
  return at.toLocaleDateString("en-US", { month: "long", day: "numeric", timeZone: "UTC" });
}

/** The fragment of a page's Custom time from `start` to the second before `next`. */
function custom(start: string, next: string): string {
  const to = new Date(Date.parse(next) - 1000).toISOString();
  return new URLSearchParams({
    time: "custom",
    from: new Date(start).toISOString(),
    to,
  }).toString();
}

function page(id: PageId, fragment: string): Place {
  return { href: `${pathFor(id)}#${fragment}`, open: () => navigate(id, fragment) };
}

/** Alerts > Handling on the month: alerts outlive retention, so always a link. */
export function handling(r: Report): Place {
  return page("handling", custom(r.figures.start, r.figures.next));
}

/** Logs on the month, to the millisecond. */
export function logs(r: Report): Place {
  const to = new Date(Date.parse(r.figures.next) - 1).toISOString();
  const href = searchUrl({ tab: "simple", range: "24h", custom: { from: "", to: "", exact: { from: r.figures.start, to } } }); // prettier-ignore
  return { href, open: () => goToSearch(href) };
}

/** AI usage Activity on the month, or on one day of it (the install's zone). Activity cuts
 * its range to the whole minute, so it reads to 23:59 of the last day. */
export function aiUsage(r: Report, day?: string): Place {
  if (!day) return page("ai", custom(r.figures.start, r.figures.next));
  const { start, end } = localDayBounds(day, r.timezone);
  return page("ai", custom(start, end));
}

/** The last day `day`'s events are kept ("YYYY-MM-DD", a UTC day) and whether it is past;
 * null when no source it read is set up now. Retention deletes whole UTC days, `keep_days`
 * after each (ADR-0058 row 3), so this counts from the UTC day that holds the first moment
 * of `day` in the install's zone, and judges "past" by today's UTC date. */
export function keptUntil(r: Report, day: string): { until: string; gone: boolean } | null {
  if (r.keep_days === null) return null;
  const first = localDayBounds(day, r.timezone).start.slice(0, 10);
  const until = new Date(Date.parse(`${first}T00:00:00Z`) + r.keep_days * DAY).toISOString();
  return {
    until: until.slice(0, 10),
    gone: new Date().toISOString().slice(0, 10) > until.slice(0, 10),
  };
}

/** "Events for November 1 are kept until December 9", or "were" once that day is past. */
export function keptWords(day: string, kept: { until: string; gone: boolean }): string {
  return `Events for ${dayWords(day)} ${kept.gone ? "were" : "are"} kept until ${dayWords(kept.until)}`;
}

/** A link's click: opens in the app, unless a modifier asks the browser for a new tab. */
export function follow(place: Place) {
  return (e: MouseEvent) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    place.open();
  };
}
