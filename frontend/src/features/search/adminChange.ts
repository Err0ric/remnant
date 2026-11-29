import { useQuery } from "@tanstack/react-query";
import { api, ApiError, type AdminChange } from "@/lib/api";

/** The templates whose events may be admin changes (D281's rule decides on the server). */
export const ADMIN_TEMPLATES = new Set(["m365_management_activity", "m365_directory_audit"]);

/** The event in plain words (ADR-0053), or null when it is not an admin change (a 404).
 * One lookup per event, kept for the session (row 12). */
export function useAdminChange(eventId: string, at: string | null, ids: string[], on: boolean) {
  return useQuery<AdminChange | null>({
    queryKey: ["admin-change", eventId, at, ids],
    queryFn: () =>
      api.adminChange(eventId, at ?? "", ids).catch((e: unknown) => {
        if (e instanceof ApiError && e.status === 404) return null;
        throw e;
      }),
    enabled: on && Boolean(eventId && at),
    // Kept for the session (ADR row 12): re-expanding reads and audits nothing again.
    staleTime: Infinity,
    gcTime: Infinity,
  });
}
