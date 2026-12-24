import type { ReactNode } from "react";

/** What a KPI card or tile shows in place of its number when the count needs a setting or
 * a source ("Set approved countries", ADR-0038 edit 1): one look for the Dashboard's strip
 * and its sections' cards. */
export function KpiEmpty({ children }: { children: ReactNode }) {
  return (
    <span data-kpi-empty="" className="py-1.5 text-sm text-text-muted">
      {children}
    </span>
  );
}
