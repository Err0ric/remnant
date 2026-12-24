import { Card } from "@/components/Card";
import type { ReportSection } from "@/lib/api";

/** Top risks (ADR-0058 row 8): one finding per check that holds, at most five, most
 * important first, each a list item (check 2 says each silent source in its own sentence);
 * with none found, that sentence and the list of checks in small text, so a reader sees
 * what was looked for. All of it is the server's words. */
export function RisksCard({ section }: { section: ReportSection }) {
  return (
    <Card title={section.title} about={section.counted}>
      {section.notes.length ? (
        // None found: the one sentence, then what was looked for.
        <p data-figures="" className="px-3 py-3 text-sm text-text">
          {section.sentences.join(" ")}
        </p>
      ) : (
        <ol
          data-figures=""
          className="flex list-decimal flex-col gap-1.5 py-3 pl-8 pr-3 text-sm text-text"
        >
          {section.sentences.map((line, i) => (
            <li key={i}>{line}</li>
          ))}
        </ol>
      )}
      {section.notes.length ? (
        <ul className="flex flex-col gap-0.5 px-3 pb-3 text-xs text-text-muted">
          {section.notes.map((line, i) => (
            <li key={i}>{line}</li>
          ))}
        </ul>
      ) : null}
    </Card>
  );
}
