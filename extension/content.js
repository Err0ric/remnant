// Content script on the catalog's AI websites only (ADR-0056 rows 3, 4, and 7). It counts
// and measures; it never reads page content, titles, or the address beyond its host. The
// composer's and the clipboard's text are read only as a length, when sending (and until
// the composer empties) or pasting, and a file only by its name and size, never its contents. Keys other than
// the send gesture are never looked at.
(() => {
  "use strict";
  const HOST = location.hostname;
  const SEGMENT_MS = 60 * 60 * 1000; // a tab left open is reported each hour it was used
  const SAMPLE_MS = 15 * 1000; // how often visibility and focus are checked
  const SENT_WAIT_MS = 1500; // a sent prompt's composer empties within this
  const CHECK_MS = 250;
  const SEND_LABEL = /\b(send|submit)\b/i;

  const send = (msg) => {
    try {
      chrome.runtime.sendMessage({ host: HOST, time: Date.now(), ...msg }).catch(() => {});
    } catch {
      // The extension was updated or reloaded and this page's script is orphaned.
    }
  };
  const target = (e) => (e.composedPath ? e.composedPath()[0] : e.target);

  // Visits: start, end, and the seconds the tab was visible and focused.
  let start = null;
  let activeMs = 0;
  let activeSince = null;
  const tick = () => {
    const t = Date.now();
    if (activeSince !== null) activeMs += t - activeSince;
    const active = document.visibilityState === "visible" && document.hasFocus();
    activeSince = start !== null && active ? t : null;
    return t;
  };
  const begin = () => {
    start = Date.now();
    activeMs = 0;
    activeSince = null;
    tick();
  };
  const report = (always) => {
    if (start === null) return;
    const t = tick();
    const seconds = Math.round(activeMs / 1000);
    if (always || seconds > 0)
      send({ kind: "visit", time: t, start, end: t, active_seconds: seconds });
    start = t;
    activeMs = 0;
  };
  document.addEventListener("visibilitychange", tick);
  window.addEventListener("focus", tick);
  window.addEventListener("blur", tick);
  // Sampled too: with focus in a frame, switching apps sends the top window no blur.
  setInterval(tick, SAMPLE_MS);
  window.addEventListener("pagehide", () => {
    report(true);
    start = null;
    activeSince = null;
  });
  window.addEventListener("pageshow", (e) => e.persisted && begin());
  setInterval(() => report(false), SEGMENT_MS);
  begin();

  // Prompts: the composer's length when it is sent; never the text, never per keystroke.
  // The composer is the visible editable field the person last focused or typed in.
  const composer = (el) => {
    if (!el) return null;
    if (el.tagName !== "TEXTAREA") {
      if (el.isContentEditable !== true) return null;
      while (el.parentElement && el.parentElement.isContentEditable) el = el.parentElement;
    }
    const hidden = el.closest("[hidden], [aria-hidden='true']") || !el.getClientRects().length;
    return hidden ? null : el;
  };
  const length = (el) =>
    (el.tagName === "TEXTAREA" ? el.value : el.textContent || "").trim().length;
  let lastComposer = null;
  let pending = false;
  // A send gesture counts only when the composer had text and then empties (or is removed)
  // within SENT_WAIT_MS: Enter in a box that keeps its text, or while sending is blocked,
  // is not a prompt. Only lengths are read, at the gesture and while waiting.
  const prompt = (el) => {
    const chars = el ? length(el) : 0;
    if (chars === 0 || pending) return;
    pending = true;
    const time = Date.now();
    const check = (left) => {
      if (el.isConnected === false || length(el) === 0) {
        pending = false;
        send({ kind: "prompt", time, total_chars: chars });
      } else if (left > 0) setTimeout(() => check(left - CHECK_MS), CHECK_MS);
      else pending = false;
    };
    setTimeout(() => check(SENT_WAIT_MS - CHECK_MS), CHECK_MS);
  };
  // A send button: labeled send or submit, and not in a dialog (feedback, instructions).
  const isSendButton = (b) =>
    !b.closest("[role='dialog'], dialog") &&
    SEND_LABEL.test(
      ["aria-label", "data-testid", "title"].map((a) => b.getAttribute(a) || "").join(" "),
    );
  const track = (e) => (lastComposer = composer(target(e)) || lastComposer);
  window.addEventListener("focusin", track, true);
  window.addEventListener("input", track, true);
  window.addEventListener(
    "keydown",
    (e) => {
      if (e.key !== "Enter" || e.shiftKey || e.isComposing) return;
      prompt(composer(target(e)));
    },
    true,
  );
  window.addEventListener(
    "click",
    (e) => {
      const el = target(e);
      const button = el && el.closest ? el.closest("button, [role='button']") : null;
      if (button && isSendButton(button)) prompt(lastComposer);
    },
    true,
  );

  // Uploads: each file's name and size; the file is never opened or read.
  const upload = (files) => {
    const list = Array.from(files || [], (f) => ({ name: String(f.name), size: Number(f.size) }));
    if (list.length) send({ kind: "upload", files: list });
  };
  window.addEventListener(
    "change",
    (e) => {
      const el = target(e);
      if (el && el.tagName === "INPUT" && el.type === "file") upload(el.files);
    },
    true,
  );
  window.addEventListener(
    "drop",
    (e) => {
      const el = target(e);
      if (el && el.tagName === "INPUT" && el.type === "file") return; // its change counts it
      upload(e.dataTransfer && e.dataTransfer.files);
    },
    true,
  );

  // Pastes: the clipboard text's length, never the text; pasted files count as uploads.
  window.addEventListener(
    "paste",
    (e) => {
      const data = e.clipboardData;
      if (!data) return;
      upload(data.files);
      const chars = (data.getData("text/plain") || "").length;
      if (chars > 0) send({ kind: "paste", total_chars: chars });
    },
    true,
  );
})();
