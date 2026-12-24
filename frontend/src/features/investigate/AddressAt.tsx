import { Card } from "@/components/Card";
import { EntityLink } from "@/components/EntityLink";
import { InlineError } from "@/components/InlineError";
import { Skeleton } from "@/components/Skeleton";
import { When } from "@/components/When";
import { NAMES_HIDDEN, NEEDS_VIEW_PEOPLE } from "@/features/alerts/kinds";
import { stamp } from "@/lib/time";
import { useAddressHolders } from "@/features/search/AddressHolders";
import type { AddressSpan } from "@/lib/api";
import { clockSpan, heldWords, type Words } from "@/lib/match";

interface AddressAtProps {
  ip: string;
  /** The moment asked about: an AI usage row's last event. */
  at: string;
  /** The start of the stretch: the first event of that row's hour. */
  since: string | null;
}

const utc = (iso: string) => stamp(new Date(iso).toISOString());

/** Text, times in the app's format with UTC on hover, and source ids in mono. */
function Said({ words }: { words: Words }) {
  return (
    <>
      {words.map((w, i) =>
        typeof w === "string" ? (
          w
        ) : "at" in w ? (
          <When key={i} iso={w.at} />
        ) : (
          <span key={i} className="font-mono">
            {w.id}
          </span>
        ),
      )}
    </>
  );
}

/** Who a span names, each a link to their page: the person, the machine, or both. */
function Named({ s, masked }: { s: AddressSpan; masked: boolean }) {
  const machine = s.machine ? (
    <EntityLink kind="host" value={s.machine} className="font-mono" />
  ) : null;
  if (s.person)
    return (
      <>
        <EntityLink kind="user" value={s.person} className="font-mono" />
        {machine ? <> on {machine}</> : null}
      </>
    );
  if (machine)
    return (
      <>
        {machine}
        {s.mac ? (
          <>
            {" "}
            (MAC <span className="font-mono">{s.mac}</span>)
          </>
        ) : null}
      </>
    );
  return masked ? (
    <span className="text-text-muted" title={NEEDS_VIEW_PEOPLE}>
      Hidden
    </span>
  ) : (
    <>·</>
  );
}

/** "Who had this address at <time>" on the address page (ADR-0048 B8), opened by an AI
 * usage match label with its row's hour: everyone who held the address in it, one line
 * each, in the label's words (`heldWords`), from the sources the viewer may read. */
export function AddressAt({ ip, at, since }: AddressAtProps) {
  const q = useAddressHolders(ip, at, since);
  const from = since ?? at;
  const when = from === at ? utc(at) : `${utc(from)} to ${utc(at).slice(11)}`;
  return (
    <Card
      title={`Who had this address at ${clockSpan(from, at)}`}
      about={
        `At ${when} UTC: logons, User-ID, GlobalProtect logins, DHCP leases, and the ` +
        "sign-ins that name a machine's person, in the sources you may read. A label on AI " +
        "usage opens this card for its row's hour, from its first event to its last."
      }
    >
      <div className="px-3 py-2 text-sm">
        {q.isError ? (
          <InlineError
            what="who had this address"
            error={q.error}
            onRetry={() => void q.refetch()}
            retrying={q.isFetching}
          />
        ) : !q.data ? (
          <Skeleton label="who had this address" rows={2} />
        ) : q.data.spans.length ? (
          <>
            {q.data.spans.map((s, i) => (
              <p key={i} className="py-0.5">
                <Named s={s} masked={q.data.masked === true} />,{" "}
                <Said
                  words={heldWords({
                    how: s.kind,
                    at: s.start,
                    source: s.source,
                    assumed: s.capped,
                    assumed_until: s.end,
                  })}
                />
              </p>
            ))}
            {q.data.masked ? <p className="pt-1 text-text-muted">{NAMES_HIDDEN}</p> : null}
          </>
        ) : (
          <p className="text-text-secondary">
            Nothing in the sources you may read says who had this address at that time.
          </p>
        )}
      </div>
    </Card>
  );
}
