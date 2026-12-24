import { QueryClient } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockApi } from "./mockApi";
import { ID, report } from "./reportFixture";

// Print (ADR-0058 rows 11, 13, 16): the browser's own print of the report page.
const PRINT = `/api/reports/${ID}/print`;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-03T12:00:00Z"));
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

/** The whole app on the report, as a signed-in Admin in `theme`. */
async function open(theme: "dark" | "light" = "dark") {
  window.history.replaceState(null, "", `/reports/${ID}`);
  const spy = mockApi("Codename", { mode: "login", signedIn: true, role: "admin" });
  const real = spy.getMockImplementation() as typeof fetch;
  spy.mockImplementation(async (url, init) => {
    const path = String(url);
    if (path === `/api/reports/${ID}`) return Response.json(report());
    if (path === PRINT) return new Response(null, { status: 204 });
    return real(url, init);
  });
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  render(
    <App
      initialTheme={theme}
      queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    />,
  );
  await screen.findByText("November 2026");
  return spy;
}

const posts = (spy: ReturnType<typeof mockApi>) =>
  spy.mock.calls.filter(([u, init]) => String(u) === PRINT && init?.method === "POST");

/** The rules inside `@media print { ... }` of a stylesheet, with one space for any run. */
function printRules(file: string): string {
  const css = readFileSync(file, "utf8").replace(/\/\*.*?\*\//gs, "");
  const at = css.indexOf("@media print");
  expect(at).toBeGreaterThan(-1);
  let depth = 0;
  for (let i = css.indexOf("{", at); i < css.length; i++) {
    if (css[i] === "{") depth++;
    if (css[i] === "}" && --depth === 0) return css.slice(at, i + 1).replace(/\s+/g, " ");
  }
  throw new Error(`unclosed @media print in ${file}`);
}

/** Custom properties of the first block whose selector is exactly `selector`. */
function declarations(css: string, selector: RegExp): Record<string, string> {
  const body = css.replace(/\/\*.*?\*\//gs, "").match(selector)?.[1];
  expect(body).toBeDefined();
  return Object.fromEntries(
    [...body!.matchAll(/(--[\w-]+|color-scheme)\s*:\s*([^;]+);/g)].map((m) => [m[1], m[2]!.trim()]),
  );
}

describe("printing the report (ADR-0058 PR 14)", () => {
  it("hides the shell and the buttons on paper, and keeps each card whole", async () => {
    await open();
    // The top bar is the first header; the document's own header prints.
    const [top, ...rest] = document.querySelectorAll("header");
    expect(top).toHaveClass("print:hidden");
    expect(rest.map((h) => h.textContent)).toEqual([expect.stringContaining("November 2026")]);
    expect(document.getElementById("primary-nav")).toHaveClass("print:hidden");
    const rules = printRules("src/styles/globals.css");
    expect(rules).toContain("button, [data-about] { display: none !important; }");
    expect(rules).toContain("[data-card] { break-inside: avoid; }");
    // A card too tall for the page breaks below its figures, in its notes (gate, PR 889).
    expect(rules).toContain("[data-card-header] { break-after: avoid; }");
    expect(rules).toContain("[data-figures] { break-inside: avoid; }");
    for (const name of [
      "From events to open alerts",
      "Detections by severity",
      "AI usage",
      "Top risks",
      "Sources",
    ]) {
      const card = screen.getByRole("region", { name });
      expect(card.querySelector("[data-figures]"), name).not.toBeNull();
    }
    // On paper a funnel label may wrap: each takes two lines, so the four values line up.
    const funnel = screen.getByRole("region", { name: "From events to open alerts" });
    const labels = [...funnel.querySelectorAll("li > span:first-of-type")];
    expect(labels.map((l) => l.textContent)).toContain("Matched by a detection rule");
    for (const label of labels) expect(label).toHaveClass("print:min-h-10");
    // Links print as body text, not link blue.
    expect(rules).toContain(
      "a, a * { color: var(--text) !important; text-decoration: none !important; }",
    );
    expect(rules).toContain("print-color-adjust: exact;");
  });

  it("prints the light theme's tokens whatever the viewer's theme (O9)", () => {
    const css = readFileSync("src/styles/tokens.css", "utf8");
    const light = declarations(css, /:root\[data-theme="light"\]\s*\{([^}]*)\}/);
    const paper = declarations(
      printRules("src/styles/tokens.css"),
      /:root, :root\[data-theme\] \{([^}]*)\}/,
    );
    expect(paper).toEqual(light);
    expect(paper["color-scheme"]).toBe("light");
  });

  it("prints the foot line: the report id and 12 characters of its hash (row 13)", async () => {
    await open("light");
    const foot = screen.getByRole("contentinfo", { name: "Report id and hash" });
    expect(foot).toHaveTextContent(`Report ${ID}, figures hash abababababab`);
  });

  it("posts one audit call for one click on Print, not two", async () => {
    const spy = await open();
    // The browser's print fires `beforeprint` before it shows its dialog.
    const print = vi
      .spyOn(window, "print")
      .mockImplementation(() => void window.dispatchEvent(new Event("beforeprint")));
    await userEvent.click(screen.getByRole("button", { name: "Print" }));
    expect(print).toHaveBeenCalledTimes(1);
    await vi.waitFor(() => expect(posts(spy)).toHaveLength(1));
    const [, init] = posts(spy)[0]!;
    expect(new Headers(init?.headers).get("X-CSRF-Token")).toBeTruthy();
  });

  it("posts one for the browser's own print (its menu or the keyboard)", async () => {
    const spy = await open();
    await act(async () => void window.dispatchEvent(new Event("beforeprint")));
    await vi.waitFor(() => expect(posts(spy)).toHaveLength(1));
    await act(async () => void window.dispatchEvent(new Event("afterprint")));
    expect(posts(spy)).toHaveLength(1);
  });
});
