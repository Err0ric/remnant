import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { PageTime } from "@/lib/timeChoice";

/** AI usage Activity's one answer (ADR-0054), shared by the tab and the page around it
 * (header, Needs attention, the no-access notice), read once per time choice. */
export function useAiActivity(time: PageTime, enabled = true) {
  return useQuery({
    queryKey: ["ai-activity", ...time.key],
    queryFn: () => {
      const b = time.bounds();
      return api.aiActivity(b.start, b.end);
    },
    staleTime: 60_000,
    enabled,
  });
}
