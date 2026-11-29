// The service worker: records from named fields only, batches, the offline queue, and the
// managed settings (ADR-0056 rows 2, 5, and 7).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  T0,
  alarm,
  clock,
  deliver,
  element,
  fakeChrome,
  fakeFetch,
  file,
  loadContent,
  loadWorker,
  manifest,
} from "./fakes.mjs";

const SETTINGS = {
  server_url: "https://siem.example.internal/",
  token: "rmt_device_token",
  device: "ws-0042",
};
const SECRET = "Pq7z Lm4k Rr8t confidential merger memo";
const BODY = JSON.parse(readFileSync(new URL("request-body.json", import.meta.url), "utf8"));
const paste = (host = "grok.com") => ({ host, time: T0, kind: "paste", total_chars: 1 });

function setup({ managed = SETTINGS, email = "alice@example.com", statuses = [200], built } = {}) {
  const f = fakeChrome({ managed: { ...managed }, email, built });
  const net = fakeFetch(...statuses);
  const time = clock();
  loadWorker({ chrome: f.chrome, fetch: net.fetch, time });
  return { f, net, time };
}
const queued = (f) => (f.store.queue || []).map((i) => i.r);

test("from the page to the request: counts and sizes only, never the text", async () => {
  const { f, net, time } = setup();
  const page = loadContent({ chrome: f.chrome, time });
  time.t += 60_000;
  const box = element("textarea", { value: SECRET });
  page.fire("keydown", { key: "Enter", path: box });
  box.value = "";
  page.advance(60_000);
  page.fire("paste", { clipboardData: { files: [], getData: () => SECRET + SECRET } });
  time.t += 60_000;
  const files = [file("q3-plan.pdf", 48213), file("notes.docx", 12040)];
  page.fire("change", { path: element("input", { type: "file", files }) });
  time.t += 60_000;
  page.focus = false;
  page.fire("blur");
  time.t += 60_000;
  page.fire("pagehide");
  // Extra fields a message might carry never reach a record.
  f.sent.push({
    ...paste("chatgpt.com"),
    text: SECRET,
    title: SECRET,
    url: "https://chatgpt.com/c/1",
  });
  await deliver(f, f.sent);
  await alarm(f);
  assert.equal(net.calls.length, 1);
  const [{ url, init, body }] = net.calls;
  assert.equal(url, "https://siem.example.internal/browser/v1/events");
  assert.equal(init.method, "POST");
  assert.equal(init.credentials, "omit");
  assert.deepEqual(
    { ...init.headers },
    { Authorization: "Bearer rmt_device_token", "Content-Type": "application/json" },
  );
  assert.deepEqual(body, BODY); // the receiver's test posts this same body
  // Neither the page's messages nor the request nor the queue hold any 4 characters of it.
  const all = JSON.stringify([f.sent.slice(0, -1), init.body, f.store]);
  for (let i = 0; i + 4 <= SECRET.length; i++)
    assert.ok(!all.includes(SECRET.slice(i, i + 4)), SECRET.slice(i, i + 4));
  assert.deepEqual(f.store.queue, []);
});

test("nothing is recorded or sent without the managed server and token", async () => {
  for (const managed of [
    {},
    { server_url: SETTINGS.server_url },
    { token: "t" },
    { ...SETTINGS, server_url: "http://siem.example.internal" },
  ]) {
    const { f, net } = setup({ managed });
    await deliver(f, [paste()]);
    await alarm(f);
    assert.equal(f.store.queue, undefined);
    assert.equal(net.calls.length, 0);
  }
});

test("the account is the managed user when set, else the profile's", async () => {
  const { f } = setup({ managed: { ...SETTINGS, user: "bob@example.com" } });
  await deliver(f, [paste()]);
  assert.equal(queued(f)[0].account, "bob@example.com");
  const second = setup();
  await deliver(second.f, [paste()]);
  assert.equal(queued(second.f)[0].account, "alice@example.com");
  const none = setup({ email: "" });
  await deliver(none.f, [paste()]);
  assert.equal(queued(none.f)[0].account, undefined);
});

test("a long name is cut at 200 characters, never through an emoji", async () => {
  const { f, net } = setup();
  const name = "a".repeat(199) + "\u{1F600}" + "b".repeat(20) + ".pdf";
  const lone = "x\uD83D.png"; // a lone surrogate is dropped
  await deliver(f, [
    {
      host: "claude.ai",
      time: T0,
      kind: "upload",
      files: [
        { name, size: 1 },
        { name: lone, size: 2 },
      ],
    },
  ]);
  const [one, two] = queued(f)[0].files;
  assert.equal(one.name, "a".repeat(199) + "\u{1F600}");
  assert.equal([...one.name].length, 200);
  assert.equal(two.name, "x.png");
  await alarm(f);
  assert.ok(!/\\ud83[de]|\\ude00/i.test(net.calls[0].init.body)); // valid UTF-8 JSON
});

test("a 400 costs only the record it refuses, found by halving", async () => {
  const bad = 37;
  const refuse = (body) => (body.records.some((r) => r.total_chars === bad) ? 400 : 200);
  const { f, net } = setup({ statuses: [refuse] });
  f.store.queue = Array.from({ length: 100 }, (_, i) => ({
    n: i + 1,
    r: { ...paste(), total_chars: i + 1 },
  }));
  await alarm(f);
  const sent = net.calls
    .filter((c) => c.status === 200)
    .flatMap((c) => c.body.records.map((r) => r.total_chars));
  assert.deepEqual(
    sent.sort((a, b) => a - b),
    Array.from({ length: 100 }, (_, i) => i + 1).filter((n) => n !== bad),
  );
  assert.deepEqual(f.store.queue, []);
  assert.ok(net.calls.length <= 2 * Math.ceil(Math.log2(100)) + 1, String(net.calls.length));
});

test("other refusals keep the queue and wait", async () => {
  const { f, net } = setup({ statuses: [404] });
  await deliver(f, [paste()]);
  await alarm(f);
  assert.equal(net.calls.length, 1);
  assert.equal(queued(f).length, 1);
  assert.ok(f.store.retry_at > T0);
});

test("hosts outside the manifest's list are never recorded", async () => {
  const { f } = setup();
  await deliver(f, [
    paste("example.com"),
    paste("chatgpt.com.example.com"),
    paste("chatgpt.com/c/1"),
    paste("chat.qwen.ai"),
  ]);
  assert.deepEqual(
    queued(f).map((r) => r.host),
    ["chat.qwen.ai"],
  );
});

test("the server's own host in a built manifest is never recorded as a site", async () => {
  // The server's build adds its own origin to host_permissions only (ADR-0056 row 7).
  const hosts = ["https://siem.example.internal/*", ...manifest.host_permissions];
  const { f } = setup({ built: { ...manifest, host_permissions: hosts } });
  await deliver(f, [paste("siem.example.internal"), paste("chatgpt.com")]);
  assert.deepEqual(
    queued(f).map((r) => r.host),
    ["chatgpt.com"],
  );
});

test("at most 500 records in a request", async () => {
  const { f, net } = setup({ managed: { server_url: SETTINGS.server_url, token: "t" } });
  f.store.queue = Array.from({ length: 1200 }, (_, i) => ({
    n: i + 1,
    r: { kind: "paste", ...paste() },
  }));
  await alarm(f);
  assert.deepEqual(
    net.calls.map((c) => c.body.records.length),
    [500, 500, 200],
  );
  assert.ok(net.calls.every((c) => Buffer.byteLength(c.init.body) < 64 * 1024));
  assert.deepEqual(f.store.queue, []);
});

test("a request stays under the receiver's 64 KB", async () => {
  const { f, net } = setup();
  const files = Array.from({ length: 100 }, (_, i) => ({
    name: `${"é".repeat(190)}-${i}.pdf`,
    size: 1,
  }));
  await deliver(f, [{ host: "claude.ai", time: T0, kind: "upload", files: [...files, ...files] }]);
  assert.deepEqual(
    queued(f).map((r) => r.count),
    [100, 100],
  );
  await alarm(f);
  assert.deepEqual(
    net.calls.map((c) => c.body.records.length),
    [1, 1],
  );
  assert.ok(net.calls.every((c) => Buffer.byteLength(c.init.body) < 64 * 1024));
});

test("the offline queue keeps the newest 5,000 records", async () => {
  const { f } = setup();
  f.store.queue = Array.from({ length: 5000 }, (_, i) => ({
    n: i + 1,
    r: { kind: "paste", ...paste() },
  }));
  f.store.next = 5001;
  await deliver(f, [paste(), paste(), paste()]);
  assert.equal(f.store.queue.length, 5000);
  assert.deepEqual([f.store.queue[0].n, f.store.queue.at(-1).n], [4, 5003]);
});

test("offline, the queue is kept and retried with backoff", async () => {
  const { f, net, time } = setup({ statuses: [503, 503, 200] });
  await deliver(f, [paste()]);
  await alarm(f);
  await alarm(f); // too soon: no request
  assert.equal(net.calls.length, 1);
  time.t += 5 * 60_000;
  await alarm(f);
  time.t += 5 * 60_000;
  await alarm(f); // the second wait is twice as long
  assert.equal(net.calls.length, 2);
  time.t += 5 * 60_000;
  await alarm(f);
  assert.equal(net.calls.length, 3);
  assert.deepEqual(f.store.queue, []);
});

test("on 401 or 403 the queue is kept and retried hourly, or at once on new settings", async () => {
  for (const status of [401, 403]) {
    const { f, net, time } = setup({ statuses: [status, status, 200] });
    await deliver(f, [paste()]);
    await alarm(f);
    time.t += 30 * 60_000;
    await alarm(f); // within the hour: no request
    assert.equal(net.calls.length, 1);
    time.t += 31 * 60_000;
    await alarm(f); // an hour on: tried again, still refused
    assert.equal(net.calls.length, 2);
    assert.equal(queued(f).length, 1);
    f.managed.token = "rmt_new_token";
    await Promise.all(f.on.changed.map((l) => l({}, "managed"))); // at once, no alarm
    assert.equal(net.calls.length, 3);
    assert.equal(net.calls[2].init.headers.Authorization, "Bearer rmt_new_token");
    assert.deepEqual(f.store.queue, []);
  }
});

test("new settings get one attempt at once, then backoff holds", async () => {
  const { f, net } = setup({ statuses: [401, 503, 200] });
  await deliver(f, [paste()]);
  await alarm(f); // 401
  f.managed.token = "rmt_new_token";
  await Promise.all(f.on.changed.map((l) => l({}, "managed"))); // 503: the server is down
  assert.equal(net.calls.length, 2);
  await alarm(f);
  await alarm(f); // backing off, not retrying on every alarm
  assert.equal(net.calls.length, 2);
  assert.equal(queued(f).length, 1);
});

test("a source turned off and on again: sending resumes by itself", async () => {
  let off = true;
  const { f, net, time } = setup({ statuses: [() => (off ? 401 : 200)] });
  await deliver(f, [paste(), paste()]);
  await alarm(f);
  assert.equal(queued(f).length, 2);
  off = false; // the admin turns the source back on; same token, same settings
  time.t += 61 * 60_000;
  await alarm(f);
  assert.equal(net.calls.length, 2);
  assert.deepEqual(f.store.queue, []);
  await deliver(f, [paste()]);
  await alarm(f); // and the next alarm sends again, with no wait
  assert.equal(net.calls.length, 3);
});

test("one alarm every 5 minutes, at a random offset", async () => {
  const { f } = setup();
  await deliver(f, []);
  const send = f.alarms.get("send");
  assert.equal(send.periodInMinutes, 5);
  assert.ok(send.delayInMinutes >= 0.5 && send.delayInMinutes <= 5.5);
});

test("the manifest asks for no permission it does not need", () => {
  const allowed = ["storage", "alarms", "identity", "identity.email"];
  assert.deepEqual(manifest.permissions, allowed);
  assert.equal(manifest.manifest_version, 3);
  assert.equal(manifest.optional_permissions, undefined);
  assert.equal(manifest.optional_host_permissions, undefined);
  const text = JSON.stringify(manifest);
  for (const no of [
    "<all_urls>",
    "tabs",
    "webRequest",
    "cookies",
    "scripting",
    "history",
    "http://",
    "*://",
  ]) {
    assert.ok(!text.includes(no), no);
  }
  for (const p of manifest.host_permissions) assert.match(p, /^https:\/\/\*\.[a-z0-9.-]+\/\*$/);
  assert.equal(manifest.content_scripts.length, 1);
  assert.deepEqual(manifest.content_scripts[0].matches, manifest.host_permissions);
  assert.equal(manifest.storage.managed_schema, "schema.json");
});
