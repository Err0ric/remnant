import { StateNotice } from "@/components/StateNotice";

/** After an update that changes how AI use is counted, the corrected daily summary is built
 * in the background and swapped in at once (D294). One sentence pair everywhere it shows:
 * the AI pages' state notice and the Page rollups row. */
export const RECALCULATING =
  "AI numbers are being recalculated after the update. Until that finishes, days before today show the old counts.";

export function Recalculating({ on }: { on?: boolean }) {
  return on ? <StateNotice>{RECALCULATING}</StateNotice> : null;
}
