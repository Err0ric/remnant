import { QueryClient } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RECALCULATING } from "@/components/Recalculating";
import { mockApi, withM365 } from "./mockApi";

/** Renders `path` with the AI responses carrying `recalculating` as given (D294). */
async function renderAt(path: string, recalculating: boolean) {
  window.history.replaceState(null, "", path);
  const spy = withM365(mockApi("Codename", { mode: "login", signedIn: true, role: "admin" }));
  const base = spy.getMockImplementation()!;
  spy.mockImplementation(async (input, init) => {
    const res = await base(input, init);
    const url = String(input);
    if (!/\/api\/ai\/(watch\/summary|activity\?|activity$|inventory\?|inventory$)/.test(url)) {
      return res;
    }
    const body = await res.json();
    return new Response(JSON.stringify({ ...body, recalculating }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  });
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(<App initialTheme="dark" queryClient={client} />);
}

afterEach(() => vi.restoreAllMocks());

const PAGES: [string, string, RegExp][] = [
  ["the Dashboard's AI Watch", "/dashboard", /AI services not yet approved/],
  ["AI usage Activity", "/ai", /Use by person and service/],
  ["AI usage Inventory", "/ai/inventory", /Everything AI seen/],
];

describe("the recalculation note (D294)", () => {
  it.each(PAGES)("shows on %s while the flag is set", async (_name, path) => {
    await renderAt(path, true);
    const note = await screen.findByText(RECALCULATING);
    expect(note).toBeVisible();
    // A state notice on AI usage (DESIGN 6.0); on the Dashboard AI Watch's title-row note,
    // so its fixed box keeps its height.
    if (path === "/dashboard") expect(note).toHaveAttribute("data-card-note", "");
    else expect(note).toHaveAttribute("role", "note");
  });

  it.each(PAGES)("does not show on %s otherwise", async (_name, path, loaded) => {
    await renderAt(path, false);
    expect((await screen.findAllByText(loaded))[0]).toBeVisible();
    expect(screen.queryByText(RECALCULATING)).toBeNull();
  });
});
