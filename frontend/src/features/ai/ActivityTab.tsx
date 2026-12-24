import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Card } from "@/components/Card";
import { EmptyState } from "@/components/EmptyState";
import { FilterBar, type Facet } from "@/components/FilterBar";
import { InlineError } from "@/components/InlineError";
import { Skeleton } from "@/components/Skeleton";
import { When } from "@/components/When";
import { TrendChart, TrendLegend } from "@/features/dashboard/TrendChart";
import { KIND_LABEL } from "./rowKinds";
import { ApiError, api, type AiActivity, type AiActivityRow, type AiStatus } from "@/lib/api";
import { cn } from "@/lib/cn";
import { StateNotice } from "@/components/StateNotice";
import { NAMES_HIDDEN, NEEDS_VIEW_PEOPLE } from "@/features/alerts/kinds";
import { EntityLink } from "@/components/EntityLink";
import { kindOf } from "@/features/investigate/entityKind";
import { devicesNote, openDrill } from "@/lib/drill";
import { fragmentValues, setFragment, useSection } from "@/lib/route";
import type { PageTime } from "@/lib/timeChoice";
import { MatchLabel } from "./MatchLabel";
import { ServiceDonut } from "./ServiceDonut";
import { useAiActivity } from "./useAiActivity";
import { SessionDetail } from "./SessionDetail";
import { Recalculating } from "@/components/Recalculating";
import { StatusBadge, STATUS_LABEL } from "./StatusBadge";

const PAGE = 50;
// The server's word for a masked person with no machine (D242): text, never a link.
const HIDDEN = "Hidden";
// Shown by the Service column's status badge, so not again as chips; the score's hover
// still lists their points.
const STATUS_FLAGS = new Set(["not_approved", "unreviewed"]);
const STATUSES: AiStatus[] = ["approved", "unreviewed", "not_approved"];
// Shown, never scored (D188, D284, ADR-0056 row 6).
const CHIP_LABEL: Record<string, string> = {
  personal_account: "Personal account",
  blocked: "Blocked or failed call",
  jailbreak: "Jailbreak flagged",
  xpia: "Cross-prompt injection flagged",
  files_uploaded: "Files uploaded",
  // An AI detection's alert on this row (ADR-0055 row 4); rules 1 and 2 are the two above.
  copilot_label: "Labeled file read",
  copilot_connector: "Unapproved connector",
  mcp_failures: "Failures after an MCP call",
  session_tokens: "Excessive tokens",
};
const CHIP =
  "whitespace-nowrap rounded-badge border border-border px-1.5 py-px text-xs text-text-secondary";
// Filters kept in the address beside the page's time (DESIGN.md 6.0).
type Key = "svc" | "status" | "kind" | "match" | "flagged" | "page" | "open";

interface ActivityTabProps {
  time: PageTime;
}

const dayLabel = (day: string) =>
  new Date(`${day}T12:00:00Z`).toLocaleDateString("en-US", { month: "short", day: "numeric" });

const dayOf = (iso: string) =>
  new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric" });

/** Whether the server read less than the time chosen (at most 90 days, ADR-0054 row 3). */
function shorter(time: PageTime, data: AiActivity): boolean {
  const asked = time.bounds().start;
  return !asked || Date.parse(data.start) - Date.parse(asked) > 60_000;
}

const say = (n: number, one: string, many: string) =>
  `${n.toLocaleString()} ${n === 1 ? one : many}`;

/** The table's filters: one rule for the rows it lists and for the counts of them. */
interface Filters {
  svc: string;
  status: string;
  kind: string;
  match: string;
  flagged: boolean;
}

const NO_FILTERS: Filters = { svc: "", status: "", kind: "", match: "", flagged: false };

const keeps = (r: AiActivityRow, f: Filters) =>
  (!f.svc || r.service_id === f.svc) &&
  (!f.status || r.status === f.status) &&
  (!f.kind || r.kind === f.kind) &&
  (!f.match || r.level === f.match) &&
  (!f.flagged || r.score > 0);

/** AI usage Activity (ADR-0054, D283): three panels and one table of scored rows, every
 * number from the server's one answer; nothing is recounted here. */
export function ActivityTab({ time }: ActivityTabProps) {
  const section = useSection();
  const frag = fragmentValues(section);
  const get = (k: Key) => frag.get(k) ?? "";
  const set = (patch: Partial<Record<Key, string>>) => {
    const to = fragmentValues(section);
    for (const [k, v] of Object.entries(patch)) {
      if (v) to.set(k, v);
      else to.delete(k);
    }
    if (!("page" in patch)) to.delete("page");
    setFragment(to.toString());
  };
  const q = useAiActivity(time);
  const [drillError, setDrillError] = useState<string | null>(null);
  // Claude account tiers for the open session's pane (the server masks them without View
  // people in AI usage, D242: then no lookup).
  const accounts = useQuery({
    queryKey: ["agent-accounts", "activity", ...time.key],
    queryFn: () => api.agentAccounts(30, time.bounds()),
    enabled: Boolean(get("open")),
  });
  const data = q.data;
  const svc = get("svc");
  const status = get("status");
  const kind = get("kind");
  const match = get("match");
  const flagged = get("flagged") === "1";
  const rows = useMemo(
    () => (data?.rows ?? []).filter((r) => keeps(r, { svc, status, kind, match, flagged })),
    [data, svc, status, kind, match, flagged],
  );
  // The page in the address, kept inside the rows there are (a shorter time has fewer).
  const page = Math.min(
    Math.max(0, Number(get("page") || 0)),
    Math.max(0, Math.ceil(rows.length / PAGE) - 1),
  );
  const shown = rows.slice(page * PAGE, page * PAGE + PAGE);
  const open = get("open");
  const services = useMemo(() => {
    const seen = new Map<string, string>();
    for (const r of data?.rows ?? []) seen.set(r.service_id, r.service);
    return [...seen].sort((a, b) => a[1].localeCompare(b[1]));
  }, [data]);
  const facets: Facet[] = [
    {
      name: "Service",
      value: svc,
      options: [{ id: "", label: "All" }, ...services.map(([id, name]) => ({ id, label: name }))],
      onChange: (v) => set({ svc: v }),
      // Each facet is as wide as its chosen value, mostly "All", not its longest option.
      fit: "value",
    },
    {
      name: "Status",
      value: status,
      options: [
        { id: "", label: "All" },
        ...STATUSES.map((s) => ({ id: s, label: STATUS_LABEL[s] })),
      ],
      onChange: (v) => set({ status: v }),
      fit: "value",
    },
    {
      name: "Kind",
      value: kind,
      options: [
        { id: "", label: "All" },
        { id: "session", label: KIND_LABEL.session },
        { id: "hourly", label: KIND_LABEL.hourly },
        { id: "copilot", label: KIND_LABEL.copilot },
        { id: "browser", label: KIND_LABEL.browser },
      ],
      onChange: (v) => set({ kind: v }),
      fit: "value",
    },
    // Only while there are rows it can list (ADR-0048 C6): the Services panel's possible
    // line opens it.
    ...(data?.possible_rows || match
      ? [
          {
            name: "Match",
            value: match,
            options: [
              { id: "", label: "All" },
              { id: "possible", label: "Possible" },
            ],
            onChange: (v: string) => set({ match: v }),
            fit: "value" as const,
          },
        ]
      : []),
  ];
  const isDefault = !svc && !status && !kind && !match && !flagged;
  if (q.isError)
    return (
      <InlineError
        what="AI usage activity"
        error={q.error}
        onRetry={() => void q.refetch()}
        retrying={q.isFetching}
      />
    );
  return (
    <div className="flex flex-col gap-3">
      {data && shorter(time, data) ? (
        <p className="text-sm text-text-muted">
          Activity shows at most 90 days: {dayOf(data.start)} to {dayOf(data.end)}
        </p>
      ) : null}
      <Recalculating on={data?.recalculating} />
      {data?.rows.some((r) => r.masked) ? <StateNotice>{NAMES_HIDDEN}</StateNotice> : null}
      <div className="grid gap-3 lg:grid-cols-3">
        <Card
          title="Use over time"
          level="panel"
          note={
            data?.panels_cut
              ? "per day; too much to read at once, so counts are partial"
              : "per day"
          }
        >
          {data ? <UseOverTime data={data} /> : <Skeleton label="use over time" block="h-40" />}
        </Card>
        <Card
          title="Services"
          level="panel"
          note="events, top 6"
          about={data ? servicesCounted(data) : undefined}
        >
          {data ? (
            data.services.length ? (
              <div className="px-3 py-2">
                <ServiceDonut
                  slices={data.services.map((s) => ({
                    key: s.service_id ?? "",
                    label: s.name,
                    value: s.events,
                    people: s.people,
                    devices: s.devices,
                  }))}
                  summary={`Events by service: ${data.services
                    .map((s) => `${s.name} ${s.events.toLocaleString()}`)
                    .join(", ")}`}
                  onPick={(key) => set({ svc: key })}
                />
                <CopilotNote data={data} />
                {/* Every other filter off, so the table lists exactly the rows counted. */}
                <PossibleNote
                  data={data}
                  onPick={() =>
                    set({ match: "possible", svc: "", status: "", kind: "", flagged: "" })
                  }
                />
              </div>
            ) : (
              <EmptyState kind="default-empty" title="No AI use in this time." />
            )
          ) : (
            <Skeleton label="services" block="h-32" />
          )}
        </Card>
        <Card title="Approval" level="panel" note="services, people, devices not matched">
          {data ? (
            <Approval data={data} onPick={(s) => set({ status: s })} />
          ) : (
            <Skeleton label="approval" block="h-24" />
          )}
        </Card>
      </div>
      <div className={cn("grid gap-3", open && "lg:grid-cols-[minmax(0,7fr)_minmax(0,5fr)]")}>
        <Card
          title="Use by person and service"
          about={data ? howCounted(data) : undefined}
          note={data?.cut ? cutNote(data) : undefined}
        >
          <div className="px-3 pt-2">
            <FilterBar
              label="Filter activity"
              facets={facets}
              state={{
                label: "Rows",
                value: flagged ? "flagged" : "all",
                options: [
                  { id: "all", label: "All" },
                  { id: "flagged", label: "Flagged only" },
                ],
                onChange: (v) => set({ flagged: v === "flagged" ? "1" : "" }),
              }}
              count={
                data ? `${data.cut ? "In the list: " : ""}${countWords(rows, data.rows)}` : null
              }
              isDefault={isDefault}
              onReset={() => set({ svc: "", status: "", kind: "", match: "", flagged: "" })}
            />
          </div>
          {drillError ? (
            <p role="alert" className="px-3 py-1 text-sm text-danger">
              {drillError}
            </p>
          ) : null}
          {!data ? (
            <Skeleton label="activity rows" rows={8} header />
          ) : rows.length === 0 ? (
            <EmptyState kind="default-empty" title="No rows match." />
          ) : (
            <Table
              data={data}
              rows={shown}
              open={open}
              onOpen={(r) => {
                setDrillError(null);
                if (r.kind === "session" && r.session_id)
                  set({ open: r.session_id, page: get("page") });
                else
                  openRow(r).catch((e: unknown) =>
                    setDrillError(e instanceof ApiError ? e.message : "Could not open its events."),
                  );
              }}
            />
          )}
          {rows.length > PAGE ? (
            <div className="flex items-center justify-end gap-2 border-t border-border px-3 py-2 text-sm">
              <span className="text-text-secondary">
                {page * PAGE + 1} to {Math.min(rows.length, (page + 1) * PAGE)} of{" "}
                {rows.length.toLocaleString()}
              </span>
              <button
                type="button"
                disabled={page === 0}
                onClick={() => set({ page: String(page - 1) })}
                className="h-8 rounded border border-border-strong px-3 disabled:opacity-50"
              >
                Previous
              </button>
              <button
                type="button"
                disabled={(page + 1) * PAGE >= rows.length}
                onClick={() => set({ page: String(page + 1) })}
                className="h-8 rounded border border-border-strong px-3 disabled:opacity-50"
              >
                Next
              </button>
            </div>
          ) : null}
        </Card>
        {open ? (
          <section
            aria-label="The open session"
            className="min-w-0 rounded-card border border-border bg-surface lg:sticky lg:top-12"
          >
            <SessionDetail
              key={open}
              id={open}
              newMcp={undefined}
              account={(email) =>
                email && !accounts.data?.masked && !(data?.rows ?? []).some((r) => r.masked)
                  ? accounts.data?.rows.find((a) => a.email === email.toLowerCase())
                  : undefined
              }
              onBack={() => set({ open: "", page: get("page") })}
            />
          </section>
        ) : null}
      </div>
    </div>
  );
}

/** "3 sessions · 423 Activity by hour rows · 12 Copilot conversations · 5 browser sessions": what
 * the table lists, by kind; Copilot and Browser only when the answer has any. */
function countWords(rows: AiActivityRow[], all: AiActivityRow[]): string {
  const n = (k: AiActivityRow["kind"]) => rows.filter((r) => r.kind === k).length;
  const parts: [AiActivityRow["kind"], string][] = [
    ["session", say(n("session"), "session", "sessions")],
    ["hourly", say(n("hourly"), "Activity by hour row", "Activity by hour rows")],
    ["copilot", say(n("copilot"), "Copilot conversation", "Copilot conversations")],
    ["browser", say(n("browser"), "browser session", "browser sessions")],
  ];
  // Kinds the answer has; a kind the filters leave empty is left out, unless all are.
  const optional = new Set<AiActivityRow["kind"]>(["copilot", "browser"]);
  const had = parts.filter(([k]) => !optional.has(k) || all.some((r) => r.kind === k));
  const shown = had.filter(([k]) => n(k) > 0);
  return (shown.length ? shown : had).map(([, w]) => w).join(" · ");
}

/** The (i) of the table: the flags and their points, what a row is, the hours in force. */
function howCounted(data: AiActivity): string {
  const points = Object.entries(data.points)
    .map(([k, p]) => `${data.labels[k] ?? k} ${p}`)
    .join(", ");
  return (
    `Score: the points of a row's flags (${points}). It orders the rows only and raises ` +
    "nothing. A Session is one Claude Code session from the hooks plugin. Activity by hour is " +
    "one person's (or device's) use of one service, split where 30 minutes pass with none; " +
    "it is read from hourly totals, so a gap inside one hour is not seen. A Copilot " +
    "conversation is one Microsoft 365 Copilot thread of one person in one app; Microsoft's " +
    "jailbreak and cross-prompt injection marks are shown and not scored. A browser session is one " +
    "person's (or device's) use of one AI website as the browser extension reported it, from " +
    "its visits' own start and end, a new session where 30 minutes pass with none: active time, prompts, uploads, and pastes as counts, never " +
    "what was typed or the files; it is kept apart from DNS, proxy, and firewall rows and is " +
    "not counted in the panels above, which count the same visits from those rows. First seen: the " +
    "service's first use ever falls in this time. Volume outlier: the last active day has over " +
    "3 times the person's usual daily events for that service, at least 20. A row can get this " +
    "flag only if that person used that service on at least 7 days in the 30 days before, and " +
    "those days are still stored. " +
    `After hours: any activity outside ${data.hours}.`
  );
}

/** The table's note when it lists only the newest rows of the range; the panels and every
 * count above still cover all of them (owner, 2026-12-06). It counts the same `data.rows` the
 * filter row's count by kind does, so both name them rows. */
function cutNote(data: AiActivity): string {
  return `Top risks are from the newest ${data.rows.length.toLocaleString()} of ${say(data.total_rows, "row", "rows")}`;
}

/** An Activity by hour row's, a Copilot conversation's, or a Browser row's own events in Logs,
 * from SQL the server builds for it. */
async function openRow(r: AiActivityRow) {
  const d = await api.aiActivityDrill(r);
  // The server names at most 50 addresses and 50 machines a row was read from; Logs then
  // shows those rows' events only, and the origin line says so.
  const some = r.seen_cut ? " (its first 50 addresses and machines)" : "";
  openDrill({
    sql: d.sql,
    from: d.start,
    to: d.end,
    origin: `AI usage > Activity > ${r.service}${some}`,
    note: r.kind === "browser" ? devicesNote(r.machines.length) : undefined,
  });
}

function UseOverTime({ data }: { data: AiActivity }) {
  const days = data.days;
  const sum = (k: "events" | "flagged") => days.reduce((n, d) => n + d[k], 0);
  const series = [
    { key: "events", label: "Events", values: days.map((d) => d.events), color: "series-ice" },
    { key: "people", label: "People", values: days.map((d) => d.people), color: "series-graphite" },
    {
      key: "flagged",
      label: "Flagged sessions and hours",
      values: days.map((d) => d.flagged),
      color: "series-neutral",
    },
  ];
  const before = days.map((d) => d.before);
  return (
    <div className="px-3 py-2">
      <TrendChart
        title="Use over time"
        bare
        series={series}
        previous={
          before.some((n) => n > 0)
            ? { label: "Events, the time before", values: before }
            : undefined
        }
        pointLabel={(i) => dayLabel(days[i]?.day ?? "")}
        axisLabel={(i) => dayLabel(days[i]?.day ?? "")}
        summary={`AI use per day over ${days.length} days: ${sum("events").toLocaleString()} events, ${sum("flagged").toLocaleString()} flagged`}
        height={140}
        legend={
          <TrendLegend
            items={[
              ...series.map((s) => ({ label: s.label, color: s.color })),
              ...(before.some((n) => n > 0)
                ? [{ label: "Events, the time before", dashed: true }]
                : []),
            ]}
          />
        }
      />
    </div>
  );
}

/** The Copilot slice, when the donut shows one and the table lists its conversations: the
 * slice counts events (its interactions, `COPILOT_USE`, and the DNS, proxy, and other events
 * that name its sites) while the table counts conversations. */
function copilotSlice(data: AiActivity) {
  const ids = new Set(data.rows.filter((r) => r.kind === "copilot").map((r) => r.service_id));
  return data.services.find((s) => s.service_id !== null && ids.has(s.service_id));
}

/** One line under the donut; the whole of it is in the card's (i). */
function CopilotNote({ data }: { data: AiActivity }) {
  if (!copilotSlice(data)) return null;
  return (
    <p data-copilot-note="" className="mt-2 text-xs text-text-secondary">
      Copilot counts events, not the table&apos;s conversations
    </p>
  );
}

interface PossibleNoteProps {
  data: AiActivity;
  onPick: () => void;
}

/** "4 rows possible" (ADR-0048 C6): Activity by hour rows whose person is only possible,
 * counted by the server over the whole range apart from people and devices; it lists them in
 * the table. When the table lists only the newest rows, "12 rows possible, 3 in the list":
 * the 3 are the rows the link lists, by the table's own filter rule. */
function PossibleNote({ data, onPick }: PossibleNoteProps) {
  if (!data.possible_rows) return null;
  const listed = data.rows.filter((r) => keeps(r, { ...NO_FILTERS, match: "possible" })).length;
  return (
    <p className="mt-2 text-xs">
      <button
        type="button"
        onClick={onPick}
        title="List the rows whose person is only possible"
        className="text-accent-text hover:underline"
      >
        {say(data.possible_rows, "row", "rows")} possible
        {data.cut && listed < data.possible_rows ? `, ${listed.toLocaleString()} in the list` : ""}
      </button>
    </p>
  );
}

/** The Services card's (i). */
function servicesCounted(data: AiActivity): string {
  const slice = copilotSlice(data);
  return (
    "Events per service in this time: the top 6, the rest as Other. People and devices not matched " +
    "to a person are said apart, never added together. A row whose person is only possible " +
    "counts as its device, never as a person, and such rows are counted on their own line. " +
    "Browser extension records are not " +
    "counted here; the same visits are counted from DNS, proxy, or firewall rows." +
    (slice
      ? ` ${slice.name} counts its Copilot interactions and the DNS, proxy, and other events ` +
        "that name its sites; the table below counts its conversations."
      : "")
  );
}

interface ApprovalProps {
  data: AiActivity;
  onPick: (status: AiStatus) => void;
}

function Approval({ data, onPick }: ApprovalProps) {
  return (
    <table className="w-full text-sm">
      <thead>
        <tr className="border-b border-border text-text-secondary">
          <th className="px-3 py-2 text-left">Status</th>
          <th className="px-3 py-2 text-right">Services</th>
          <th className="px-3 py-2 text-right">People</th>
          <th
            className="px-3 py-2 text-right"
            title="Devices not matched to a person; a device with a person counts under People"
          >
            Devices not matched
          </th>
        </tr>
      </thead>
      <tbody>
        {STATUSES.map((s) => (
          <tr key={s} className="border-b border-border last:border-0">
            <td className="px-3 py-1.5">
              <button type="button" onClick={() => onPick(s)} className="hover:underline">
                <StatusBadge status={s} />
              </button>
            </td>
            <td className="px-3 py-1.5 text-right font-mono tabular-nums">
              {data.approval[s].services.toLocaleString()}
            </td>
            <td className="px-3 py-1.5 text-right font-mono tabular-nums">
              {data.approval[s].people.toLocaleString()}
            </td>
            <td className="px-3 py-1.5 text-right font-mono tabular-nums">
              {data.approval[s].devices.toLocaleString()}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

interface TableProps {
  data: AiActivity;
  rows: AiActivityRow[];
  open: string;
  onOpen: (r: AiActivityRow) => void;
}

const TH = "px-3 py-2 text-left";

/** Whether a row opens anything: a session its pane, a Copilot conversation its thread's
 * events, a Browser row its devices' records, an hourly row its events (which need an
 * address or a machine to find). */
function opens(r: AiActivityRow): boolean {
  if (r.kind === "session") return Boolean(r.session_id);
  if (r.kind === "copilot") return Boolean(r.thread_id);
  if (r.kind === "browser") return r.machines.length > 0;
  return r.addresses.length + r.machines.length > 0;
}

// What a row's Activity number counts, one and many, and what its control opens.
const OPEN_WORDS: Record<AiActivityRow["kind"], [string, string, string]> = {
  session: ["tool call", "tool calls", "open the session"],
  hourly: ["event", "events", "open in Logs"],
  copilot: ["interaction", "interactions", "open in Logs"],
  browser: ["record", "records", "open in Logs"],
};

/** "1 event: open in Logs", "4 events: open in Logs": the open control's name for a screen
 * reader, its visible text being the number alone. */
function openWords(r: AiActivityRow): string {
  const [one, many, open] = OPEN_WORDS[r.kind];
  return `${say(r.activity, one, many)}: ${open}`;
}

const kb = (bytes: number) =>
  bytes < 1024 * 1024
    ? `${bytes > 0 ? Math.max(1, Math.round(bytes / 1024)).toLocaleString() : 0} KB`
    : `${(bytes / (1024 * 1024)).toFixed(1)} MB`;

/** A Browser row's counts as text chips (ADR-0056 row 6): active time, prompts, uploads, and
 * pastes; never what was typed or the files' names. */
function browserCounts(r: AiActivityRow): string[] {
  const out: string[] = [];
  if (r.active_seconds) out.push(`${Math.max(1, Math.round(r.active_seconds / 60))} min active`);
  if (r.prompts)
    out.push(
      `${say(r.prompts, "prompt", "prompts")}, ${say(r.prompt_chars ?? 0, "character", "characters")}`,
    );
  if (r.uploads) out.push(`${say(r.uploads, "upload", "uploads")}, ${kb(r.upload_bytes ?? 0)}`);
  if (r.pastes)
    out.push(
      `${say(r.pastes, "paste", "pastes")}, ${say(r.paste_chars ?? 0, "character", "characters")}`,
    );
  return out;
}

/** The person (a link to their page), or the machine that stands in for them (masked,
 * D242) or for no one; "Hidden" and an empty cell stay plain text. */
function Who({ r }: { r: AiActivityRow }) {
  if (r.person && !r.masked) return <EntityLink kind="user" value={r.person} />;
  const device = (r.masked ? r.person : null) ?? r.device;
  if (device === HIDDEN)
    return (
      <span className="text-text-muted" title={NEEDS_VIEW_PEOPLE}>
        {HIDDEN}
      </span>
    );
  if (!device) return <>·</>;
  return <EntityLink kind={kindOf(device) ?? "host"} value={device} />;
}

/** With the session pane open beside it, Kind and Source are left out (the pane says both),
 * so no column is pushed off the right edge. */
function Table({ data, rows, open, onOpen }: TableProps) {
  const wide = !open;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-border text-text-secondary">
            <th className={cn(TH, "text-right")}>Score</th>
            <th className={TH}>Person or device</th>
            <th className={TH}>Service</th>
            {wide ? <th className={TH}>Kind</th> : null}
            <th className={cn(TH, "text-right")}>Activity</th>
            <th className={TH}>Flags</th>
            <th className={TH}>Last active</th>
            {wide ? <th className={TH}>Source</th> : null}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr
              key={r.key}
              aria-selected={r.session_id === open && r.kind === "session"}
              className="border-b border-border last:border-0 hover:bg-surface-head aria-selected:bg-row-selected"
            >
              <td
                className="px-3 py-1.5 text-right font-mono tabular-nums"
                title={
                  r.flags.length
                    ? r.flags.map((f) => `${data.labels[f] ?? f} ${data.points[f] ?? 0}`).join(", ")
                    : "No flags"
                }
              >
                {r.score}
              </td>
              {/* From 1400px, room for a name and how it was found on one line. Narrower, the
                  column keeps its old width so the table fits (F54), and a label that does not
                  fit beside the name goes under it. */}
              <td className="min-w-48 max-w-64 break-all px-3 py-1.5 font-mono min-[1400px]:min-w-60">
                <span className="flex flex-wrap items-baseline gap-x-2 min-[1400px]:flex-nowrap">
                  <span className="min-w-0">
                    <Who r={r} />
                  </span>
                  {r.kind === "hourly" ? <MatchLabel r={r} /> : null}
                </span>
              </td>
              <td className="px-3 py-1.5">
                <span className="flex flex-wrap items-center gap-x-2">
                  {r.app_host ? `${r.service} · ${r.app_host}` : r.service}
                  <StatusBadge status={r.status} />
                </span>
              </td>
              {wide ? (
                <td className="whitespace-nowrap px-3 py-1.5">{KIND_LABEL[r.kind]}</td>
              ) : null}
              <td className="px-3 py-1.5 text-right font-mono tabular-nums">
                {opens(r) ? (
                  <button
                    type="button"
                    onClick={() => onOpen(r)}
                    aria-label={openWords(r)}
                    title={
                      r.kind === "session"
                        ? "Open the session"
                        : r.kind === "browser"
                          ? "Open its records in Logs"
                          : "Open its events in Logs"
                    }
                    className="text-accent-text hover:underline"
                  >
                    {r.activity.toLocaleString()}
                  </button>
                ) : (
                  r.activity.toLocaleString()
                )}
              </td>
              <td className="min-w-64 px-3 py-1.5">
                <span className="flex flex-wrap gap-1">
                  {r.flags
                    .filter((f) => !STATUS_FLAGS.has(f))
                    .map((f) => (
                      <span
                        key={f}
                        className={cn(
                          "whitespace-nowrap rounded-badge border px-1.5 py-px text-xs",
                          f === "not_approved" ? "border-warn text-warn" : "border-border-strong",
                        )}
                      >
                        {data.labels[f] ?? f}
                      </span>
                    ))}
                  {r.chips.map((c) => (
                    <span key={c} className={CHIP}>
                      {CHIP_LABEL[c] ?? c}
                    </span>
                  ))}
                  {r.resources ? (
                    <span className={CHIP}>
                      {say(r.resources, "resource read", "resources read")}
                    </span>
                  ) : null}
                  {r.kind === "browser"
                    ? browserCounts(r).map((c) => (
                        <span key={c} className={CHIP}>
                          {c}
                        </span>
                      ))
                    : null}
                </span>
              </td>
              <td className="whitespace-nowrap px-3 py-1.5">
                <When iso={r.last} />
              </td>
              {wide ? (
                <td
                  className="max-w-40 truncate px-3 py-1.5 text-text-secondary"
                  title={
                    r.kind === "browser" && r.addresses.length
                      ? `As the browser reported it, from ${r.addresses.join(", ")}`
                      : undefined
                  }
                >
                  {r.sources.join(", ")}
                </td>
              ) : null}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
