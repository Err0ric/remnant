import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { NAMES_HIDDEN, NEEDS_VIEW_PEOPLE } from "@/features/alerts/kinds";
import { matchParts } from "@/lib/match";

/** Who had `ip` at `at` (or from `since` to `at`): the Logs event detail's list and the
 * address page's card. */
export function useAddressHolders(ip: string, at: string | null, since?: string | null) {
  return useQuery({
    queryKey: ["address", ip, at, since ?? null],
    queryFn: () => api.addressHolders(ip, at ?? undefined, since ?? undefined),
    staleTime: 300_000,
    retry: false,
  });
}

interface AddressHoldersProps {
  ip: string;
  /** The event's time. */
  at: string | null;
}

/** Who had this address when the event happened, and how each was matched: logons,
 * User-ID, GlobalProtect, DHCP leases, and the sign-in that names a machine's person
 * (ADR-0029). Shown only when there is an answer. Without View people in AI usage the
 * server names no person (G6): a span with no machine says "Hidden", and a notice says why
 * (DESIGN.md section 9: never a blank). */
export function AddressHolders({ ip, at }: AddressHoldersProps) {
  const q = useAddressHolders(ip, at);
  const spans = q.data?.spans ?? [];
  const masked = q.data?.masked === true;
  if (!spans.length) return null;
  return (
    <div aria-label={`Who had ${ip}`} className="mb-2 text-sm">
      <p className="text-text-secondary">
        At that time <span className="font-mono">{ip}</span> was held by:
      </p>
      <ul className="ml-4 list-disc text-text-secondary">
        {spans.slice(0, 5).map((s, i) => {
          const { head, what, end } = matchParts(s);
          const hidden = masked && !what;
          return (
            <li key={i} title={`From ${s.source}`}>
              <span className="text-text">
                {head}
                {what || hidden ? ": " : ""}
                {hidden ? (
                  <span className="text-text-muted" title={NEEDS_VIEW_PEOPLE}>
                    Hidden
                  </span>
                ) : (
                  what
                )}
                {end}
              </span>
            </li>
          );
        })}
      </ul>
      {masked ? <p className="text-text-muted">{NAMES_HIDDEN}</p> : null}
    </div>
  );
}
