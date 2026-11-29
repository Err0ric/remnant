// Small hand-written fakes of chrome.*, fetch, the clock, and the DOM, so the extension's
// scripts run in Node exactly as shipped (loaded with node:vm), with no browser at all.
import { readFileSync } from "node:fs";
import vm from "node:vm";

const DIR = new URL("../", import.meta.url);
export const manifest = JSON.parse(readFileSync(new URL("manifest.json", DIR), "utf8"));
export const T0 = Date.parse("2026-11-20T09:00:00Z");

export function clock(t = T0) {
  const c = { t };
  c.Date = class extends Date {
    constructor(...args) {
      super(...(args.length ? args : [c.t]));
    }
    static now() {
      return c.t;
    }
  };
  return c;
}

function area(data) {
  return {
    data,
    async get(keys) {
      const names = keys == null ? Object.keys(data) : [keys].flat();
      return structuredClone(
        Object.fromEntries(names.filter((k) => k in data).map((k) => [k, data[k]])),
      );
    },
    async set(obj) {
      Object.assign(data, structuredClone(obj));
    },
  };
}

export function fakeChrome({ managed = {}, email = "", built = manifest } = {}) {
  const on = { message: [], alarm: [], installed: [], startup: [], changed: [] };
  const hook = (list) => ({ addListener: (f) => list.push(f) });
  const alarms = new Map();
  const sent = [];
  const local = area({});
  const chrome = {
    storage: {
      local,
      managed: { get: async () => structuredClone(managed) },
      onChanged: hook(on.changed),
    },
    alarms: {
      get: async (name) => alarms.get(name),
      create: async (name, info) => void alarms.set(name, { name, ...info }),
      onAlarm: hook(on.alarm),
    },
    runtime: {
      id: "ext-id",
      getManifest: () => structuredClone(built),
      onMessage: hook(on.message),
      onInstalled: hook(on.installed),
      onStartup: hook(on.startup),
      sendMessage: async (msg) => void sent.push(structuredClone(msg)),
    },
    identity: { getProfileUserInfo: async () => ({ email, id: "" }) },
  };
  return { chrome, on, alarms, sent, store: local.data, managed };
}

// Answers each request with the next status, or with what a function of the body says.
export function fakeFetch(...statuses) {
  const calls = [];
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    let status = statuses.length > 1 ? statuses.shift() : (statuses[0] ?? 200);
    if (typeof status === "function") status = status(body);
    calls.push({ url, init, body, status });
    return { status, ok: status < 300, headers: new Headers() };
  };
  return { fetch, calls };
}

const tick = () => new Promise((r) => setImmediate(r));

export function loadWorker({ chrome, fetch, time = clock() }) {
  const ctx = vm.createContext({
    chrome,
    fetch,
    crypto,
    TextEncoder,
    URL,
    AbortSignal,
    Date: time.Date,
  });
  vm.runInContext(readFileSync(new URL("worker.js", DIR), "utf8"), ctx, { filename: "worker.js" });
  return ctx;
}

// Delivers content-script messages to the worker and waits for them to be queued.
export async function deliver(f, msgs) {
  for (const msg of msgs) f.on.message.forEach((l) => l(structuredClone(msg), { id: "ext-id" }));
  await tick();
}

export async function alarm(f) {
  await Promise.all(f.on.alarm.map((l) => l({ name: "send" })));
}

// Elements: only what the content script may touch.
// Matches one simple selector: a tag, an [attribute], or an [attribute='value'].
function matches(el, selector) {
  const m = /^([a-z]+)?(?:\[([\w-]+)(?:='([^']*)')?\])?$/.exec(selector.trim());
  if (!m) throw new Error(`the fake cannot match ${selector}`);
  const [, tag, attr, value] = m;
  if (tag && el.tagName !== tag.toUpperCase()) return false;
  if (!attr) return true;
  const got = el.getAttribute(attr);
  return got !== null && (value === undefined || got === value);
}

// Elements: only what the content script may touch. `rendered: false` is display: none.
export function element(tag, props = {}) {
  const attrs = props.attrs || {};
  const el = {
    tagName: tag.toUpperCase(),
    isContentEditable: false,
    parentElement: null,
    getAttribute: (a) => attrs[a] ?? null,
    getClientRects: () => (props.rendered === false ? [] : [{}]),
    closest(selectors) {
      for (let n = el; n; n = n.parentElement)
        if (selectors.split(",").some((sel) => matches(n, sel))) return n;
      return null;
    },
    ...props,
  };
  return el;
}

// A file whose name and size can be read and nothing else: any other property throws.
export function file(name, size) {
  return new Proxy(
    { name, size },
    {
      get(t, key) {
        if (key === "name" || key === "size") return t[key];
        throw new Error(`the extension read file.${String(key)}`);
      },
    },
  );
}

// Only the named properties can be read; anything else (a title, the body, the full
// address) throws, so a test fails if the content script ever reads it.
function guard(obj, allowed, name) {
  return new Proxy(obj, {
    get(t, key) {
      if (!allowed.includes(key)) throw new Error(`the content script read ${name}.${String(key)}`);
      return typeof t[key] === "function" ? t[key].bind(t) : t[key];
    },
  });
}

export function loadContent({ chrome, time = clock(), host = "chatgpt.com" }) {
  const window = new EventTarget();
  const document = new EventTarget();
  const page = { focus: true, intervals: [], timeouts: [] };
  // Runs the content script's timeouts and intervals as the clock moves on, in order.
  page.advance = (ms) => {
    const until = time.t + ms;
    for (;;) {
      page.timeouts.sort((a, b) => a.at - b.at);
      if (!page.timeouts.length || page.timeouts[0].at > until) break;
      const next = page.timeouts.shift();
      time.t = next.at;
      if (next.every) page.timeouts.push({ ...next, at: next.at + next.every });
      next.fn();
    }
    time.t = until;
  };
  document.visibilityState = "visible";
  document.hasFocus = () => page.focus;
  const location = {
    hostname: host,
    href: `https://${host}/c/PATHSECRET?q=QUERYSECRET`,
    pathname: "/c/PATHSECRET",
  };
  const ctx = vm.createContext({
    window: guard(window, ["addEventListener"], "window"),
    document: guard(document, ["addEventListener", "visibilityState", "hasFocus"], "document"),
    location: guard(location, ["hostname"], "location"),
    chrome,
    Date: time.Date,
    setInterval: (fn, ms) => {
      page.intervals.push({ fn, ms });
      page.timeouts.push({ fn, at: time.t + ms, every: ms });
    },
    setTimeout: (fn, ms) => page.timeouts.push({ fn, at: time.t + ms }),
  });
  vm.runInContext(readFileSync(new URL("content.js", DIR), "utf8"), ctx, {
    filename: "content.js",
  });
  page.fire = (type, props = {}, on = window) => {
    const e = new Event(type);
    const { path, ...rest } = props;
    Object.assign(e, rest);
    if (path) e.composedPath = () => [path];
    on.dispatchEvent(e);
  };
  page.document = document;
  return page;
}
