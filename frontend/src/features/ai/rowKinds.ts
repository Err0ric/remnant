import type { AiActivityRow } from "@/lib/api";

/** What an Activity row is, by its kind: the table's Kind filter and the Monthly report's
 * sessions say it the same way. */
export const KIND_LABEL: Record<AiActivityRow["kind"], string> = {
  session: "Session",
  hourly: "Activity by hour",
  copilot: "Copilot conversation",
  browser: "Browser session",
};
