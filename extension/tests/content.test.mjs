// The content script counts and measures only (ADR-0056 rows 3 and 4).
import assert from "node:assert/strict";
import test from "node:test";

import { T0, clock, element, fakeChrome, file, loadContent } from "./fakes.mjs";

const SECRET = "Qzx9 Vbn7 Klm3 Wpt5 Xyr8 merger memo Jkq";
const ALLOWED = new Set([
  "host",
  "time",
  "kind",
  "start",
  "end",
  "active_seconds",
  "total_chars",
  "files",
]);

// No message holds the text or any 4-character piece of it, the path, or the query.
function assertClean(sent) {
  const text = JSON.stringify(sent);
  for (let i = 0; i + 4 <= SECRET.length; i++)
    assert.ok(!text.includes(SECRET.slice(i, i + 4)), SECRET.slice(i, i + 4));
  for (const gone of ["PATHSECRET", "QUERYSECRET", "/c/"]) assert.ok(!text.includes(gone), gone);
  for (const msg of sent) for (const key of Object.keys(msg)) assert.ok(ALLOWED.has(key), key);
}

function setup() {
  const f = fakeChrome();
  const time = clock();
  const page = loadContent({ chrome: f.chrome, time });
  const kinds = () => f.sent.filter((m) => m.kind !== "visit");
  return { f, time, page, kinds };
}

test("a prompt sent with Enter yields its length only, once the composer empties", () => {
  const { f, page, kinds } = setup();
  const box = element("textarea", { value: SECRET });
  page.fire("keydown", { key: "Enter", path: box });
  page.advance(400);
  box.value = ""; // the site sent it
  page.advance(2000);
  assert.deepEqual(kinds(), [
    { host: "chatgpt.com", time: T0, kind: "prompt", total_chars: SECRET.length },
  ]);
  assertClean(f.sent);
});

test("Enter in a box that keeps its text, or while sending is blocked, is no prompt", () => {
  const { page, kinds } = setup();
  const box = element("textarea", { value: SECRET }); // a translator, a settings box
  page.fire("keydown", { key: "Enter", path: box });
  page.advance(2000);
  const busy = element("div", { isContentEditable: true, textContent: SECRET });
  page.fire("keydown", { key: "Enter", path: busy }); // a reply is still streaming
  page.advance(1600);
  busy.textContent = ""; // emptied later, by the person
  page.advance(2000);
  assert.deepEqual(kinds(), []);
});

test("keystrokes other than the send gesture produce no record", () => {
  const { page, kinds } = setup();
  const box = element("textarea", { value: SECRET });
  for (const key of ["a", "Q", " ", "Backspace", "Tab", "ArrowUp", "v", "Control", "Meta"])
    page.fire("keydown", { key, path: box });
  page.fire("keydown", { key: "Enter", shiftKey: true, path: box }); // a new line
  page.fire("keydown", { key: "Enter", isComposing: true, path: box }); // an IME choice
  page.fire("keydown", { key: "Enter", path: element("input", { value: SECRET }) }); // not a composer
  page.fire("keydown", { key: "Enter", path: element("textarea", { value: "   " }) }); // empty
  page.fire("keyup", { key: "Enter", path: box });
  page.fire("input", { path: box });
  box.value = "";
  page.advance(2000);
  assert.deepEqual(kinds(), []);
});

test("a send button click counts the composer once, as it empties or is removed", () => {
  const { f, page, kinds } = setup();
  const editor = element("div", { isContentEditable: true, textContent: SECRET });
  const para = element("p", { isContentEditable: true, parentElement: editor, textContent: "x" });
  page.fire("input", { path: para });
  const button = element("button", { attrs: { "data-testid": "send-button" } });
  const icon = element("svg", { parentElement: button });
  page.fire("click", { path: element("button", { attrs: { "aria-label": "Attach" } }) });
  page.fire("click", { path: icon });
  page.fire("click", { path: icon }); // a double click: one prompt
  editor.textContent = "";
  page.advance(5000);
  editor.textContent = SECRET;
  page.fire("click", { path: button });
  editor.isConnected = false; // the site replaced the composer
  page.advance(2000);
  assert.deepEqual(
    kinds().map((m) => [m.kind, m.total_chars, m.time - T0]),
    [
      ["prompt", SECRET.length, 0],
      ["prompt", SECRET.length, 5000],
    ],
  );
  assertClean(f.sent);
});

test("hidden fields are never the composer", () => {
  const { page, kinds } = setup();
  const form = element("form");
  const captcha = element("textarea", {
    value: "",
    parentElement: form,
    attrs: { "aria-hidden": "true" },
  });
  const fallback = element("textarea", { value: "", parentElement: form, rendered: false });
  const hiddenBox = element("div", { attrs: { hidden: "" } });
  const inHidden = element("textarea", { value: "", parentElement: hiddenBox });
  const box = element("textarea", { value: SECRET, parentElement: form });
  page.fire("input", { path: box });
  for (const el of [captcha, fallback, inHidden]) page.fire("focusin", { path: el });
  page.fire("click", { path: element("button", { attrs: { "aria-label": "Send prompt" } }) });
  box.value = "";
  page.advance(2000);
  assert.deepEqual(
    kinds().map((m) => m.total_chars),
    [SECRET.length],
  );
});

test("saving a dialog's form is no prompt", () => {
  const { page, kinds } = setup();
  const dialog = element("div", { attrs: { role: "dialog" } });
  const form = element("form", { parentElement: dialog });
  const box = element("textarea", { value: SECRET, parentElement: form }); // feedback
  page.fire("input", { path: box });
  page.fire("click", {
    path: element("button", { parentElement: form, attrs: { "aria-label": "Submit" } }),
  });
  page.fire("submit", { path: form });
  box.isConnected = false; // the dialog closes
  page.advance(2000);
  page.fire("click", { path: element("button", { attrs: { "aria-label": "Save" } }) });
  page.advance(2000);
  assert.deepEqual(kinds(), []);
});

test("a paste yields its length only", () => {
  const { f, page, kinds } = setup();
  const clipboardData = { files: [], getData: (type) => (type === "text/plain" ? SECRET : "") };
  page.fire("paste", { clipboardData });
  assert.deepEqual(kinds(), [
    { host: "chatgpt.com", time: T0, kind: "paste", total_chars: SECRET.length },
  ]);
  assertClean(f.sent);
});

test("an upload yields names and sizes and never reads the file", () => {
  const { f, page, kinds } = setup();
  const input = element("input", {
    type: "file",
    files: [file("q3-plan.pdf", 48213), file("notes.docx", 12040)],
  });
  page.fire("change", { path: input });
  page.fire("drop", { dataTransfer: { files: [file("logo.png", 9812)] } });
  const pasted = { files: [file("shot.png", 2048)], getData: () => "" };
  page.fire("paste", { clipboardData: pasted });
  page.fire("change", { path: element("input", { type: "text", files: [file("x.txt", 1)] }) });
  assert.deepEqual(
    kinds().map((m) => [m.kind, m.files]),
    [
      [
        "upload",
        [
          { name: "q3-plan.pdf", size: 48213 },
          { name: "notes.docx", size: 12040 },
        ],
      ],
      ["upload", [{ name: "logo.png", size: 9812 }]],
      ["upload", [{ name: "shot.png", size: 2048 }]],
    ],
  );
  assertClean(f.sent);
});

test("a visit reports start, end, and the seconds it was visible and focused", () => {
  const { f, time, page } = setup();
  time.t += 60_000;
  page.focus = false;
  page.fire("blur");
  time.t += 120_000;
  page.focus = true;
  page.fire("focus");
  time.t += 30_000;
  page.document.visibilityState = "hidden";
  page.fire("visibilitychange", {}, page.document);
  time.t += 90_000;
  page.fire("pagehide");
  page.fire("pagehide");
  const end = T0 + 300_000;
  assert.deepEqual(f.sent, [
    { host: "chatgpt.com", time: end, kind: "visit", start: T0, end, active_seconds: 90 },
  ]);
  assertClean(f.sent);
});

test("an open tab is reported each hour it was used, not while it sits unused", () => {
  const { f, time, page } = setup();
  const hourly = page.intervals.find((i) => i.ms === 3_600_000);
  assert.equal(hourly.ms, 3_600_000);
  time.t += 3_600_000;
  hourly.fn();
  page.focus = false;
  page.fire("blur");
  time.t += 3_600_000;
  hourly.fn(); // an hour in the background: nothing
  assert.deepEqual(
    f.sent.map((m) => [m.start - T0, m.end - T0, m.active_seconds]),
    [[0, 3_600_000, 3600]],
  );
});

test("focus in a frame: switching apps stops active time at the next sample", () => {
  const { f, page } = setup();
  assert.ok(page.intervals.some((i) => i.ms === 15_000));
  page.advance(60_000);
  page.fire("blur"); // focus moved into an iframe: the top window blurs, hasFocus() stays true
  page.advance(60_000);
  page.focus = false; // the person switched apps: no event reaches the top window
  page.advance(15_000);
  page.advance(600_000);
  page.fire("pagehide");
  const [visit] = f.sent;
  assert.equal(visit.end - visit.start, 735_000);
  assert.equal(visit.active_seconds, 135); // 120 s focused, plus at most one 15 s sample
});

test("a file dropped on a file input counts once", () => {
  const { page, kinds } = setup();
  const files = [file("q3-plan.pdf", 48213)];
  const input = element("input", { type: "file", files });
  page.fire("drop", { path: input, dataTransfer: { files } });
  page.fire("change", { path: input });
  page.fire("drop", { path: element("div"), dataTransfer: { files: [file("logo.png", 9812)] } });
  assert.deepEqual(
    kinds().map((m) => m.files.map((x) => x.name)),
    [["q3-plan.pdf"], ["logo.png"]],
  );
});
