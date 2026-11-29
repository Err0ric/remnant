import { useQueryClient } from "@tanstack/react-query";
import { Fragment, type ReactNode } from "react";
import { AUTH_KEY } from "@/features/auth/AuthGate";
import type { AdminChange, AuthState, ChangeSegment } from "@/lib/api";
import { navigate, pathFor } from "@/lib/route";
import { InlineError } from "@/components/InlineError";
import { When } from "@/components/When";
import { useAdminChange } from "./adminChange";

interface AdminChangeViewProps {
  eventId: string;
  /** The event's time. */
  at: string | null;
  /** The records of one grouped change; the server picks the one to explain (ADR-0053 row 2). */
  ids?: string[];
  /** For tests; the viewer's zone otherwise. */
  timeZone?: string;
}

// A value longer than this is cut, with the whole value on hover (ADR-0053 row 8).
const CUT = 300;
const NONE: string[] = [];

/** An admin change in plain words (ADR-0053 row 5): the sentence, what changed, what it
 * does, the settings when the history is incomplete, and known weak patterns. Nothing for
 * an event that is not an admin change. Values from the record are log data: text nodes in
 * mono, never parsed. */
export function AdminChangeView({ eventId, at, ids = NONE, timeZone }: AdminChangeViewProps) {
  const q = useAdminChange(eventId, at, ids, true);
  // Identities is an administrator's page: others get the words without a link to it.
  const isAdmin = useQueryClient().getQueryData<AuthState>(AUTH_KEY)?.user?.role === "admin";
  if (q.isError)
    return (
      <InlineError
        what="The change in words"
        error={q.error}
        onRetry={() => void q.refetch()}
        retrying={q.isFetching}
      />
    );
  if (q.isPending)
    return <p className="mb-2 text-sm text-text-muted">Reading earlier changes to this object…</p>;
  const v = q.data;
  if (!v) return null;
  const segs = (list: ChangeSegment[]) => <Segments segs={list} timeZone={timeZone} />;
  const note = v.history?.note ?? [];
  // For an unknown cmdlet, the parameters as written; otherwise the settings in words when
  // the history does not go back to the object's creation (row 3).
  // A removal lists the settings the object had when it was removed (review of 686).
  // Only a folded family (one with a history): a list family's removal already names its
  // entries under What changed (second review of 686).
  const removed = v.cmdlet.toLowerCase().startsWith("remove-") && v.history !== null;
  const settings: [ReactNode, string][] = v.family
    ? (v.history && !v.history.complete) || removed
      ? v.settings.map((s) => [s.setting, s.value])
      : []
    : v.parameters.map((p) => [<Value key="n" text={p.name} />, p.value]);
  return (
    <section
      aria-label="Admin change"
      className="mb-3 flex max-w-[880px] flex-col gap-2.5 rounded border border-border bg-surface px-3 py-2.5 text-sm"
    >
      <p className="m-0 text-base">{segs(v.sentence)}</p>
      {v.changes.length || note.length ? (
        <Part title="What changed">
          {v.changes.length ? (
            <dl className="m-0 grid grid-cols-[minmax(0,14rem)_minmax(0,1fr)] gap-x-3 gap-y-1">
              {v.changes.map((c, i) => (
                <Fragment key={i}>
                  <dt className="text-text-secondary">{c.setting}</dt>
                  <dd className="m-0 min-w-0">
                    <Outcome c={c} />
                  </dd>
                </Fragment>
              ))}
            </dl>
          ) : (
            // The same settings again: say so rather than show an empty list (gate, 686).
            <p className="m-0">
              {!removed
                ? v.history && v.history.read > 0
                  ? "No setting changed against the earlier records."
                  : null
                : v.settings.length
                  ? "Removed, with the settings listed below."
                  : "Removed. Its settings are not in the logs."}
            </p>
          )}
          {note.length ? <p className="m-0 mt-1 text-text-secondary">{segs(note)}</p> : null}
        </Part>
      ) : null}
      {settings.length ? (
        <Part title="Settings">
          <ul className="m-0 list-none p-0">
            {settings.map(([name, value], i) => (
              <li key={i}>
                <span className="text-text-secondary">{name}</span>: <Shown text={value} />
              </li>
            ))}
          </ul>
        </Part>
      ) : null}
      {v.purpose ? (
        <Part title="What it does">
          <p className="m-0">{segs(v.purpose)}</p>
        </Part>
      ) : null}
      {v.warnings.length ? (
        <Part title="Warnings">
          <p className="m-0 mb-1 text-text-muted">Known weak patterns only</p>
          <ul className="m-0 flex list-none flex-col gap-1.5 p-0">
            {v.warnings.map((w) => (
              <li
                key={w.code}
                className="rounded border border-border border-l-2 border-l-warn px-3 py-1.5"
              >
                <div className="text-text">{w.text}</div>
                <div className="text-text-secondary">{w.reason}</div>
                {w.action === "identities" && isAdmin ? (
                  <a
                    href={pathFor("identities")}
                    onClick={(e) => {
                      if (e.metaKey || e.ctrlKey || e.shiftKey) return;
                      e.preventDefault();
                      navigate("identities");
                    }}
                    className="text-accent-text no-underline hover:underline"
                  >
                    Set organization domains
                  </a>
                ) : null}
                <div className="mt-0.5 flex flex-wrap gap-1">
                  {w.attack.map((t) => (
                    <span
                      key={t}
                      title={`MITRE ATT&CK ${t}${TECHNIQUES[t] ? ` ${TECHNIQUES[t]}` : ""}`}
                      className="rounded-badge border border-border px-1.5 py-px font-mono text-xs text-text-secondary"
                    >
                      {t}
                    </span>
                  ))}
                </div>
              </li>
            ))}
          </ul>
        </Part>
      ) : null}
    </section>
  );
}

function Part({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div>
      <h3 className="m-0 mb-1 text-sm font-semibold text-text-secondary">{title}</h3>
      {children}
    </div>
  );
}

/** A value, or "(blank)" in words for an empty one, never an empty chip (UI gate of 686). */
/** Names of the ATT&CK techniques the warnings cite (ADR-0053 row 9). */
const TECHNIQUES: Record<string, string> = { T1566: "Phishing", T1656: "Impersonation" };

function Shown({ text }: { text: string | null }) {
  return text?.trim() ? (
    <Value text={text} />
  ) : (
    <span className="text-text-secondary">(blank)</span>
  );
}

function Outcome({ c }: { c: AdminChange["changes"][number] }) {
  const old = <Shown text={c.old} />;
  const now = <Shown text={c.new} />;
  switch (c.change) {
    case "added":
      return <>Added {now}</>;
    case "removed":
      return <>Removed {old}</>;
    case "changed":
      return (
        <>
          Changed {old} to {now}
        </>
      );
    case "set":
      return <>Set to {now} (its earlier value is not in the logs)</>;
    case "cleared":
      return c.old ? <>Cleared (was {old})</> : <>Cleared</>;
    case "more":
      return null; // its label says it all
  }
}

function Segments({ segs, timeZone }: { segs: ChangeSegment[]; timeZone?: string }) {
  return (
    <>
      {segs.map((s, i) =>
        s.time ? (
          <When key={i} iso={s.text} timeZone={timeZone} />
        ) : s.value ? (
          <Value key={i} text={s.text} />
        ) : (
          <Fragment key={i}>{s.text}</Fragment>
        ),
      )}
    </>
  );
}

/** A value from the record: a text node in mono, cut at CUT with the whole value on hover. */
function Value({ text }: { text: string }) {
  const cut = text.length > CUT;
  return (
    <span title={cut ? text : undefined} className="break-all rounded bg-inset px-1 font-mono">
      {cut ? `${text.slice(0, CUT)}…` : text}
    </span>
  );
}
