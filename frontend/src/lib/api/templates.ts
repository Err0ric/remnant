import { patch, post, put, request } from "./core";
import type { Source } from "./sources";

/** A template version that changed what a column means (F66 release safety). */
export interface TemplateChange {
  template_id: string;
  template_name: string;
  version: string;
  note: string;
  fields: string[];
  /** When this server first loaded the version: events from then on use it. */
  since: string | null;
  current: boolean;
  /** The note in plain words, for the Sources page; empty when the template has none. */
  summary?: string;
  affected: { kind: string; id: string; name: string; fields: string[] }[];
}

export interface TemplateInfo {
  id: string;
  name: string;
  version: string;
  description: string;
  category: string;
  envelope: "syslog" | "none";
  payload_format: string;
  class_uid: number;
  classification_default: "local_only" | "cloud_allowed";
}

export interface TemplateMatch {
  template_id: string;
  name: string;
  /** Share of sampled lines the template's match rules accept. */
  confidence: number;
  min_confidence: number;
  passes: boolean;
  /** Share of sampled lines parsed fully or partly. */
  parse_rate: number;
  /** OCSF columns filled per line, on average. */
  coverage: number;
}

export interface DraftSampleInput {
  kind: "file" | "pasted" | "none";
  path?: string;
  glob?: string;
  text?: string;
}

export interface DraftInfo {
  template_id: string;
  created_by: string;
  created_at: string;
  updated_at: string;
  sample: {
    kind: "file" | "pasted" | "none";
    path: string | null;
    glob: string | null;
    lines: number;
  };
  llm_call_id: string | null;
  /** Version of the approved template this draft would replace, if any. */
  replaces_version: string | null;
}

export interface Draft extends DraftInfo {
  yaml: string;
}

export interface DraftPreview {
  valid: boolean;
  errors: string[];
  tests: { name: string; passed: boolean; problems: string[] }[];
  lines: number;
  ok: number;
  partial: number;
  failed: number;
  rows: {
    line: number;
    raw: string;
    parse_status: string;
    parse_errors: string | null;
    class_uid: number | null;
    fields: Record<string, string | number | boolean | null>;
  }[];
  approvable: boolean;
  /** sha256 of exactly the YAML these results describe. */
  sha256: string;
}

export interface TemplateApproval {
  approval_id: string;
  template_id: string;
  version: string;
  sha256: string;
  approved_by: string;
  approved_at: string;
}

/** A reparse of a source's events stored without its template (ADR-0050 row 7). */
export interface ReparseJob {
  job_id: string;
  template_id: string;
  state: ReparseState;
  started_at: string;
  finished_at: string | null;
  rows_found: number;
  rows_rewritten: number;
  files_rewritten: number;
  time_min: string | null;
  time_max: string | null;
  error: string | null;
  /** The rule re-run over the rewritten rows; null until started. */
  rules_state?: ReparseRulesState | null;
  rules_run_at?: string | null;
  rules_finished_at?: string | null;
  rules_count?: number;
  rules_matched?: number;
  /** Alert items raised or grown. */
  rules_items?: number;
  rules_error?: string | null;
}

export type ReparseState = "running" | "done" | "failed" | "interrupted";
/** `partial`: some rules could not run; a start runs only those again. */
export type ReparseRulesState = ReparseState | "partial";

/** A rule a partial re-run could not run, and why. */
export interface ReparseRuleFailed {
  rule_id: string;
  title: string;
  error: string;
}

/** A source's latest reparse job, on the source list (admins only). */
export interface ReparseLast {
  job_id: string;
  state: ReparseState;
  finished_at: string | null;
  rows_rewritten: number;
  time_min: string | null;
  time_max: string | null;
  rules_state: ReparseRulesState | null;
  rules_run_at: string | null;
  rules_finished_at: string | null;
  rules_count: number;
  rules_matched: number;
  rules_items: number;
  rules_error: string | null;
  /** When partial: the rules to run again. */
  rules_failed: ReparseRuleFailed[];
  /** The rule re-run is offered or was started: a done job, or a stopped one that rewrote
   * the last waiting events (no later reparse would take them over). */
  rules_ready: boolean;
}

export interface ReparseStatus {
  source_id: string;
  template_id: string | null;
  template_available: boolean;
  /** Events stored without the template, inside the source's retention. */
  pending: number;
  job: ReparseJob | null;
}

export default {
  templates: () => request<TemplateInfo[]>("/api/templates"),
  templateChanges: () => request<TemplateChange[]>("/api/templates/changes"),
  drafts: () => request<DraftInfo[]>("/api/templates/drafts"),
  draft: (id: string) => request<Draft>(`/api/templates/drafts/${encodeURIComponent(id)}`),
  createDraft: (body: {
    template_id: string;
    from_template?: string | null;
    sample: DraftSampleInput;
  }) => request<Draft>("/api/templates/drafts", post(body)),
  updateDraft: (id: string, body: { yaml?: string; sample?: DraftSampleInput }) =>
    request<Draft>(`/api/templates/drafts/${encodeURIComponent(id)}`, put(body)),
  deleteDraft: (id: string) =>
    request<void>(`/api/templates/drafts/${encodeURIComponent(id)}`, { method: "DELETE" }),
  previewDraft: (id: string, yaml?: string) =>
    request<DraftPreview>(
      `/api/templates/drafts/${encodeURIComponent(id)}/preview`,
      post(yaml === undefined ? {} : { yaml }),
    ),
  aiDraft: (id: string, providerId: string) =>
    request<Draft>(
      `/api/templates/drafts/${encodeURIComponent(id)}/ai-draft`,
      post({ provider_id: providerId }),
    ),
  /** `sha256` is the preview the admin reviewed; the server refuses a draft saved since. */
  approveDraft: (id: string, sha256: string) =>
    request<TemplateApproval>(
      `/api/templates/drafts/${encodeURIComponent(id)}/approve`,
      post({ sha256 }),
    ),
  /** null is the generic parser, "auto" the Automatic one (ADR-0012). New lines only. */
  setSourceParser: (id: string, templateId: string | null) =>
    request<Source>(`/api/sources/${encodeURIComponent(id)}`, patch({ template_id: templateId })),
  /** Admins only. */
  reparseStatus: (id: string) =>
    request<ReparseStatus>(`/api/sources/${encodeURIComponent(id)}/reparse`),
  /** Admins only; audited. Runs in the background. */
  startReparse: (id: string) =>
    request<ReparseJob>(`/api/sources/${encodeURIComponent(id)}/reparse`, { method: "POST" }),
  /** Admins only; audited. Runs the enabled rules over a done job's rewritten rows, once;
   * after a partial run, only the rules that did not complete. */
  runReparseRules: (id: string, jobId: string) =>
    request<ReparseJob>(
      `/api/sources/${encodeURIComponent(id)}/reparse/${encodeURIComponent(jobId)}/rules`,
      { method: "POST" },
    ),
};
