import { Skeleton } from "@/components/Skeleton";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent, type MutableRefObject } from "react";
import { EntityLink } from "@/components/EntityLink";
import { InlineError } from "@/components/InlineError";
import { api, type AiStatus, type InventoryItem, type InventoryType } from "@/lib/api";
import { FilterBar } from "@/components/FilterBar";
import { useFilters } from "@/lib/filters";
import { since, stamp } from "@/features/overview/time";
import { STATUS_LABEL, StatusBadge, StatusPicker } from "./StatusBadge";
import { TierBadge } from "./TierBadge";
import { Card } from "@/components/Card";
import { StateNotice } from "@/components/StateNotice";
import { NAMES_HIDDEN } from "@/features/alerts/kinds";
import { Recalculating } from "@/components/Recalculating";
import { navigate } from "@/lib/route";

const TYPE_LABEL: Record<InventoryType, string> = {
  service: "AI services",
  agent: "Agents",
  mcp: "MCP servers",
  claude_account: "Claude accounts",
  m365_app: "Microsoft 365 apps",
};
const ONE: Record<InventoryType, string> = {
  service: "AI service",
  agent: "Agent",
  mcp: "MCP server",
  claude_account: "Claude account",
  m365_app: "Microsoft 365 app",
};
const TYPES = Object.keys(TYPE_LABEL) as InventoryType[];
type Group = "none" | "type" | "status";
const STATUSES = Object.keys(STATUS_LABEL) as AiStatus[];
// `status` empty: Unreviewed while anything is unreviewed, otherwise All (ADR-0052 3.3).
const FILTER_DEFAULTS = { state: "active", type: "", status: "" };
const FILTER_VALUES = {
  state: ["active", "excluded"],
  type: ["", ...TYPES],
  status: ["", "all", ...STATUSES],
};
type StatusFilter = "all" | AiStatus;

const TH = "px-3 py-2";
const TD = "px-3 py-1.5";

function save(text: string, name: string, type: string) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

function statusText(i: InventoryItem): string {
  return i.status ? STATUS_LABEL[i.status] : "No review";
}

export type InventoryExport = (format: "csv" | "json") => void;

interface InventoryCardProps {
  isAdmin: boolean;
  /** The page header's Export CSV and Export JSON call this with the view on screen. */
  exporter?: MutableRefObject<InventoryExport | null>;
  /** How many rows the view shows, so the header's exports are off with nothing to export. */
  onRows?: (n: number | null) => void;
}

/** AI usage > Inventory (ADR-0038 section 7): everything AI seen in one typed list, by
 * type, Active or Excluded, grouped as asked; the view exports as CSV or JSON, audited.
 * One filter row (owner, 2026-11-16); the exports are the page header's. */
export function InventoryCard({ isAdmin, exporter, onRows }: InventoryCardProps) {
  const client = useQueryClient();
  const q = useQuery({ queryKey: ["ai-usage", "inventory"], queryFn: () => api.aiInventory(30) });
  const filters = useFilters(FILTER_DEFAULTS, FILTER_VALUES);
  const excludedView = filters.values.state === "excluded";
  const [group, setGroup] = useState<Group>("none");
  const [excluding, setExcluding] = useState<InventoryItem | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);
  const refresh = () => void client.invalidateQueries({ queryKey: ["ai-usage", "inventory"] });
  const include = useMutation({
    mutationFn: (i: InventoryItem) => api.includeInventory(i.type, i.key),
    onSuccess: refresh,
  });
  // An admin reviews in place: the same audited calls as the Services and MCP server lists.
  const review = useMutation({
    mutationFn: async (v: { item: InventoryItem; status: AiStatus }): Promise<void> => {
      if (v.item.type === "service") await api.setAiServiceStatus(v.item.key, v.status);
      else await api.setAiMcpRule(v.item.key, v.status === "unreviewed" ? null : v.status);
    },
    onSuccess: () => {
      refresh();
      void client.invalidateQueries({ queryKey: ["ai-usage"] });
      void client.invalidateQueries({ queryKey: ["ai-mcp-rules"] });
      // Activity's rows carry each service's status.
      void client.invalidateQueries({ queryKey: ["ai-activity"] });
    },
  });
  const items = q.data?.items ?? [];
  // The server's count, the same as the header's and the rail's (D258).
  const waiting = q.data?.to_review ?? 0;
  // Opens on Unreviewed; with nothing to review, on All. Decided once, when the list first
  // loads: a review made on this page does not move the view under the person. Excluded
  // items are out of review, so that view always opens on All.
  const opened = useRef<StatusFilter | null>(null);
  if (opened.current === null && q.data) opened.current = waiting > 0 ? "unreviewed" : "all";
  const usual: StatusFilter = excludedView ? "all" : (opened.current ?? "all");
  const inView = items.filter((i) => (i.excluded !== null) === excludedView);
  const count = (t: InventoryType | null) =>
    inView.filter((i) => t === null || i.type === t).length;
  // Only types with items in this view are offered (no choice that lists nothing); a type
  // left empty by a review or an exclusion reads as All.
  const types = TYPES.filter((t) => count(t) > 0);
  const asked = (filters.values.type || null) as InventoryType | null;
  const type = asked && types.includes(asked) ? asked : null;
  const ofType = inView.filter((i) => type === null || i.type === type);
  // A type with no review status (Claude accounts, agents, Microsoft 365 apps) is never
  // filtered by one: Status reads All and is not offered.
  const reviewed = type === null || ofType.some((i) => i.status !== null);
  const status = reviewed ? ((filters.values.status || usual) as StatusFilter) : "all";
  const rows = ofType.filter((i) => status === "all" || i.status === status);
  const word = (n: number) => (n === 1 ? "item" : "items");
  // A grouping that makes one group of the rows shown does nothing: it is not offered,
  // and with none left Group by is not shown (an empty view included).
  const groupings: { value: Group; label: string }[] = [
    ...(new Set(rows.map((i) => i.type)).size > 1
      ? [{ value: "type" as const, label: "Type" }]
      : []),
    ...(new Set(rows.map(statusText)).size > 1
      ? [{ value: "status" as const, label: "Status" }]
      : []),
  ];
  const grouped: Group = groupings.some((g) => g.value === group) ? group : "none";
  const groups: [string, InventoryItem[]][] =
    grouped === "none"
      ? [["", rows]]
      : [
          ...rows
            .reduce((m, i) => {
              const k = grouped === "type" ? ONE[i.type] : statusText(i);
              m.set(k, [...(m.get(k) ?? []), i]);
              return m;
            }, new Map<string, InventoryItem[]>())
            .entries(),
        ];
  const doExport = async (format: "csv" | "json") => {
    setExportError(null);
    try {
      const text = await api.aiInventoryExport(format, {
        days: 30,
        type,
        excluded: excludedView,
        status: status === "all" ? null : status,
      });
      save(text, `ai-inventory.${format}`, format === "csv" ? "text/csv" : "application/json");
    } catch (e) {
      setExportError(e instanceof Error ? e.message : "The export failed");
    }
  };
  useEffect(() => {
    if (exporter) exporter.current = (format) => void doExport(format);
  });
  const shown = q.data ? rows.length : null;
  useEffect(() => onRows?.(shown), [onRows, shown]);
  const now = new Date().toISOString();
  return (
    <Card
      // Not "Inventory" again under the tab of that name (owner, 2026-11-16).
      title="Everything AI seen"
      label="AI inventory"
      note="In the last 30 days, from the sources you can read."
    >
      {q.data?.recalculating ? (
        <div className="border-b border-border px-3 py-2">
          <Recalculating on />
        </div>
      ) : null}
      {q.data?.masked ? (
        <div className="border-b border-border p-2">
          <StateNotice>{NAMES_HIDDEN}</StateNotice>
        </div>
      ) : null}
      {q.data &&
      !q.data.domains_set &&
      count("claude_account") > 0 &&
      (type === null || type === "claude_account") ? (
        <div className="border-b border-border p-2">
          <StateNotice>
            Organization domains are not set, so no Claude account can count as a company account.{" "}
            {isAdmin ? (
              <button
                type="button"
                onClick={() => navigate("identities")}
                className="text-accent-text hover:underline"
              >
                Set organization domains
              </button>
            ) : (
              "An administrator sets them in Identities."
            )}
          </StateNotice>
        </div>
      ) : null}
      <div className="border-b border-border px-3 py-1">
        <FilterBar
          label="Filter the inventory"
          state={{
            value: excludedView ? "excluded" : "active",
            onChange: (id) => filters.set("state", id),
            options: [
              { id: "active", label: "Active", count: items.filter((i) => !i.excluded).length },
              {
                id: "excluded",
                label: "Excluded",
                count: items.filter((i) => i.excluded).length,
              },
            ],
          }}
          facets={[
            // Two types or more, or one is chosen: otherwise every choice lists the same.
            ...(types.length > 1 || type !== null
              ? [
                  {
                    name: "Type",
                    value: type ?? "",
                    options: [
                      { id: "", label: `All (${count(null)})` },
                      ...types.map((t) => ({ id: t, label: `${TYPE_LABEL[t]} (${count(t)})` })),
                    ],
                    onChange: (id: string) => filters.set("type", id),
                  },
                ]
              : []),
            ...(reviewed
              ? [
                  {
                    name: "Status",
                    value: status,
                    options: [
                      { id: "all", label: "All" },
                      ...STATUSES.map((x) => ({ id: x, label: STATUS_LABEL[x] })),
                    ],
                    // The usual choice is left out of the address.
                    onChange: (id: string) => filters.set("status", id === usual ? "" : id),
                  },
                ]
              : []),
            ...(groupings.length
              ? [
                  {
                    name: "Group by",
                    value: grouped,
                    options: [
                      { id: "none", label: "None" },
                      ...groupings.map((g) => ({ id: g.value, label: g.label })),
                    ],
                    onChange: (id: string) => setGroup(id as Group),
                  },
                ]
              : []),
          ]}
          count={
            q.data
              ? rows.length === inView.length
                ? `${inView.length} ${word(inView.length)}`
                : `${rows.length} of ${inView.length} ${word(inView.length)}`
              : undefined
          }
          onReset={filters.reset}
          isDefault={filters.values.state === "active" && !type && status === usual}
        />
      </div>
      {review.isError ? (
        <p role="alert" className="border-b border-border px-3 py-2 text-sm text-danger">
          The review status was not saved:{" "}
          {review.error instanceof Error ? review.error.message : "the server could not be reached"}
          .
        </p>
      ) : null}
      {exportError ? (
        <p role="alert" className="border-b border-border px-3 py-2 text-sm text-warn">
          {exportError}
        </p>
      ) : null}
      {excluding ? (
        <ExcludeForm
          item={excluding}
          onDone={() => {
            setExcluding(null);
            refresh();
          }}
          onCancel={() => setExcluding(null)}
        />
      ) : null}
      {q.isLoading ? (
        <Skeleton label="the inventory" rows={4} className="rounded-none border-0" />
      ) : q.isError ? (
        <InlineError
          what="the AI inventory"
          error={q.error}
          onRetry={() => void q.refetch()}
          retrying={q.isFetching}
        />
      ) : rows.length === 0 ? (
        <p className="px-3 py-4 text-sm text-text-secondary">
          {inView.length > 0
            ? "Nothing matches these filters."
            : excludedView
              ? "Nothing is excluded. Excluded items move here with who excluded them and why."
              : "Nothing AI seen in the last 30 days."}
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-border text-left text-text-secondary">
                <th className={TH}>Name</th>
                <th className={TH}>Type</th>
                <th className={TH}>Status</th>
                <th className={`${TH} text-right`}>People</th>
                <th
                  className={`${TH} text-right`}
                  title="Every device seen using it, with or without a person matched"
                >
                  Devices
                </th>
                <th className={TH}>First seen</th>
                <th className={TH}>Last seen</th>
                <th className={TH}>Seen in</th>
                {excludedView ? <th className={TH}>Excluded</th> : null}
                {isAdmin ? (
                  <th className={TH}>
                    <span className="sr-only">Actions</span>
                  </th>
                ) : null}
              </tr>
            </thead>
            {groups.map(([label, list]) => (
              <tbody key={label || "all"}>
                {label ? (
                  <tr className="border-b border-border bg-surface-head">
                    <th colSpan={10} className="px-3 py-1.5 text-left text-sm font-semibold">
                      {label}{" "}
                      <span className="font-mono font-normal tabular-nums text-text-muted">
                        {list.length}
                      </span>
                    </th>
                  </tr>
                ) : null}
                {list.map((i) => (
                  <tr
                    key={`${i.type}:${i.key}`}
                    data-row={i.key}
                    className="border-b border-border last:border-0"
                  >
                    <td className={`${TD} font-mono`}>
                      {i.name}
                      {i.tier ? (
                        // A Claude account's tier, with the evidence behind it on hover.
                        <span className="ml-2 font-sans">
                          <TierBadge tier={i.tier} title={i.evidence ?? undefined} />
                        </span>
                      ) : null}
                    </td>
                    <td className={`${TD} text-text-secondary`}>{ONE[i.type]}</td>
                    <td className={TD}>
                      {i.status &&
                      isAdmin &&
                      !i.excluded &&
                      (i.type === "service" || i.type === "mcp") ? (
                        <StatusPicker
                          label={i.name}
                          value={i.status}
                          onChange={(to) => review.mutate({ item: i, status: to })}
                        />
                      ) : i.status ? (
                        <StatusBadge status={i.status} />
                      ) : (
                        <span className="text-text-muted">No review</span>
                      )}
                    </td>
                    <td className={`${TD} text-right font-mono tabular-nums`}>{i.people}</td>
                    <td className={`${TD} text-right font-mono tabular-nums`}>
                      {i.devices ?? "·"}
                    </td>
                    <When at={i.first_seen} now={now} />
                    <When at={i.last_seen} now={now} />
                    <td className={`${TD} text-text-secondary`}>{i.where.join(", ")}</td>
                    {excludedView ? (
                      <td className={TD}>
                        {i.excluded ? (
                          <span title={`${stamp(i.excluded.at)} UTC`}>
                            <EntityLink kind="user" value={i.excluded.by} />
                            <span className="text-text-secondary">: {i.excluded.reason}</span>
                          </span>
                        ) : null}
                      </td>
                    ) : null}
                    {isAdmin ? (
                      <td className={`${TD} text-right`}>
                        {i.excluded ? (
                          <button
                            type="button"
                            onClick={() => include.mutate(i)}
                            className="text-accent-text hover:underline"
                            aria-label={`Move ${i.name} back to Active`}
                          >
                            Move to Active
                          </button>
                        ) : (
                          <button
                            type="button"
                            onClick={() => setExcluding(i)}
                            className="text-accent-text hover:underline"
                            aria-label={`Exclude ${i.name}`}
                          >
                            Exclude
                          </button>
                        )}
                      </td>
                    ) : null}
                  </tr>
                ))}
              </tbody>
            ))}
          </table>
        </div>
      )}
    </Card>
  );
}

function When({ at, now }: { at: string | null; now: string }) {
  return (
    <td className={`${TD} whitespace-nowrap`} title={at ? `${stamp(at)} UTC` : undefined}>
      {at ? since(at, now) : ""}
    </td>
  );
}

function ExcludeForm({
  item,
  onDone,
  onCancel,
}: {
  item: InventoryItem;
  onDone: () => void;
  onCancel: () => void;
}) {
  const [reason, setReason] = useState("");
  const m = useMutation({
    mutationFn: () => api.excludeInventory(item.type, item.key, reason.trim()),
    onSuccess: onDone,
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (reason.trim()) m.mutate();
  };
  return (
    <form
      onSubmit={submit}
      aria-label={`Exclude ${item.name}`}
      className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-2 text-sm"
    >
      <span>
        Exclude <span className="font-mono">{item.name}</span> from the Active list. It still shows
        in Logs, alerts, and AI Watch.
      </span>
      <input
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        maxLength={500}
        placeholder="Why (required)"
        aria-label="Reason"
        className="h-8 min-w-0 flex-1 rounded border border-border bg-surface px-2"
      />
      <button
        type="submit"
        disabled={!reason.trim() || m.isPending}
        className="h-8 rounded bg-accent px-3 font-semibold text-white disabled:opacity-50"
      >
        Exclude
      </button>
      <button type="button" onClick={onCancel} className="h-8 px-2 text-text-secondary">
        Cancel
      </button>
      {m.isError ? <span className="text-warn">{(m.error as Error).message}</span> : null}
    </form>
  );
}
