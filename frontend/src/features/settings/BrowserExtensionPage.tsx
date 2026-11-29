import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useState, type FormEvent } from "react";
import { Skeleton } from "@/components/Skeleton";
import { ApiError, api, type BrowserExtensionInfo, type OtlpToken } from "@/lib/api";
import { cn } from "@/lib/cn";
import { navigate } from "@/lib/route";
import { PageHeader } from "@/components/shell/PageHeader";
import { InlineError } from "@/components/InlineError";
import { SectionTitle } from "@/components/SectionTitle";
import { Select } from "@/components/forms/Select";
import { since, stamp } from "@/features/overview/time";
import { CopyValue } from "./CopyValue";
import {
  DEVICE_PLACEHOLDER,
  TOKEN_PLACEHOLDER,
  USER_PLACEHOLDER,
  intuneScript,
  managedJson,
  registryText,
} from "./browserPolicy";

const KEY = ["browser-extension"];

type Made = OtlpToken & { token: string };

/** Settings > Browser extension (ADR-0056 row 2): the policy values to copy for Group
 * Policy or Intune, and one revocable token per device. A token is shown once, right after
 * it is made, with that device's managed settings filled in; never again. */
export function BrowserExtensionPage() {
  const client = useQueryClient();
  const q = useQuery({ queryKey: KEY, queryFn: api.browserExtension });
  const [source, setSource] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [person, setPerson] = useState("");
  const d = q.data;
  const sourceId = source ?? d?.sources[0] ?? null;
  const create = useMutation({
    // The person rides along only to fill the settings shown once; the server keeps the
    // device name alone.
    mutationFn: (v: { device: string; user: string }) => api.newOtlpToken(sourceId ?? "", v.device),
    onSuccess: () => {
      setName("");
      setPerson("");
      void client.invalidateQueries({ queryKey: KEY });
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (name.trim()) create.mutate({ device: name.trim(), user: person.trim() });
  };
  return (
    <div className="flex min-w-0 flex-1 flex-col">
      <PageHeader title="Browser extension" />
      <div className="flex max-w-6xl flex-col gap-4 p-5">
        {q.isLoading ? (
          <Skeleton label="the browser extension" block="h-48" />
        ) : q.isError ? (
          <InlineError
            what="The browser extension"
            error={q.error}
            onRetry={() => void q.refetch()}
            retrying={q.isFetching}
          />
        ) : !d ? null : (
          <>
            <Policies d={d} />
            {d.sources.length === 0 ? (
              <section className="rounded-card border border-border bg-surface p-4 text-sm">
                <p className="font-semibold">Add a browser extension source first</p>
                <p className="mt-1 text-text-secondary">
                  Device tokens belong to a source that reads from the browser extension.{" "}
                  <button
                    type="button"
                    onClick={() => navigate("sources")}
                    className="text-accent-text hover:underline"
                  >
                    Add a source
                  </button>
                </p>
              </section>
            ) : (
              <>
                <form
                  aria-label="Create device token"
                  onSubmit={submit}
                  className="flex flex-wrap items-end gap-3 rounded-card border border-border bg-surface p-4 text-sm"
                >
                  <div className="basis-full">
                    <SectionTitle>New device token</SectionTitle>
                  </div>
                  {d.sources.length > 1 ? (
                    <label className="flex flex-col gap-1">
                      <span className="font-semibold">Source</span>
                      <Select
                        value={sourceId ?? ""}
                        onChange={setSource}
                        options={d.sources.map((s) => ({ value: s, label: s }))}
                      />
                    </label>
                  ) : null}
                  <label className="flex flex-col gap-1">
                    <span className="font-semibold">Device name</span>
                    <input
                      value={name}
                      onChange={(e) => setName(e.target.value)}
                      placeholder="ws-0100"
                      maxLength={80}
                      className="h-8 rounded border border-border-control bg-inset px-2 font-mono"
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="font-semibold">Person (optional)</span>
                    <input
                      value={person}
                      onChange={(e) => setPerson(e.target.value)}
                      placeholder="judy@example.com"
                      maxLength={200}
                      className="h-8 rounded border border-border-control bg-inset px-2 font-mono"
                    />
                  </label>
                  <button
                    type="submit"
                    disabled={create.isPending || !name.trim()}
                    className="h-8 rounded border border-border-strong px-3 hover:bg-surface-head disabled:opacity-50"
                  >
                    Create device token
                  </button>
                  <span className="basis-full text-text-muted">
                    One token per device: a revoked device stops alone, and a token read from one
                    device speaks for that device only.
                  </span>
                  {create.isError ? (
                    <p role="alert" className="basis-full text-danger">
                      {create.error instanceof ApiError
                        ? create.error.message
                        : "Could not create the token"}
                    </p>
                  ) : null}
                </form>
                {/* The token lives only in the mutation's result: Done (reset) drops it. */}
                <Settings
                  d={d}
                  made={create.data ?? null}
                  user={create.variables?.user ?? ""}
                  onDone={create.reset}
                />
                <DeviceTokens tokens={d.tokens.filter((t) => t.source_id === sourceId)} />
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt className="text-text-secondary">{label}</dt>
      <dd className="flex min-w-0 items-baseline gap-3">
        <span className="break-all font-mono text-xs">{value}</span>
        <CopyValue value={value} />
      </dd>
    </>
  );
}

/** The extension id, version, and each browser's force-install and private window policy. */
function Policies({ d }: { d: BrowserExtensionInfo }) {
  return (
    <section
      aria-label="Policy values"
      className="flex flex-col gap-3 rounded-card border border-border bg-surface p-4 text-sm"
    >
      <SectionTitle>Policy values</SectionTitle>
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1">
        <Row label="Extension id" value={d.extension_id} />
        <Row label="Version" value={d.version} />
        <Row label="Update URL" value={d.update_url} />
      </dl>
      <div className="flex flex-col gap-4">
        {d.policies.map((p) => (
          <div key={p.browser} className="flex flex-col gap-1">
            <h3 className="font-semibold">{p.browser}</h3>
            <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1">
              <Row label="Force-install policy" value={p.forcelist_key} />
              <Row label="Force-install value" value={p.forcelist_value} />
              <Row label="Private windows off" value={p.private_mode_value} />
            </dl>
          </div>
        ))}
      </div>
    </section>
  );
}

function Block({ title, text }: { title: string; text: string }) {
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <div className="flex items-baseline justify-between gap-3">
        <h3 className="font-semibold">{title}</h3>
        <CopyValue value={text} />
      </div>
      <pre className="overflow-x-auto rounded border border-border bg-inset p-2 font-mono text-xs">
        {text}
      </pre>
    </div>
  );
}

/** One device's managed settings: placeholders, or the token just made (shown once). */
function Settings({
  d,
  made,
  user,
  onDone,
}: {
  d: BrowserExtensionInfo;
  made: Made | null;
  /** The person given with the token; empty leaves `user` out (a shared device). */
  user: string;
  onDone: () => void;
}) {
  const v = {
    server_url: d.server_url,
    token: made?.token ?? TOKEN_PLACEHOLDER,
    user: made ? user : USER_PLACEHOLDER,
    device: made?.name ?? DEVICE_PLACEHOLDER,
  };
  const keys = d.policies.map((p) => p.settings_key);
  const title = made ? `Managed settings for ${made.name}` : "Managed settings";
  return (
    <section
      aria-label={title}
      className={cn(
        "flex flex-col gap-3 rounded-card border bg-surface p-4 text-sm",
        made ? "border-accent" : "border-border",
      )}
    >
      <SectionTitle>{title}</SectionTitle>
      {made ? (
        <p role="status" className="flex flex-wrap items-baseline gap-3 text-warn">
          Copy these now: the token is shown only this once.
          <button
            type="button"
            onClick={onDone}
            className="text-sm text-accent-text hover:underline"
          >
            Done
          </button>
        </p>
      ) : (
        <p className="text-text-secondary">
          Create a device token to fill these in for that device. The extension records nothing
          until server_url and token are both set. user names the person who uses the device and
          wins over the browser profile's own account; leave it out on a shared device.
        </p>
      )}
      <Block title="JSON" text={managedJson(v)} />
      <Block title="Group Policy (registry values)" text={registryText(v, keys)} />
      <Block title="Intune (platform script, run as system)" text={intuneScript(v, keys)} />
    </section>
  );
}

function DeviceTokens({ tokens }: { tokens: OtlpToken[] }) {
  const client = useQueryClient();
  const [confirm, setConfirm] = useState<string | null>(null);
  const revoke = useMutation({
    mutationFn: (t: OtlpToken) => api.revokeOtlpToken(t.source_id, t.token_id),
    onSuccess: () => {
      setConfirm(null);
      void client.invalidateQueries({ queryKey: KEY });
    },
  });
  const now = new Date().toISOString();
  return (
    <section
      aria-label="Device tokens"
      className="overflow-hidden rounded-card border border-border bg-surface"
    >
      <h2 className="border-b border-border bg-surface-head px-3 py-2 text-base font-semibold">
        Device tokens
      </h2>
      {tokens.length === 0 ? (
        <p className="px-3 py-3 text-sm text-text-secondary">No device tokens yet.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-border text-left text-text-secondary">
                <th className="px-3 py-2">Device</th>
                <th className="px-3 py-2">Token</th>
                <th className="px-3 py-2">Created</th>
                <th className="px-3 py-2">Last seen</th>
                <th className="px-3 py-2">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {tokens.map((t) => (
                <Fragment key={t.token_id}>
                  <tr
                    className={cn(
                      "border-b border-border last:border-0",
                      t.revoked_at && "text-text-muted",
                    )}
                  >
                    <td className="px-3 py-2 font-mono font-semibold">{t.name}</td>
                    <td className="px-3 py-2 font-mono">{t.prefix}…</td>
                    <td
                      className="px-3 py-2"
                      title={t.created_at ? `${stamp(t.created_at)} UTC` : undefined}
                    >
                      {t.created_at ? since(t.created_at, now) : "Unknown"}
                    </td>
                    <td
                      className="px-3 py-2"
                      title={t.last_used_at ? `${stamp(t.last_used_at)} UTC` : undefined}
                    >
                      {t.last_used_at ? since(t.last_used_at, now) : "Never"}
                      {t.machines?.[0] && t.machines[0].host !== t.name ? (
                        <>
                          {" from "}
                          <span className="font-mono">{t.machines[0].host}</span>
                        </>
                      ) : null}
                    </td>
                    <td className="px-3 py-2 text-right">
                      {t.revoked_at ? (
                        <span>Revoked {since(t.revoked_at, now)}</span>
                      ) : confirm === t.token_id ? (
                        <form
                          onSubmit={(e) => {
                            e.preventDefault();
                            revoke.mutate(t);
                          }}
                          className="flex justify-end gap-2"
                        >
                          <span className="text-text-secondary">{t.name} stops sending.</span>
                          {revoke.isError ? (
                            <span role="alert" className="text-danger">
                              Not revoked:{" "}
                              {revoke.error instanceof ApiError
                                ? revoke.error.message
                                : "the server did not answer"}
                            </span>
                          ) : null}
                          <button
                            type="submit"
                            disabled={revoke.isPending}
                            className="font-semibold text-danger hover:underline"
                          >
                            Revoke
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              revoke.reset();
                              setConfirm(null);
                            }}
                            className="text-text-secondary hover:underline"
                          >
                            Cancel
                          </button>
                        </form>
                      ) : (
                        <button
                          type="button"
                          aria-label={`Revoke ${t.name}`}
                          onClick={() => {
                            revoke.reset();
                            setConfirm(t.token_id);
                          }}
                          className="text-accent-text hover:underline"
                        >
                          Revoke
                        </button>
                      )}
                    </td>
                  </tr>
                  {t.last_error ? (
                    <tr className="border-b border-border last:border-0">
                      <td colSpan={5} className="px-3 pb-2 text-sm text-danger">
                        Last error{t.last_error_at ? ` ${since(t.last_error_at, now)}` : ""}:{" "}
                        {t.last_error}
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
