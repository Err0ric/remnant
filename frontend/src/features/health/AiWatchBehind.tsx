import { When } from "@/components/When";
import type { AiWatchBehindInfo } from "@/lib/api";

function age(ms: number): string {
  const min = Math.round(ms / 60_000);
  if (min < 90) return `${min} min`;
  const hours = Math.round(min / 60);
  return hours < 48 ? `${hours} h` : `${Math.round(hours / 24)} days`;
}

/** AI Watch's check of new events, for administrators, while it is far behind the clock or
 * had to leave something out in the last 7 days: how far it has read, and what it left out. */
export function AiWatchBehind({ info, now }: { info: AiWatchBehindInfo; now: string }) {
  const left = info.skipped.reduce((n, s) => n + Date.parse(s.end) - Date.parse(s.start), 0);
  return (
    <section
      aria-label="AI Watch progress"
      className="flex flex-col gap-1 rounded-card border border-warn bg-surface px-3 py-2 text-sm"
    >
      {info.behind ? (
        <p>
          <span className="font-semibold">
            AI Watch is {age(Date.parse(now) - Date.parse(info.checked_to))} behind.
          </span>{" "}
          It has read events received up to <When iso={info.checked_to} /> and catches up a step at
          a time. Its hourly review still covers the AI use of the last 7 days.
        </p>
      ) : null}
      {info.skipped.length ? (
        <p>
          AI Watch left out {age(left)} of events that the server could not read, the last from{" "}
          <When iso={info.skipped.at(-1)!.start} />. The audit log lists each time.
        </p>
      ) : null}
    </section>
  );
}
