import { list, type Overview, type Source } from "@/lib/api";

interface SourceState {
  id: string;
  problem: string | null; // why it needs someone, or null when flowing
  gaps: number; // gaps in 24 hours, for the note
}

/** Each enabled source: flowing, or why not. Errors and a quiet watch need someone; a gap
 * that ended is noted but the source is flowing (Health has the detail). */
export function sourceStates(sources: Source[], o: Overview | undefined): SourceState[] {
  const volume = new Map(
    list<Overview["volume"][number]>(o?.volume).map((v) => [
      v.source_id,
      list<{ ongoing?: boolean; hours?: number }>(v.gaps),
    ]),
  );
  const health = new Map(
    list<Overview["sources"][number]>(o?.sources).map((h) => [h.source_id, h]),
  );
  const byId = new Map(list<Source>(sources).map((s) => [s.source_id, s]));
  const ids = [...new Set([...byId.keys(), ...health.keys()])].sort();
  return ids
    .filter((id) => byId.get(id)?.enabled ?? true)
    .map((id) => {
      const s = byId.get(id);
      const h = health.get(id);
      const gaps = volume.get(id) ?? [];
      // Marked "Quiet is normal" and inside its days (D260): silence is not being blind.
      const ongoing = h?.quiet_ok ? undefined : gaps.find((g) => g.ongoing);
      const problem =
        s?.status.state === "error" || h?.state === "error"
          ? "has errors"
          : s?.quiet?.state === "quiet" || h?.quiet_since || h?.gap_alert
            ? "stopped sending"
            : ongoing
              ? `has sent nothing for ${ongoing.hours} h`
              : null;
      return { id, problem, gaps: gaps.length };
    });
}
