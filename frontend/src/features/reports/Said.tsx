import type { ReportSection } from "@/lib/api";

/** A section's sentences, then its notes in muted text: what may make the numbers low and
 * how far back the flags look. Text nodes only: names in them come from lists an
 * administrator controls, and are still never read as markup. */
export function Said({ section }: { section: ReportSection }) {
  return (
    <div className="flex flex-col gap-1.5 px-3 py-3 text-sm">
      {section.sentences.map((line, i) => (
        <p key={`s${i}`} className="text-text">
          {line}
        </p>
      ))}
      {section.notes.map((line, i) => (
        <p key={`n${i}`} className="text-xs text-text-muted">
          {line}
        </p>
      ))}
    </div>
  );
}
