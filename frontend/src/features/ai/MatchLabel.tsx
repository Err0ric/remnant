import type { MouseEvent } from "react";
import type { AiActivityRow } from "@/lib/api";
import { addressAtSection } from "@/lib/entity";
import { rowMatch, sentence } from "@/lib/match";
import { navigate, pathFor } from "@/lib/route";

interface MatchLabelProps {
  r: AiActivityRow;
}

// Beside the name, it gives way first: cut with an ellipsis (the sentence on hover) before
// the name is, and never wraps, so the row keeps its height.
const LABEL = "min-w-0 shrink-[100] truncate font-sans text-xs text-text-secondary";

/** How an Activity by hour row's person was found (ADR-0048 L1, L2, L4, L5), beside the
 * person or device on the same line: a short muted word ("User-ID", "GlobalProtect",
 * "Possible: 2 people") with the whole sentence on hover, a link to "Who had this address at" on the
 * address page for the row's hour, the stretch its match read (B8). Names are text in
 * the hover, never links or markup (T76). */
export function MatchLabel({ r }: MatchLabelProps) {
  const label = rowMatch(r);
  if (!label) return null;
  const said = sentence(label.words);
  if (!r.lookup_ip)
    return (
      <span className={LABEL} title={said}>
        {label.short}
      </span>
    );
  const section = addressAtSection(r.lookup_ip, r.last, r.lookup_from);
  const open = (e: MouseEvent<HTMLAnchorElement>) => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    navigate("investigate", section);
  };
  return (
    <a
      href={`${pathFor("investigate")}#${section}`}
      onClick={open}
      title={`${said}\nWho had ${r.lookup_ip} in this hour`}
      className={`${LABEL} hover:text-text hover:underline focus-visible:underline`}
    >
      {label.short}
    </a>
  );
}
