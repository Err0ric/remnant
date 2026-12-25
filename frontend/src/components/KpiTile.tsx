import type { ReactNode } from "react";
import { About } from "@/components/About";
import { ChangePill } from "@/components/ChangePill";
import { KpiEmpty } from "@/components/KpiEmpty";
import { PanelTitle } from "@/components/PanelTitle";
import { Skeleton } from "@/components/Skeleton";
import { cn } from "@/lib/cn";
import { navigate, pathFor, type PageId } from "@/lib/route";

interface KpiTileProps {
  label: string;
  /** The headline; a string for "7 of 8". */
  value: ReactNode;
  /** Zero reads muted; a problem reads in the warn color with its words beside it. */
  tone?: "text" | "muted" | "warn";
  /** This window minus the one before. Null: the number is compared, but its sources have
   * no data for the window before, so the tile says `uncompared` in place of a change, never
   * a change from zero (fix list item 9). Left out: the number is never compared. */
  change?: number | null;
  /** The words and their full line on hover while `change` is null: the section's own
   * (`compareLine`), so the tile and its section say it one way. */
  uncompared?: { text: string; title: string };
  /** One context line under the value. */
  context?: ReactNode;
  /** Lines the context may take before it is cut (default 2). */
  contextLines?: 2 | 4;
  /** Where the value leads; without it the value is plain text. */
  page?: PageId;
  tab?: string;
  /** The place's name, for a screen reader: "Open Health". */
  opens?: string;
  /** How the number is counted, behind the (i) (owner, 2026-11-02). */
  about?: string;
  /** Hover text for the value (a UTC time). */
  title?: string;
  /** The data is not there yet: the value and context line are bars of their final height,
   * never a zero or an all-clear (D255). */
  loading?: boolean;
  /** While loading, a bar for the context line (default), or none for a tile that has none
   * loaded, so the tile is as tall loading as loaded. */
  contextLine?: boolean;
  /** The data could not be read: a muted "Could not load" with Retry, never a number. */
  failed?: () => void;
  /** One 38px line below 1800px, where the page needs the height for what is under it: the
   * label, a smaller value, and what of the context is not `max-[1799px]:hidden`. */
  line?: boolean;
  /** In place of the value when the count needs a setting, as a section's card shows it. */
  empty?: ReactNode;
}

/** One KPI tile (DESIGN.md 6.3, D255): the label as a `PanelTitle` with its (i), the value in
 * `text-kpi` that opens the place to act on it, an optional change pill, and one context
 * line. Tiles sit in one strip with hairline dividers: a grid with `gap-px` on `bg-border`. */
export function KpiTile({
  label,
  value,
  tone = "text",
  change,
  uncompared,
  context,
  page,
  tab,
  opens,
  about,
  title,
  loading = false,
  contextLine = true,
  contextLines = 2,
  failed,
  line = false,
  empty,
}: KpiTileProps) {
  const cls = cn(
    "tabular-nums no-underline",
    line
      ? "whitespace-nowrap text-md font-semibold min-[1800px]:text-kpi-lg"
      : "text-kpi min-[1500px]:text-kpi-lg",
    tone === "muted" ? "text-text-muted" : tone === "warn" ? "text-warn" : "text-text",
  );
  return (
    <div
      data-kpi={label}
      className={cn(
        "flex min-w-0 flex-col gap-0.5 bg-surface px-3 py-2.5",
        line && "max-[1799px]:h-[38px] max-[1799px]:flex-row max-[1799px]:items-center max-[1799px]:gap-2 max-[1799px]:py-0", // prettier-ignore
      )}
    >
      <span className="flex min-w-0 items-start gap-1.5">
        <PanelTitle
          as="span"
          className={cn("min-w-0", line ? "truncate max-[1799px]:font-normal max-[1799px]:text-text-secondary" : "line-clamp-2")} // prettier-ignore
          title={label}
        >
          {label}
        </PanelTitle>
        {about ? <About text={about} /> : null}
      </span>
      {failed ? (
        <span role="alert" className="flex flex-wrap items-center gap-x-2 text-sm text-text-muted">
          Could not load
          <button
            type="button"
            onClick={failed}
            aria-label={`Retry ${label}`}
            className="text-accent-text hover:underline"
          >
            Retry
          </button>
        </span>
      ) : empty ? (
        <KpiEmpty>{empty}</KpiEmpty>
      ) : loading ? (
        <>
          {/* The value's line height at each width and density, and one `text-sm` line:
              the tile is as tall loading as loaded with its context line (item 27). */}
          <Skeleton
            label={label}
            block={cn(
              "my-1 h-[calc(var(--lh-kpi)-8px)] w-1/3 rounded bg-border-strong min-[1500px]:h-[calc(var(--lh-kpi-lg)-8px)]",
              line && "max-[1799px]:my-0 max-[1799px]:h-3 max-[1799px]:w-10",
            )}
            className="rounded-none border-0 bg-transparent"
          />
          {contextLine ? (
            <Skeleton
              label={label}
              block="my-[3px] h-3 w-2/3 rounded bg-border-strong"
              className={cn("rounded-none border-0 bg-transparent", line && "max-[1799px]:hidden")}
            />
          ) : null}
        </>
      ) : (
        <>
          {/* "No earlier data" takes its own line under the value, as a context line does. */}
          <span
            className={cn(
              "flex flex-wrap items-center gap-x-2 [&>[data-change=none]]:basis-full",
              line && "shrink-0", // the label is what gives way
            )}
          >
            {page ? (
              <a
                href={`${pathFor(page)}${tab ? `#${tab}` : ""}`}
                title={title}
                onClick={(e) => {
                  if (e.metaKey || e.ctrlKey || e.shiftKey) return;
                  e.preventDefault();
                  navigate(page, tab);
                }}
                aria-label={`${label}: ${typeof value === "string" || typeof value === "number" ? value : ""}. Open ${opens ?? ""}`}
                className={cn(cls, "hover:underline")}
              >
                {value}
              </a>
            ) : (
              <span title={title} className={cls}>
                {value}
              </span>
            )}
            {change === null ? (
              <span
                data-change="none"
                title={uncompared?.title}
                className="text-sm text-text-muted"
              >
                {uncompared?.text}
              </span>
            ) : change !== undefined ? (
              <ChangePill
                change={change}
                spoken={`${change === 0 ? "same as" : `${change > 0 ? "up" : "down"} ${Math.abs(change).toLocaleString()} from`} the window before`}
              />
            ) : null}
          </span>
          {context ? (
            <span
              className={cn(
                "text-sm text-text-muted",
                contextLines === 4 ? "line-clamp-4" : "line-clamp-2",
                line && "min-w-0 max-[1799px]:line-clamp-1",
              )}
            >
              {context}
            </span>
          ) : null}
        </>
      )}
    </div>
  );
}
