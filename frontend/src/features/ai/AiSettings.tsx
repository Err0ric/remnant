import { PageHeader } from "@/components/shell/PageHeader";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { ApiError, api, type AiDetections, type AiWatch, type DataLevel } from "@/lib/api";
import { StatusBadge, StatusPicker } from "./StatusBadge";
import { Card } from "@/components/Card";
import { Select } from "@/components/forms/Select";
import { localDate, localDayBounds } from "@/lib/localTime";

// A card's sentence about itself is its body's first row, never in the header (DESIGN.md 7).
const INTRO = "px-3 pt-3 text-sm text-text-muted";

function message(err: unknown): string {
  return err instanceof ApiError ? err.message : "That did not work";
}

/** Admin settings for AI usage (ADR-0015 rows 1, 7, 9): watch, MCP rules, catalog. */
export function AiSettings() {
  return (
    <div className="flex min-w-0 flex-1 flex-col">
      <PageHeader title="AI watch and catalog" />
      <div className="flex flex-col gap-3 px-5 py-3">
        <WatchSettings />
        <McpRules />
        <CatalogList />
      </div>
    </div>
  );
}

function WatchSettings() {
  const client = useQueryClient();
  const watch = useQuery({ queryKey: ["ai-watch"], queryFn: api.aiWatch });
  const targets = useQuery({ queryKey: ["alert-targets"], queryFn: api.alertTargets });
  const [draft, setDraft] = useState<AiWatch | null>(null);
  const value = draft ?? watch.data ?? null;
  const save = useMutation({
    mutationFn: (v: AiWatch) => api.setAiWatch(v),
    onSuccess: () => {
      setDraft(null);
      void client.invalidateQueries({ queryKey: ["ai-watch"] });
    },
  });
  if (!value) return null;
  const set = (patch: Partial<AiWatch>) => setDraft({ ...value, ...patch });
  return (
    <Card title="AI watch">
      <p className={INTRO}>
        Alerts the first time an AI service or MCP server that is not approved is seen for a person
        or machine, and when sensitive data is sent to Claude Code; and the AI detections below, on
        Copilot records, agent sessions, and paste sites. Summaries only. Also the working hours AI
        usage counts activity against.
      </p>
      <div className="flex flex-col gap-2 px-3 py-3 text-sm">
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            checked={value.enabled}
            onChange={(e) => set({ enabled: e.target.checked })}
          />
          <span className="font-semibold">Watch for new AI use</span>
        </label>
        <label className="flex items-center gap-2 pl-6">
          <input
            type="checkbox"
            checked={value.include_unreviewed}
            onChange={(e) => set({ include_unreviewed: e.target.checked })}
          />
          <span>Also alert on Unreviewed services and servers (not only Not approved)</span>
        </label>
        <label className="flex items-center gap-2 pl-6">
          <input
            type="checkbox"
            checked={value.sensitive}
            onChange={(e) => set({ sensitive: e.target.checked })}
          />
          <span>
            Alert on sensitive-data signals (keys, card numbers, SSNs), unless the service is set to
            allow Confidential data
          </span>
        </label>
        <label className="flex items-center gap-2 pl-6">
          <input
            type="checkbox"
            checked={value.agents ?? false}
            onChange={(e) => set({ agents: e.target.checked })}
          />
          <span>
            Alert when an AI agent changes: a new tool, MCP server, or model, or a busy hour
          </span>
        </label>
        {(targets.data ?? []).length === 0 ? (
          // No list to choose from: the label leads the sentence, so it is not left alone.
          <p className="pl-6">
            <span className="text-text-secondary">Send to: </span>
            <span className="text-text-muted">
              no alert targets yet; add one under Alert targets. Sightings are still recorded in the
              audit log.
            </span>
          </p>
        ) : (
          // A labelled group, not a legend: a legend sits outside the flex box and its gap.
          <div role="group" aria-labelledby="ai-watch-send-to" className="flex flex-col gap-1 pl-6">
            <span id="ai-watch-send-to" className="text-text-secondary">
              Send to
            </span>
            {(targets.data ?? []).map((t) => (
              <label key={t.target_id} className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={value.target_ids.includes(t.target_id)}
                  onChange={() =>
                    set({
                      target_ids: value.target_ids.includes(t.target_id)
                        ? value.target_ids.filter((x) => x !== t.target_id)
                        : [...value.target_ids, t.target_id],
                    })
                  }
                />
                <span>{t.name}</span>
              </label>
            ))}
          </div>
        )}
        <WorkingHours value={value} set={set} />
        <Detections value={value} set={set} />
        {save.isError ? (
          <p role="alert" className="text-danger">
            {message(save.error)}
          </p>
        ) : null}
        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={!draft || save.isPending}
            onClick={() => draft && save.mutate(draft)}
            // Disabled, it keeps the primary's fill at the subtle accent level (its label in
            // --accent-text, AA in both themes), not a dimmed fill that sinks into the dark card
            // nor an outline that reads as the secondary buttons below.
            className="h-8 rounded bg-accent px-4 font-semibold text-on-accent hover:brightness-110 disabled:bg-accent-subtle disabled:text-accent-text disabled:hover:brightness-100"
          >
            {save.isPending ? "Saving…" : "Save"}
          </button>
          {draft ? (
            <button
              type="button"
              onClick={() => setDraft(null)}
              className="h-8 rounded border border-border-strong px-3"
            >
              Cancel
            </button>
          ) : (
            <span className="text-text-muted">No changes</span>
          )}
        </div>
      </div>
    </Card>
  );
}

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

/** "08:30" as the app reads a time (DESIGN.md section 3): "8:30 AM"; "24:00" is midnight. */
function clock(hm: string): string {
  if (hm === "24:00") return "12:00 AM (midnight)";
  const [h = 0, m = 0] = hm.split(":").map(Number);
  return `${h % 12 || 12}:${String(m).padStart(2, "0")} ${h < 12 ? "AM" : "PM"}`;
}

/** The same wall time in the install's zone, read in the viewer's: "3:00 AM". Today's date,
 * so a clock change between now and then is not counted. */
function inViewerZone(hm: string, zone: string): string {
  const [h = 0, m = 0] = hm.split(":").map(Number);
  const day = localDate(new Date(), zone);
  const at = Date.parse(localDayBounds(day, zone).start) + (h * 60 + m) * 60_000;
  return new Date(at).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
}

// Every half hour, stored as "HH:MM"; the end's last choice is midnight ("24:00").
const TIMES = Array.from(
  { length: 48 },
  (_, i) => `${String(Math.floor(i / 2)).padStart(2, "0")}:${i % 2 ? "30" : "00"}`,
).map((t) => ({ value: t, label: clock(t) }));

interface WorkingHoursProps {
  value: AiWatch;
  set: (patch: Partial<AiWatch>) => void;
}

/** Working hours for AI usage's After hours flag (ADR-0054 row 7, D283). */
function WorkingHours({ value, set }: WorkingHoursProps) {
  const toggle = (d: number) =>
    set({
      work_days: value.work_days.includes(d)
        ? value.work_days.filter((x) => x !== d)
        : [...value.work_days, d].sort((a, b) => a - b),
    });
  const viewer = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const yours =
    viewer !== value.timezone
      ? ` That is ${inViewerZone(value.work_start, value.timezone)} to ${inViewerZone(value.work_end, value.timezone)} your time.`
      : "";
  return (
    <fieldset className="flex flex-col gap-1 pl-6">
      <legend className="text-text-secondary">Working hours</legend>
      <span className="text-text-muted">
        AI usage marks activity outside these hours as After hours, in the install&apos;s time zone
        ({value.timezone}).{yours}
      </span>
      <div className="flex flex-wrap items-center gap-3">
        {DAYS.map((d, i) => (
          <label key={d} className="flex items-center gap-1">
            <input
              type="checkbox"
              checked={value.work_days.includes(i)}
              onChange={() => toggle(i)}
            />
            <span>{d}</span>
          </label>
        ))}
        <span className="flex items-center gap-2">
          <Select
            aria-label="Working hours start"
            value={value.work_start}
            onChange={(v) => set({ work_start: v })}
            options={TIMES}
          />
          <span>to</span>
          <Select
            aria-label="Working hours end"
            value={value.work_end}
            onChange={(v) => set({ work_end: v })}
            options={[...TIMES.slice(1), { value: "24:00", label: clock("24:00") }]}
          />
        </span>
      </div>
    </fieldset>
  );
}

interface NumberFieldProps {
  label: string;
  value: number;
  min: number;
  max: number;
  onChange: (v: number) => void;
}

function NumberField({ label, value, min, max, onChange }: NumberFieldProps) {
  return (
    <input
      type="number"
      aria-label={label}
      min={min}
      max={max}
      value={Number.isNaN(value) ? "" : value}
      onChange={(e) => onChange(e.target.value === "" ? NaN : Number(e.target.value))}
      className="h-7 w-28 rounded border border-border-control bg-inset px-2 tabular-nums"
    />
  );
}

interface DetectionsProps {
  value: AiWatch;
  set: (patch: Partial<AiWatch>) => void;
}

function count(values: string[], one: string, many: string): string {
  const n = values.filter((x) => x.trim()).length;
  return n === 1 ? `1 ${one}` : `${n} ${many}`;
}

interface LinesProps {
  label: string;
  values: string[];
  onChange: (values: string[]) => void;
  placeholder?: string;
}

/** A list edited as one value per line: paste sites, label ids, connector ids. */
function Lines({ label, values, onChange, placeholder }: LinesProps) {
  return (
    <label className="flex flex-col gap-1 pl-6">
      <span className="text-text-secondary">{label}</span>
      <textarea
        value={values.join("\n")}
        onChange={(e) => onChange(e.target.value.split("\n"))}
        placeholder={placeholder}
        rows={Math.min(14, Math.max(4, values.length))}
        className="w-80 max-w-full rounded border border-border-control bg-inset px-2 py-1 font-mono"
      />
    </label>
  );
}

/** AI Watch's detections (ADR-0055 rules 1 to 7): each one's switch and settings. */
function Detections({ value, set }: DetectionsProps) {
  const d = value.detections;
  const put = (patch: Partial<AiDetections>) => set({ detections: { ...d, ...patch } });
  type Switch =
    | "mcp_failures"
    | "session_tokens"
    | "paste_site"
    | "copilot_jailbreak"
    | "copilot_xpia"
    | "copilot_label"
    | "copilot_connector";
  const rule = (key: Switch & keyof AiDetections, name: string, note?: string) => (
    <label className="flex flex-wrap items-center gap-2">
      <input
        type="checkbox"
        checked={Boolean(d[key])}
        onChange={(e) => put({ [key]: e.target.checked })}
      />
      <span>{name}</span>
      {note ? <span className="text-text-muted">{note}</span> : null}
    </label>
  );
  const noLabels = !d.labels.some((x) => x.trim());
  // Part of AI Watch: shown off and not editable while its switch is off (the help says so).
  return (
    <fieldset
      disabled={!value.enabled}
      className={`flex flex-col gap-2 pl-6 ${value.enabled ? "" : "opacity-60"}`}
    >
      <legend className="text-text-secondary">AI detections</legend>
      <span className="text-text-muted">
        While Watch for new AI use is on, each raises an alert on Alerts (High for Microsoft&apos;s
        own marks, Medium for the rest), one per person and hour, from names, ids, counts, and times
        only, and none is sent to alert targets.
      </span>
      {rule("copilot_jailbreak", "Copilot jailbreak detected (Microsoft marked it)")}
      {rule("copilot_xpia", "Copilot read a resource Microsoft marked as cross-prompt injection")}
      {rule(
        "copilot_label",
        "Copilot read a file with one of these sensitivity labels",
        noLabels ? "Off until you add a label id" : undefined,
      )}
      <Lines
        label={`Sensitivity label ids, one per line (${count(d.labels, "label", "labels")})`}
        values={d.labels}
        onChange={(labels) => put({ labels })}
        placeholder="00000000-0000-4000-8000-000000000000"
      />
      {rule("copilot_connector", "Copilot used a plugin or agent not on the allowed list")}
      <Lines
        label={`Plugin and agent ids you allow, one per line (${count(d.connectors, "id", "ids")}); BingWebSearch, Copilot's own web search, is on the list at first`}
        values={d.connectors}
        onChange={(connectors) => put({ connectors })}
      />
      {rule("mcp_failures", "Agent MCP call followed by failures")}
      <span className="flex flex-wrap items-center gap-2 pl-6">
        <span>At least</span>
        <NumberField
          label="Failures"
          value={d.failures}
          min={1}
          max={100}
          onChange={(v) => put({ failures: v })}
        />
        <span>tool calls failed or interrupted within</span>
        <NumberField
          label="Minutes"
          value={d.minutes}
          min={1}
          max={60}
          onChange={(v) => put({ minutes: v })}
        />
        <span>minutes of a call to an MCP server, in one session</span>
      </span>
      {rule("session_tokens", "Excessive tokens in one session")}
      <span className="flex flex-wrap items-center gap-2 pl-6">
        <span>More than</span>
        <NumberField
          label="Tokens"
          value={d.tokens}
          min={1000}
          max={10_000_000_000}
          onChange={(v) => put({ tokens: v })}
        />
        <span>input and output tokens ({d.tokens.toLocaleString()}), without cache</span>
      </span>
      {rule("paste_site", "Contact with a paste site on a day with AI use")}
      <Lines
        label={`Paste sites, one domain per line (${count(d.paste_domains, "site", "sites")})`}
        values={d.paste_domains}
        onChange={(paste_domains) => put({ paste_domains })}
      />
    </fieldset>
  );
}

function McpRules() {
  const client = useQueryClient();
  const rules = useQuery({ queryKey: ["ai-mcp-rules"], queryFn: api.aiMcpRules });
  const [pattern, setPattern] = useState("");
  const [status, setStatus] = useState<"approved" | "not_approved">("approved");
  const change = useMutation({
    mutationFn: (v: { pattern: string; status: "approved" | "not_approved" | null }) =>
      api.setAiMcpRule(v.pattern, v.status),
    onSuccess: () => {
      setPattern("");
      void client.invalidateQueries({ queryKey: ["ai-mcp-rules"] });
      void client.invalidateQueries({ queryKey: ["ai-usage"] });
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (pattern.trim()) change.mutate({ pattern: pattern.trim(), status });
  };
  return (
    <Card title="MCP server rules">
      <p className={INTRO}>
        A server name, or a prefix ending in * (for example github or internal-*). Exact names win
        over prefixes. Servers with no rule are Unreviewed.
      </p>
      <form
        onSubmit={submit}
        aria-label="Add MCP rule"
        className="flex flex-wrap items-center gap-2 px-3 py-3 text-sm"
      >
        <label htmlFor="mcp-pattern" className="sr-only">
          Server name or prefix
        </label>
        <input
          id="mcp-pattern"
          value={pattern}
          onChange={(e) => setPattern(e.target.value)}
          placeholder="github or internal-*"
          maxLength={121}
          className="h-8 min-w-0 flex-[1_1_200px] rounded border border-border-control bg-inset px-2 font-mono"
        />
        <Select
          aria-label="Rule"
          value={status}
          onChange={(v) => setStatus(v as "approved" | "not_approved")}
          options={[
            { value: "approved", label: "Approved" },
            { value: "not_approved", label: "Not approved" },
          ]}
        />
        <button
          type="submit"
          disabled={change.isPending}
          className="h-8 rounded border border-border-strong px-3 hover:bg-surface-head"
        >
          Add rule
        </button>
        {change.isError ? (
          <span role="alert" className="text-danger">
            {message(change.error)}
          </span>
        ) : null}
      </form>
      {(rules.data ?? []).length ? (
        <ul className="border-t border-border text-sm">
          {(rules.data ?? []).map((r) => (
            <li
              key={r.pattern}
              className="flex flex-wrap items-center gap-3 border-b border-border px-3 py-1.5 last:border-0"
            >
              <span className="font-mono">{r.pattern}</span>
              <StatusBadge status={r.status} />
              <button
                type="button"
                onClick={() => change.mutate({ pattern: r.pattern, status: null })}
                aria-label={`Remove rule ${r.pattern}`}
                className="ml-auto text-text-secondary hover:text-text"
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      ) : null}
    </Card>
  );
}

const LEVELS: DataLevel[] = ["public", "internal", "confidential"];
const LEVEL_LABEL: Record<DataLevel, string> = {
  public: "Public",
  internal: "Internal",
  confidential: "Confidential",
};

function CatalogList() {
  const client = useQueryClient();
  const catalog = useQuery({ queryKey: ["ai-catalog"], queryFn: api.aiCatalog });
  const [form, setForm] = useState({ id: "", name: "", vendor: "", kind: "chat", domains: "" });
  const refresh = () => {
    void client.invalidateQueries({ queryKey: ["ai-catalog"] });
    void client.invalidateQueries({ queryKey: ["ai-usage"] });
  };
  const status = useMutation({
    mutationFn: (v: { id: string; status: "approved" | "not_approved" | "unreviewed" }) =>
      api.setAiServiceStatus(v.id, v.status),
    onSuccess: refresh,
  });
  const add = useMutation({
    mutationFn: () =>
      api.addAiService({
        ...form,
        domains: form.domains.split(/[\s,]+/).filter(Boolean),
      }),
    onSuccess: () => {
      setForm({ id: "", name: "", vendor: "", kind: "chat", domains: "" });
      refresh();
    },
  });
  // The most sensitive data allowed to the service (ADR-0020 row 4): set to Confidential,
  // its sensitive-data signals raise no alert.
  const level = useMutation({
    mutationFn: (v: { id: string; level: DataLevel | null }) => api.setAiDataLevel(v.id, v.level),
    onSuccess: refresh,
  });
  const remove = useMutation({ mutationFn: api.deleteAiService, onSuccess: refresh });
  return (
    <Card title="AI service catalog">
      <p className={INTRO}>
        Every service the network view recognizes, by domain. Mark them here before they show up, or
        add your own (an internal model gateway, a vendor not listed). Allowed data is the most
        sensitive data the service may receive: with Confidential, its sensitive-data signals raise
        no alert.
      </p>
      <form
        aria-label="Add AI service"
        onSubmit={(e) => {
          e.preventDefault();
          add.mutate();
        }}
        // Domains gets two shares, so its placeholder fits at 1280px and up.
        className="grid gap-2 px-3 py-3 text-sm md:grid-cols-[repeat(4,minmax(0,1fr))_minmax(0,2fr)_auto]"
      >
        {(
          [
            ["id", "Id (internal_llm)"],
            ["name", "Name"],
            ["vendor", "Vendor"],
          ] as const
        ).map(([key, ph]) => (
          <input
            key={key}
            aria-label={ph}
            placeholder={ph}
            value={form[key]}
            onChange={(e) => setForm((f) => ({ ...f, [key]: e.target.value }))}
            className="h-8 min-w-0 rounded border border-border-control bg-inset px-2"
          />
        ))}
        <Select
          aria-label="Kind"
          value={form.kind}
          onChange={(v) => setForm((f) => ({ ...f, kind: v }))}
          options={[
            "chat",
            "api",
            "coding",
            "agent_platform",
            "mcp_registry",
            "image",
            "meetings",
            "writing",
            "non_usage",
          ].map((k) => ({
            value: k,
            label: k === "non_usage" ? "not AI use (ad or measurement tag)" : k.replace("_", " "),
          }))}
        />
        <input
          aria-label="Domains"
          placeholder="Domains (llm.corp.example)"
          value={form.domains}
          onChange={(e) => setForm((f) => ({ ...f, domains: e.target.value }))}
          className="h-8 min-w-0 rounded border border-border-control bg-inset px-2 font-mono"
        />
        <button
          type="submit"
          disabled={add.isPending}
          className="h-8 rounded border border-border-strong px-3 hover:bg-surface-head"
        >
          Add service
        </button>
        {add.isError ? (
          <span role="alert" className="text-danger md:col-span-6">
            {message(add.error)}
          </span>
        ) : null}
      </form>
      <div className="overflow-x-auto border-t border-border">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-border text-text-secondary">
              <th className="px-3 py-2 text-left">Service</th>
              <th className="px-3 py-2 text-left">Domains</th>
              <th className="w-40 whitespace-nowrap px-3 py-2 text-left">Review</th>
              <th className="w-40 whitespace-nowrap px-3 py-2 text-left">Allowed data</th>
              <th className="px-3 py-2" aria-label="Actions" />
            </tr>
          </thead>
          <tbody>
            {(catalog.data ?? []).map((s) => (
              <tr key={s.id} className="border-b border-border last:border-0">
                <td className="px-3 py-1.5">
                  <span className="font-semibold">{s.name}</span>
                  <span className="text-text-muted"> · {s.vendor || "custom"}</span>
                </td>
                <td className="px-3 py-1.5 font-mono text-text-secondary">
                  {s.domains.join(", ")}
                </td>
                <td className="w-40 whitespace-nowrap px-3 py-1.5">
                  <StatusPicker
                    label={s.name}
                    value={s.status}
                    onChange={(v) => status.mutate({ id: s.id, status: v })}
                  />
                </td>
                <td className="w-40 whitespace-nowrap px-3 py-1.5">
                  <Select
                    aria-label={`Allowed data for ${s.name}`}
                    value={s.data_level ?? ""}
                    onChange={(v) =>
                      level.mutate({ id: s.id, level: (v || null) as DataLevel | null })
                    }
                    options={[
                      { value: "", label: "Not set" },
                      ...LEVELS.map((l) => ({ value: l, label: LEVEL_LABEL[l] })),
                    ]}
                  />
                </td>
                <td className="px-3 py-1.5 text-right">
                  {s.custom ? (
                    <button
                      type="button"
                      onClick={() => remove.mutate(s.id)}
                      aria-label={`Remove ${s.name}`}
                      className="text-text-secondary hover:text-text"
                    >
                      Remove
                    </button>
                  ) : null}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {level.isError ? (
        <p role="alert" className="border-t border-border px-3 py-2 text-sm text-danger">
          {message(level.error)}
        </p>
      ) : null}
    </Card>
  );
}
