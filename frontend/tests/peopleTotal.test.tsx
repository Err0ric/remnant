import { QueryClient } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi } from "./mockApi";

afterEach(() => vi.restoreAllMocks());

async function page(more: Record<string, unknown>) {
  window.history.replaceState(null, "", "/investigations");
  const spy = mockApi("Codename", { mode: "open" });
  const base = spy.getMockImplementation()!;
  spy.mockImplementation(async (input, init) => {
    const res = await base(input, init);
    if (!String(input).includes("/api/entities/risk")) return res;
    const body = (await res.json()) as Record<string, unknown>;
    return new Response(JSON.stringify({ ...body, ...more }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<App initialTheme="dark" queryClient={client} />);
  await screen.findByRole("table", { name: "User" });
}

describe("People & devices Users total", () => {
  it("says how many people the table shows of the server's total", async () => {
    await page({ users_total: 240 });
    expect(screen.getByRole("tab", { name: "Users (240)" })).toBeVisible();
    expect(screen.getByText(/Showing the top 4 of 240 people, by score\./)).toBeVisible();
  });

  it("marks a total that is a lower bound", async () => {
    await page({ users_total: 1000, users_total_at_least: true });
    expect(screen.getByRole("tab", { name: "Users (1,000+)" })).toBeVisible();
    expect(screen.getByText(/Showing the top 4 of 1,000\+ people/)).toBeVisible();
  });

  it("says nothing more when the table holds them all", async () => {
    await page({});
    expect(screen.queryByText(/Showing the top/)).toBeNull();
  });
});
