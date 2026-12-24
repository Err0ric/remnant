import { setErrorCsrf } from "@/lib/clientErrors";
import { reportReached, reportUnreachable } from "@/lib/connectivity";
import type { PageWindow } from "./dashboard";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly code?: string,
    /** The server's X-Request-ID, to find the request in the server log. */
    public readonly requestId?: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** What a failed request says (owner, 2026-11-17): only a request that never got an
 * answer is "Can't reach the server"; a proxy that gave up or is overloaded says so. */
const NOT_REACHED = "Can't reach the server";
const GATEWAY_WORDS: Record<number, string> = {
  502: "The request took too long",
  503: "The server is busy",
  504: "The request took too long",
};

// Session CSRF token, set by the auth gate after sign-in. Sent on every write.
let csrfToken: string | null = null;
let onAuthLost: (() => void) | null = null;

export function setCsrfToken(token: string | null) {
  csrfToken = token;
}
setErrorCsrf(() => csrfToken);

// The Dashboard visit, sent with every request while it is open: its id, every part the
// page requests, and its window. The server writes the visit's audit row on the first
// request and skips the later ones that row already covers (handoff item 3).
let pageLoad: { id: string; parts: string; window: PageWindow | null } | null = null;

/** A new id: a UUID, or random hex where the browser has none. */
export function newId(): string {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Start a page visit that will request `parts`: a new id. */
export function startPageLoad(parts: readonly string[]): string {
  const id = newId();
  pageLoad = { id, parts: parts.join(","), window: null };
  return id;
}

/** The visit's window, set before the requests for it start. */
export function setPageLoadWindow(id: string, window: PageWindow) {
  if (pageLoad?.id === id) pageLoad.window = window;
}

/** End a page visit; a later visit's id is left alone. */
export function endPageLoad(id: string) {
  if (pageLoad?.id === id) pageLoad = null;
}

/** Called when the server says the session is gone, so the app can show sign-in. */
export function setAuthLostHandler(handler: (() => void) | null) {
  onAuthLost = handler;
}

/** `fetch`, where a request that never got an answer is an ApiError saying so (F40). */
async function send(path: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(path, init);
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err; // cancelled here
    reportUnreachable(); // the request never reached the server
    throw new ApiError(0, NOT_REACHED, "network_error");
  }
}

/** What an answer that is not ok says: the server's `detail` and `code`, else its status line. */
export async function errorWords(res: Response): Promise<{ detail: string; code?: string }> {
  let detail = `${res.status} ${res.statusText}`;
  let code: string | undefined;
  try {
    const body = (await res.json()) as { detail?: unknown; code?: string };
    if (typeof body.detail === "string") detail = body.detail;
    code = body.code;
  } catch {
    // Non-JSON error body: keep the status line.
  }
  return { detail, code };
}

/** The error of an answer that is not ok, in the server's words. A 502, 503, or 504
 * without the server's own code came from a proxy or gateway in front of it: plain words,
 * and the server is not called unreachable (owner, 2026-11-17). */
async function failure(res: Response): Promise<ApiError> {
  const { detail, code } = await errorWords(res);
  const gateway = code === undefined ? GATEWAY_WORDS[res.status] : undefined;
  if (gateway === undefined) reportReached();
  return new ApiError(
    res.status,
    gateway ?? detail,
    code,
    res.headers.get("X-Request-ID") ?? undefined,
  );
}

async function request<T>(path: string, init?: RequestInit, asText = false): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (method !== "GET" && csrfToken) headers["X-CSRF-Token"] = csrfToken;
  if (pageLoad) {
    headers["X-Page-Load"] = pageLoad.id;
    headers["X-Page-Load-Parts"] = pageLoad.parts;
    if (pageLoad.window) headers["X-Page-Load-Window"] = pageLoad.window;
  }
  const res = await send(path, { ...init, credentials: "same-origin", headers });
  if (!res.ok) {
    const err = await failure(res);
    if (err.code === "auth_required" || err.code === "setup_required") onAuthLost?.();
    throw err;
  }
  reportReached();
  if (res.status === 204) return undefined as T;
  if (asText) return (await res.text()) as T;
  return (await res.json()) as T;
}

/** The viewer's IANA time zone, so day charts are the viewer's days (owner, 2026-10-31). */
export function viewerZone(): string {
  try {
    return encodeURIComponent(Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC");
  } catch {
    return "UTC";
  }
}

const post = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });

const put = (body: unknown): RequestInit => ({ method: "PUT", body: JSON.stringify(body) });
const patch = (body: unknown): RequestInit => ({ method: "PATCH", body: JSON.stringify(body) });

/** Upload a YAML document (saved-search import) with the session's CSRF token. */
async function postYaml<T>(path: string, text: string): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/yaml",
  };
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  const res = await send(path, {
    method: "POST",
    credentials: "same-origin",
    headers,
    body: text,
  });
  if (!res.ok) throw await failure(res);
  return (await res.json().catch(() => ({}))) as T;
}

/** A POST whose answer is a file (the Claude hooks plugin zip), with the usual CSRF header
 * and error handling. */
async function postForFile(path: string, body: unknown): Promise<{ blob: Blob; headers: Headers }> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  const res = await send(path, {
    method: "POST",
    body: JSON.stringify(body),
    credentials: "same-origin",
    headers,
  });
  if (!res.ok) throw await failure(res);
  return { blob: await res.blob(), headers: res.headers };
}

async function requestText(path: string): Promise<string> {
  const res = await send(path, { credentials: "same-origin" });
  if (!res.ok) throw await failure(res);
  return res.text();
}

function queryString(values: Record<string, string | number | undefined>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(values)) if (v !== undefined && v !== "") q.set(k, String(v));
  const text = q.toString();
  return text ? `?${text}` : "";
}

// --- Response shapes the Dashboard maps over (owner, 2026-11-03; D194) ------------------
// A body without a list, or with something else where a list belongs, gets an empty list,
// so one odd response never takes the page down ("e.map is not a function").

function list<T>(v: unknown): T[] {
  return Array.isArray(v) ? (v as T[]) : [];
}

// For the area modules; "@/lib/api" gives only the names index.ts lists.
export { list, patch, post, postForFile, postYaml, put, queryString, request, requestText };
