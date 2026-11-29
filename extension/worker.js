// Service worker (ADR-0056 rows 2, 3, 5, and 7). It turns the content script's counts into
// records the receiver accepts, keeps them in a capped offline queue, and sends them every
// 5 minutes to <server_url>/browser/v1/events with the device's token and no cookies.
// With no managed server_url and token it records nothing; on 401 or 403 it keeps the
// queue and tries again hourly, or at once when the managed settings change. Each record is built from named fields only, so
// nothing else a message carries can reach the server.
"use strict";

const ALARM = "send";
const PERIOD_MIN = 5;
const QUEUE_CAP = 5000; // records kept while offline; the oldest are dropped
const PER_REQUEST = 500; // the receiver's cap
const MAX_BYTES = 60 * 1024; // under the receiver's 64 KB
const MAX_FILES = 100; // per upload record, the receiver's cap
const MAX_BACKOFF_MS = 6 * 60 * 60 * 1000;
const REFUSED_RETRY_MS = 60 * 60 * 1000; // after a 401 or 403: hourly, or at a settings change
const DAY_MS = 24 * 60 * 60 * 1000;
const HOST_RE = /^(?=.{3,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
const local = chrome.storage.local;
const manifest = chrome.runtime.getManifest();
// The content script's hosts: the built manifest's host permissions also name the server.
const SITES = (manifest.content_scripts?.[0]?.matches || []).map((p) =>
  p.replace(/^https:\/\/\*\.|\/\*$/g, ""),
);

// Serializes every queue write, so records arriving together are all kept.
let chain = Promise.resolve();
const serial = (fn) => (chain = chain.then(fn, fn));

const text = (v) => {
  if (typeof v !== "string") return undefined;
  return (
    v
      .replace(/[\x00-\x1f\x7f]|\p{Cs}/gu, "") // controls and lone surrogates
      .trim()
      .match(/[\s\S]{0,200}/u)[0] // 200 code points; a surrogate pair is never split
      .trim() || undefined
  );
};
const int = (v, max) => Math.min(max, Math.max(0, Math.round(Number.isFinite(v) ? v : 0)));
const iso = (ms) => new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");
const ext = (name) => {
  const m = /.\.([A-Za-z0-9]{1,16})$/.exec(name);
  return m ? m[1].toLowerCase() : undefined;
};

async function settings() {
  let s;
  try {
    s = await chrome.storage.managed.get(null);
  } catch {
    return null;
  }
  const token = typeof s.token === "string" ? s.token.trim() : "";
  let url;
  try {
    url = new URL(String(s.server_url || ""));
  } catch {
    return null;
  }
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if (!token || !(url.protocol === "https:" || (url.protocol === "http:" && loopback))) return null;
  const endpoint = url.origin + url.pathname.replace(/\/+$/, "") + "/browser/v1/events";
  return { endpoint, token, user: text(s.user), device: text(s.device) };
}

// The managed user (the work account) when set, else the profile's signed-in account.
let profile;
async function account(s) {
  profile ??= Promise.resolve()
    .then(() => chrome.identity.getProfileUserInfo({ accountStatus: "ANY" }))
    .then(
      (info) => text(info && info.email),
      () => undefined,
    );
  return s.user || (await profile);
}

// The records one message becomes, from named fields only; none for anything unexpected.
function build(msg, who, device) {
  const host = typeof msg.host === "string" ? msg.host.toLowerCase() : "";
  if (!HOST_RE.test(host) || !SITES.some((d) => host === d || host.endsWith("." + d))) return [];
  const time = Number.isFinite(msg.time) ? msg.time : Date.now();
  const base = { time: iso(time), host, extension_version: manifest.version };
  if (who) base.account = who;
  if (device) base.device = device;
  if (msg.kind === "prompt" || msg.kind === "paste") {
    return [{ kind: msg.kind, ...base, count: 1, total_chars: int(msg.total_chars, 10_000_000) }];
  }
  if (msg.kind === "visit" && Number.isFinite(msg.start) && Number.isFinite(msg.end)) {
    const end = Math.max(msg.start, msg.end);
    const start = Math.max(msg.start, end - DAY_MS);
    const seconds = int(msg.active_seconds, Math.floor((end - start) / 1000));
    const span = { start: iso(start), end: iso(end), active_seconds: seconds };
    return [{ kind: "visit", ...base, time: iso(end), ...span }];
  }
  if (msg.kind === "upload" && Array.isArray(msg.files)) {
    const files = msg.files.map((f) => {
      const name = text(f && f.name) || "unnamed";
      return { name, type: ext(name), size: int(f && f.size, 100 * 2 ** 30) };
    });
    const out = [];
    for (let i = 0; i < files.length; i += MAX_FILES) {
      const part = files.slice(i, i + MAX_FILES);
      const bytes = Math.min(
        100 * 2 ** 30,
        part.reduce((n, f) => n + f.size, 0),
      );
      out.push({ kind: "upload", ...base, count: part.length, total_bytes: bytes, files: part });
    }
    return out;
  }
  return [];
}

async function record(msg) {
  const s = await settings();
  if (!s || !msg || typeof msg !== "object") return;
  const records = build(msg, await account(s), s.device);
  if (!records.length) return;
  await serial(async () => {
    const { queue = [], next = 1 } = await local.get(["queue", "next"]);
    records.forEach((r, i) => queue.push({ n: next + i, r }));
    await local.set({ queue: queue.slice(-QUEUE_CAP), next: next + records.length });
  });
}

// The oldest records that fit one request: at most 500 and under 60 KB.
function take(queue) {
  const out = [];
  let bytes = 16;
  for (const item of queue) {
    const size = new TextEncoder().encode(JSON.stringify(item.r)).length + 1;
    if (out.length === PER_REQUEST || (out.length && bytes + size > MAX_BYTES)) break;
    out.push(item);
    bytes += size;
  }
  return out;
}

async function fingerprint(s) {
  const data = new TextEncoder().encode(s.endpoint + "\n" + s.token);
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", data));
  return Array.from(hash, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function backoff(retryAfterS) {
  const { failures = 0 } = await local.get("failures");
  const wait = Math.max(
    Math.min(PERIOD_MIN * 60_000 * 2 ** failures, MAX_BACKOFF_MS),
    (retryAfterS || 0) * 1000,
  );
  await local.set({ failures: failures + 1, retry_at: Date.now() + wait });
}

// Posts items. A 400 or 413 is split in halves down to the one record refused, so a bad
// record never costs the good ones with it. Resolves false when sending must stop for now.
async function post(s, fp, items) {
  let res;
  try {
    res = await fetch(s.endpoint, {
      method: "POST",
      credentials: "omit",
      cache: "no-store",
      headers: { Authorization: `Bearer ${s.token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ records: items.map((i) => i.r) }),
      signal: AbortSignal.timeout(30_000),
    });
  } catch {
    return backoff().then(() => false);
  }
  if (res.status === 401 || res.status === 403) {
    // Refused: a revoked token, or the source turned off for now. The queue is kept.
    const retry_at = Date.now() + REFUSED_RETRY_MS;
    return local.set({ refused: fp, failures: 0, retry_at }).then(() => false);
  }
  if ((res.status === 400 || res.status === 413) && items.length > 1) {
    const half = Math.ceil(items.length / 2);
    return (await post(s, fp, items.slice(0, half))) && post(s, fp, items.slice(half));
  }
  if (!res.ok && !(res.status === 400 || res.status === 413)) {
    return backoff(Number(res.headers.get("Retry-After"))).then(() => false);
  }
  // Sent, or the one record the receiver refuses for good: off the queue.
  const done = new Set(items.map((i) => i.n));
  await serial(async () => {
    const { queue = [] } = await local.get("queue");
    await local.set({
      queue: queue.filter((i) => !done.has(i.n)),
      failures: 0,
      retry_at: 0,
      refused: "",
    });
  });
  return true;
}

let sending = null;
async function flush() {
  const s = await settings();
  if (!s) return;
  const fp = await fingerprint(s);
  const state = await local.get(["refused", "retry_at"]);
  const changed = state.refused && state.refused !== fp; // new settings since a refusal
  if (!changed && Date.now() < (state.retry_at || 0)) return;
  if (changed) await local.set({ refused: "" }); // one attempt at once; then backoff holds
  for (;;) {
    const { queue = [] } = await local.get("queue");
    const chunk = take(queue);
    if (!chunk.length || !(await post(s, fp, chunk))) return;
  }
}
const send = () => (sending ??= flush().finally(() => (sending = null)));

async function ensureAlarm() {
  if (!(await chrome.alarms.get(ALARM))) {
    // A random offset per browser, so a fleet does not post at the same moment.
    const delayInMinutes = 0.5 + Math.random() * PERIOD_MIN;
    await chrome.alarms.create(ALARM, { delayInMinutes, periodInMinutes: PERIOD_MIN });
  }
}

chrome.runtime.onMessage.addListener((msg, sender) => {
  if (sender.id === chrome.runtime.id) record(msg).catch(() => {});
});
chrome.alarms.onAlarm.addListener((alarm) => alarm.name === ALARM && send());
chrome.storage.onChanged.addListener((_, area) => area === "managed" && send());
chrome.runtime.onInstalled.addListener(ensureAlarm);
chrome.runtime.onStartup.addListener(ensureAlarm);
ensureAlarm();
