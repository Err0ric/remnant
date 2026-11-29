import { EmptyState } from "@/components/EmptyState";
import {
  attentionItems,
  count,
  NeedsAttention,
  useOpenAlertsItem,
} from "@/features/dashboard/NeedsAttention";
import { useRef, useState } from "react";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { PageHeader } from "@/components/shell/PageHeader";
import { FilterBar } from "@/components/FilterBar";
import { usePageTime } from "@/lib/timeChoice";
import { fragmentValues, useSection, useSectionTab } from "@/lib/route";
import { ActivityTab } from "./ActivityTab";
import { useAiActivity } from "./useAiActivity";
import { InventoryCard, type InventoryExport } from "./InventoryCard";
import { useAiInventoryCounts } from "./review";
import { Card } from "@/components/Card";

type Tab = "activity" | "inventory";
const TABS: Tab[] = ["activity", "inventory"];

interface AiUsagePageProps {
  isAdmin: boolean;
  /** Admins and analysts export the inventory (ADR-0038 row 22). */
  canExport?: boolean;
}

/** AI usage (ADR-0054, D283): Activity (what is used, by whom, and what deserves a look)
 * and Inventory (what is allowed). Agents is merged in: its sessions are Activity's rows,
 * its MCP servers and Claude accounts are Inventory types. */
export function AiUsagePage({ isAdmin, canExport = false }: AiUsagePageProps) {
  // The page's one time control, in the address (ADR-0052 section 3.7).
  const time = usePageTime("7d");
  const [tab] = useSectionTab<Tab>(TABS);
  const onInventory = tab === "inventory";
  // Activity's one answer, shared with the tab: Needs attention and the no-access notice
  // read it on both tabs (owner, 2026-11-16: the same entries on every tab).
  const activity = useAiActivity(time);
  // The Inventory's numbers (D258), the same as the rail's: from the Inventory on its tab,
  // from the count on Activity (at once: Needs attention states them).
  const counts = useAiInventoryCounts(!onInventory);
  const toReview = counts?.toReview ?? null;
  const loading = (!activity.data && !activity.isError) || counts === null;
  const sensitive = activity.data?.sensitive ?? 0;
  // The Inventory's exports sit in the header and export the view on screen.
  const exporter = useRef<InventoryExport | null>(null);
  const [invRows, setInvRows] = useState<number | null>(null);
  // The page's time choice goes along with a Needs attention link to a tab, as the tab
  // links keep it (PageHeader), so coming back to Activity keeps it.
  const frag = fragmentValues(useSection());
  const withTime = (state: string) => {
    const next = new URLSearchParams(state);
    for (const k of ["time", "from", "to"]) {
      const v = frag.get(k);
      if (v) next.set(k, v);
    }
    return next.toString();
  };
  const exports =
    onInventory && canExport
      ? (["csv", "json"] as const).map((f) => ({
          label: `Export ${f.toUpperCase()}`,
          // Beside the page's title: say it is the Inventory's list, not all of AI usage.
          name: `Export ${f.toUpperCase()} of the items listed below`,
          onClick: () => exporter.current?.(f),
          disabled: !invRows,
          title:
            invRows === null
              ? "Loading items"
              : invRows
                ? `Export the items listed below as ${f.toUpperCase()}`
                : "Nothing to export: no items are listed below",
        }))
      : [];
  const alertsItem = useOpenAlertsItem();
  // Signed in, but no readable sources: say so instead of "add a source" (QA F17).
  const readable = activity.data?.sources;
  const noAccess = !!readable && readable.length === 0 && !isAdmin;

  return (
    <div className="flex min-w-0 flex-1 flex-col">
      <PageHeader
        title="AI usage"
        count={onInventory && toReview !== null ? `${toReview} to review` : null}
        secondary={exports}
      />
      <div className="flex flex-col gap-3 px-5 py-3">
        {/* While loading its place is held; when the request failed, the error says so
            and no line claims that nothing needs attention. */}
        {!noAccess && (activity.data || loading) ? (
          <NeedsAttention
            loading={loading}
            items={attentionItems(
              // The same entries on every tab (owner, 2026-11-16): the Inventory's own
              // numbers, then the sensitive-data signals of the time chosen.
              [
                alertsItem,
                count(
                  "review",
                  toReview,
                  "item to review",
                  "items to review",
                  "ai",
                  "inventory",
                  withTime("status=unreviewed"),
                ),
                count(
                  "not-approved",
                  counts?.notApproved,
                  "item marked Not approved",
                  "items marked Not approved",
                  "ai",
                  "inventory",
                  withTime("status=not_approved"),
                ),
                count(
                  "sensitive",
                  sensitive,
                  "sensitive-data signal",
                  "sensitive-data signals",
                  // The Dashboard's AI Watch card counts them by the same rule and opens
                  // their rows; Activity lists sessions, not signals.
                  "dashboard",
                ),
              ],
            )}
          />
        ) : null}
        {/* The Inventory is a fixed 30 days: no time control there, and none of the
            lines about the time chosen (owner, 2026-11-16: no control that does nothing). */}
        {onInventory ? null : (
          <div className="flex flex-wrap items-center gap-3">
            <FilterBar
              label="Filter AI usage by time"
              time={time.bar}
              onReset={() => time.bar.onChange("7d")}
              isDefault={time.isDefault}
            />
            {sensitive ? (
              <span className="rounded-badge border border-warn px-2 py-0.5 text-sm text-warn">
                {sensitive} sensitive-data {sensitive === 1 ? "signal" : "signals"}
              </span>
            ) : null}
          </div>
        )}

        {activity.isError && onInventory ? (
          <p role="alert" className="text-sm text-danger">
            Could not count sensitive-data signals for this time.
          </p>
        ) : null}
        <ErrorBoundary key={tab} label="This tab">
          {onInventory ? (
            <InventoryCard isAdmin={isAdmin} exporter={exporter} onRows={setInvRows} />
          ) : noAccess ? (
            <Card title="Use by person and service">
              <EmptyState
                kind="restricted"
                title="You cannot read any sources yet."
                detail="An administrator grants access to source groups under Settings, Users and access."
              />
            </Card>
          ) : (
            <ActivityTab time={time} />
          )}
        </ErrorBoundary>
      </div>
    </div>
  );
}
