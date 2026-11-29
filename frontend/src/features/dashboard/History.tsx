const day = (d: Date) => d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
const hour = (d: Date) => d.toLocaleTimeString("en-US", { hour: "numeric" });

/** What a section, and a tile showing its numbers, says while it does not compare. */
export const NOT_COMPARED = "No comparison yet";

/** The section header's comparison line: the one place a section says whether its numbers
 * are compared, so cards no longer repeat "Not enough history" under every number (owner,
 * 2026-11-02). When comparisons start is the server's one rule (`comparisons_start`): the
 * first moment the window before is covered by the section's sources. The page does no date
 * math of its own (fix list item 8). */
export function compareLine(
  compared: boolean,
  starts: string | null | undefined,
  before: string,
): string {
  if (compared) return `Changes against ${before}`;
  if (!starts) return NOT_COMPARED;
  const at = new Date(starts);
  // A 24-hour window can start comparing at any hour; days start at midnight.
  const when = /hour/.test(before) ? `${day(at)}, ${hour(at)}` : day(at);
  // Often a date after today: said as one, with why (PL13), "once the 7 days before ...".
  const span = before.replace(/^the previous /, "the ");
  return `${NOT_COMPARED}: comparisons start ${when}, once ${span} before have data`;
}
