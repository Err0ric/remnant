import type { AccountTier } from "@/lib/api";
import { cn } from "@/lib/cn";

/** The row labels ADR-0030's amendment names, in its order. */
export const TIER_LABEL: Record<AccountTier, string> = {
  company_confirmed: "Company account, confirmed by sign-in",
  company_reported: "Company account (reported by device)",
  company_unconfirmed: "Reported company account, not confirmed by sign-in",
  personal: "Personal Claude account",
  not_checked: "Not checked",
};

const SHORT: Record<AccountTier, string> = {
  company_confirmed: "Company, confirmed",
  company_reported: "Company, reported",
  company_unconfirmed: "Company, not confirmed",
  personal: "Personal",
  not_checked: "Not checked",
};

interface TierBadgeProps {
  tier: AccountTier;
  /** What the hover says: the tier in full by default, or the evidence behind it. */
  title?: string;
}

/** A Claude account's tier as text with a neutral or warn tone: personal and unconfirmed
 * want a look, but nothing acts on a tier (T5), so no severity colors. */
export function TierBadge({ tier, title }: TierBadgeProps) {
  const look = tier === "personal" || tier === "company_unconfirmed";
  return (
    <span
      title={title ?? TIER_LABEL[tier]}
      className={cn(
        "whitespace-nowrap rounded-badge px-1.5 py-px text-xs",
        look ? "bg-surface-head text-warn" : "bg-surface-head text-text-secondary",
      )}
    >
      {SHORT[tier]}
    </span>
  );
}
