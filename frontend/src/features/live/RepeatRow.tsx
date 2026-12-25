import { ChevronDown, ChevronRight } from "lucide-react";
import type { ReactNode } from "react";
import { EntityLink } from "@/components/EntityLink";
import { cn } from "@/lib/cn";
import { localSeconds } from "@/lib/localTime";
import type { Repeats } from "./repeats";

const NAMED = 5;
const num = (n: number) => n.toLocaleString("en-US");
const many = (n: number, one: string) => `${num(n)} ${one}${n === 1 ? "" : "s"}`;
const sum = (of: { n: number }[]) => of.reduce((all, x) => all + x.n, 0);
const unique = (names: string[]) => [...new Set(names)].filter(Boolean);

/** Where repeats came from: their host, or the source of lines that name none. */
const place = (r: Repeats) => r.host || r.source;

/** What repeats, in words: each host with its count, or for one host each line with its own.
 * Hosts keep their order, so the row does not change places in itself every second. */
function says(repeats: Repeats[]): { of: string; named: string } {
  const places = unique(repeats.map(place)).sort();
  const lines = repeats.flatMap((r) => r.lines);
  const parts =
    places.length > 1
      ? places.map((p) => `${p} ${num(sum(repeats.filter((r) => place(r) === p)))}`)
      : lines.sort((a, b) => b.n - a.n).map((l) => `${l.label} ${num(l.n)}`);
  const more = parts.length - NAMED;
  return {
    of: places.length > 1 ? "" : ` of ${many(lines.length, "line")}`, // hosts have a column
    named: `${parts.slice(0, NAMED).join(", ")}${more > 0 ? `, ${num(more)} more` : ""}`,
  };
}

interface RepeatRowProps {
  /** One for each host and kind; never empty. */
  repeats: Repeats[];
  /** The list's columns, and their widths. */
  template: string;
  columns: string[];
  /** How much of the list is in view, for the opened row. */
  width: number | null;
  /** The name of the column that says what happened. */
  what: string;
  open: boolean;
  onOpen: (open: boolean) => void;
}

/** What repeats all the time, one quiet row for all of it above the list, in its columns, so
 * events start right under it however many hosts there are; opened, each host's lines with
 * their counts. */
export function RepeatRow(props: RepeatRowProps) {
  const { repeats, template, columns, width, what, open, onOpen } = props;
  const n = sum(repeats);
  const { of, named } = says(repeats);
  const [sources, kinds, hosts] = [
    unique(repeats.map((r) => r.source)),
    unique(repeats.map((r) => r.kind)),
    unique(repeats.map((r) => r.host)),
  ];
  const users = unique(repeats.flatMap((r) => r.users));
  const address = repeats.every((r) => r.address === repeats[0]?.address) && repeats[0]?.address;
  const only = (names: string[], one: string) =>
    names.length > 1 ? (
      <span className="font-sans" title={names.join(", ")}>
        {many(names.length, one)}
      </span>
    ) : null;
  const cellOf = (column: string): ReactNode => {
    if (column === "time") return <span className="font-sans">Last minute</span>;
    if (column === "severity_id") return <span className="font-sans">Routine</span>;
    if (column === "source_id") return only(sources, "source") ?? sources[0];
    if (column === what) return only(kinds, "kind") ?? kinds[0];
    if (column === "device_hostname" && hosts[0])
      return only(hosts, "host") ?? <EntityLink kind="host" value={hosts[0]} />;
    if (column === "actor_user_name" && users[0]) return only(users, "user") ?? users[0];
    if (column === "src_endpoint_ip" && address) return <EntityLink kind="ip" value={address} />;
    if (column === "message")
      return (
        <span className="font-sans text-base" title={named}>
          <b className="font-semibold text-text">{num(n)} repeats</b>
          {of}: {named}
        </span>
      );
    return "·";
  };
  return (
    <>
      <div
        role="row"
        tabIndex={0}
        aria-level={1}
        aria-expanded={open}
        data-repeats={n}
        onClick={() => onOpen(!open)}
        onKeyDown={(e) => {
          if (e.target !== e.currentTarget || (e.key !== "Enter" && e.key !== " ")) return;
          e.preventDefault();
          onOpen(!open);
        }}
        style={{ gridTemplateColumns: template }}
        className={cn(
          "grid min-h-row w-full cursor-pointer items-center border-b border-border bg-surface-expand px-3.5 text-left font-mono text-sm text-text-secondary hover:bg-row-selected focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring",
          open && "bg-row-selected",
        )}
      >
        <span aria-hidden className="text-text-muted">
          {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        </span>
        {columns.map((c) => (
          <span role="gridcell" key={c} className="truncate pr-4">
            {cellOf(c)}
          </span>
        ))}
      </div>
      {open ? (
        <div
          role="row"
          aria-level={2}
          className="sticky left-0 border-b border-border bg-surface-expand py-2 pl-11 pr-3.5 text-sm"
          style={width ? { width } : undefined}
        >
          <div role="gridcell" className="space-y-2">
            {repeats.map((r) => (
              <RepeatLines key={r.key} of={r} named={repeats.length > 1} />
            ))}
          </div>
        </div>
      ) : null}
    </>
  );
}

/** One host's lines of one kind, under their name when there is more than one such list. */
function RepeatLines({ of: r, named }: { of: Repeats; named: boolean }) {
  const lines = many(r.lines.length, "line");
  return (
    <section>
      {named ? (
        <p className="py-1 text-text-secondary">
          {r.host ? (
            <EntityLink kind="host" value={r.host} />
          ) : (
            <span className="font-mono">{r.source}</span>
          )}
          {`, ${r.kind}: `}
          <b className="font-semibold text-text">{num(r.n)} repeats</b> of {lines}
        </p>
      ) : null}
      <ul aria-label={`What repeats${named ? ` on ${place(r)}, ${r.kind}` : ""}`}>
        {r.lines.map((l) => (
          <li key={`${l.who} ${l.message}`} className="flex gap-4 py-1">
            <span className="w-10 shrink-0 text-right font-semibold tabular-nums">{num(l.n)}</span>
            <span className="shrink-0 text-text-secondary">
              last at {localSeconds(new Date(l.t))}
            </span>
            <span
              className="max-w-60 shrink-0 truncate font-mono text-text-secondary"
              title={l.who}
            >
              {l.who}
            </span>
            {/* `anywhere`, not `break-words`: a token of 300 letters must not widen the list. */}
            <span className="min-w-0 [overflow-wrap:anywhere]">{l.message}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
