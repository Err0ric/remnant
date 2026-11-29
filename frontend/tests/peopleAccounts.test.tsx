import { QueryClient } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi } from "./mockApi";

afterEach(() => vi.restoreAllMocks());

const account = (value: string, events: number) => ({
  kind: "user",
  value,
  score: 0,
  critical: 0,
  high: 0,
  medium: 0,
  low: 0,
  flagged_runs: 0,
  events,
  rules: [],
  names: [value],
  search_sql: `SELECT * FROM events WHERE actor_user_name = '${value}'`,
});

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

describe("People & devices Accounts filter (D292)", () => {
  it("lists machine and service accounts only when asked, and resets to people", async () => {
    await page({
      users_total: 4,
      accounts: [account("dc01$", 900), account("system", 400)],
      accounts_total: 2,
    });
    const filter = screen.getByRole("group", { name: "Accounts" });
    expect(within(filter).getByRole("button", { name: "People" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.queryByText("dc01$")).toBeNull();
    await userEvent.click(
      within(filter).getByRole("button", { name: "Machine and service accounts 2" }),
    );
    const table = await screen.findByRole("table", { name: "Account" });
    expect(within(table).getByText("dc01$")).toBeVisible();
    expect(within(table).getByText("system")).toBeVisible();
    // The tab still counts people: accounts are not among them.
    expect(screen.getByRole("tab", { name: "Users (4)" })).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(await screen.findByRole("table", { name: "User" })).toBeVisible();
    expect(screen.queryByText("dc01$")).toBeNull();
  });

  it("marks an account total that is a lower bound", async () => {
    await page({
      accounts: [account("dc01$", 900)],
      accounts_total: 1000,
      accounts_total_at_least: true,
    });
    const filter = screen.getByRole("group", { name: "Accounts" });
    await userEvent.click(
      within(filter).getByRole("button", { name: "Machine and service accounts 1,000+" }),
    );
    expect(
      await screen.findByText(/Showing the top 1 of 1,000\+ accounts, by score\./),
    ).toBeVisible();
  });

  it("is on the Users tab only", async () => {
    await page({ accounts: [account("dc01$", 900)], accounts_total: 1 });
    await userEvent.click(screen.getByRole("tab", { name: /^Hosts/ }));
    expect(screen.queryByRole("group", { name: "Accounts" })).toBeNull();
  });

  it("is not shown when the range has no such account", async () => {
    await page({});
    expect(screen.queryByRole("group", { name: "Accounts" })).toBeNull();
  });
});
