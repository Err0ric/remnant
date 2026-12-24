import type { AddressSpan, AiActivityRow } from "@/lib/api";

const KIND: Record<AddressSpan["kind"], string> = {
  vpn: "GlobalProtect login",
  userid: "User-ID",
  logon: "Logon",
  dhcp: "DHCP lease",
  signin: "Company sign-in",
};

/** "Oct 9, 9:02 AM": the app's time format, as `When` shows it. */
export function clock(iso: string): string {
  return new Date(iso).toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

const day = (iso: string) =>
  new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric" });
const hour = (iso: string) =>
  new Date(iso).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });

/** "Oct 9, 9:02 AM to 9:40 AM": a stretch of time in the app's format, its day said once. */
export function clockSpan(from: string, to: string): string {
  if (clock(from) === clock(to)) return clock(to);
  if (day(from) !== day(to)) return `${clock(from)} to ${clock(to)}`;
  return `${day(from)}, ${hour(from)} to ${hour(to)}`;
}

/** What was not seen when an end is assumed: a lease's end, else a sign-out. */
const endWord = (kind: AddressSpan["kind"]) => (kind === "dhcp" ? "end" : "sign-out");

/** One match in words, in three parts: the kind and start, what it gave, and whether its
 * end was assumed (D107 C1): "GlobalProtect login Oct 9, 9:02 AM", "alice on LAPTOP-A",
 * " (no sign-out seen, assumed until Oct 9, 9:02 PM)". */
export function matchParts(s: AddressSpan): { head: string; what: string; end: string } {
  const what =
    s.kind === "dhcp"
      ? `${s.machine ?? "a machine"}${s.mac ? ` (MAC ${s.mac})` : ""}`
      : s.kind === "signin"
        ? `${s.person} on ${s.machine}`
        : [s.person, s.machine].filter(Boolean).join(" on ");
  const end =
    s.capped && s.end ? ` (no ${endWord(s.kind)} seen, assumed until ${clock(s.end)})` : "";
  return { head: `${KIND[s.kind]} ${clock(s.start)}`, what, end };
}

/** Words: text, times the page shows in its own format with UTC on hover (`When`), and
 * ids it sets in mono (a source). */
export type Words = (string | { at: string } | { id: string })[];

/** Words as one line of text, for a hover: times in the app's format. */
export function sentence(words: Words): string {
  return words.map((w) => (typeof w === "string" ? w : "at" in w ? clock(w.at) : w.id)).join("");
}

/** How a person was matched to an address: an AI usage row's (`AiActivityRow`) or one
 * span of the address page's card (`AddressSpan`, its kind as `how`). */
export interface Held {
  how: NonNullable<AiActivityRow["how"]> | AddressSpan["kind"];
  at?: string | null;
  source?: string | null;
  assumed?: boolean;
  assumed_until?: string | null;
  older?: boolean;
}

const OWN = { firewall: "Named in the firewall's log", log: "Named on the log line" };

/** How a person was matched, in the one set of words for it (ADR-0048 L1, L2, L4): the
 * AI usage label's sentence and each line of the address page's "Who had this address
 * at" card. "by User-ID at <time> (fw), no sign-out seen, assumed until <time>", "Named
 * on the log line (proxy)". */
export function heldWords(m: Held): Words {
  const src: Words = m.source ? [" (", { id: m.source }, ")"] : [];
  if (m.how === "firewall" || m.how === "log") return [OWN[m.how], ...src];
  const kind = m.how === "logon" || m.how === "signin" ? KIND[m.how].toLowerCase() : KIND[m.how];
  const out: Words = [`by ${kind}`, ...(m.at ? [" at ", { at: m.at }] : []), ...src];
  if (m.assumed && m.assumed_until)
    out.push(`, no ${endWord(m.how)} seen, assumed until `, { at: m.assumed_until });
  if (m.older) out.push(", more than an hour before this use");
  return out;
}

// The cell's word where the span's own is too long beside a name (else `KIND`).
const SHORT: Partial<Record<Held["how"], string>> = {
  firewall: "Firewall log",
  log: "Log line",
  vpn: "GlobalProtect",
  signin: "Sign-in",
};

const WHY: Record<NonNullable<AiActivityRow["reason"]>, string> = {
  handover: "the address changed hands in this hour",
  partial: "the mapping covers part of this hour",
  several: "several people signed in on this machine",
};

const people = (n: number) => `${n.toLocaleString()} ${n === 1 ? "person" : "people"}`;

/** How an AI usage Activity by hour row's person was found (ADR-0048 L1, L2, L4, L5): a
 * short word for the cell ("User-ID", "Possible: 2 people") and the whole sentence for
 * its hover, naming the source: "Attributed by User-ID at <time> (fw), no sign-out seen,
 * assumed until <time>", "Possible: alice or bob; the address changed hands in this
 * hour". Without View people in AI usage the server sends no possible names: "Possible:
 * 2 people; ...". None for a row not matched, or a row of another kind. */
export function rowMatch(r: AiActivityRow): { short: string; words: Words } | null {
  if (r.level === "possible") {
    const names = r.possible ?? [];
    const n = Math.max(r.possible_count ?? 0, names.length);
    const short = `Possible: ${people(n)}`;
    const why = r.reason ? `; ${WHY[r.reason]}` : "";
    if (!names.length) return { short, words: [`${short}${why}`] };
    const list = names.map((p, i) => (i ? (i === names.length - 1 ? " or " : ", ") : "") + p);
    const more = n > names.length ? ` and ${n - names.length} more` : "";
    return { short, words: [`Possible: ${list.join("")}${more}${why}`] };
  }
  if (r.level !== "attributed" || !r.how) return null;
  const held = heldWords({ ...r, how: r.how });
  if (r.how === "firewall" || r.how === "log") return { short: SHORT[r.how] ?? "", words: held };
  return { short: SHORT[r.how] ?? KIND[r.how], words: ["Attributed ", ...held] };
}
