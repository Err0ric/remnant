import { QueryClient } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { isStatementRefusal, looksLikeFilters } from "@/features/search/filtersPaste";
import { mockApi } from "./mockApi";

const PASTED = 'user:root "failed password"';

describe("A Filters search pasted into the SQL tab (owner, 2026-11-18)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("reads Filters syntax as Filters and any SQL start as SQL", () => {
    for (const text of [
      PASTED,
      "sshd failed",
      "severity:>=high host:dc*",
      "-src_ip:10.*",
      "Set-TransportRule",
      "update-agent failed",
      // Everyday words that are also SQL statements (review of 692).
      "reset password",
      "delete mailbox",
      "install failed",
      "create user",
      "DROP TABLE events", // offered too; the guard's refusal stays beside the offer
    ])
      expect(looksLikeFilters(text), text).toBe(true);
    for (const text of [
      "SELECT 1",
      "  with x AS (SELECT 1) SELECT * FROM x",
      "-- a note\nselect * from events",
      "/* why */ FROM events SELECT time",
      "(SELECT 1)",
      "SELECT*FROM events WHERE nope = 1",
      'select"user" from events',
      "",
      "  ",
    ])
      expect(looksLikeFilters(text), text).toBe(false);
  });

  it("keeps a statement refusal, never a parse failure", () => {
    expect(
      isStatementRefusal("Statement not allowed: only SELECT or WITH ... SELECT can run"),
    ).toBe(true);
    expect(isStatementRefusal("Could not parse SQL as a single SELECT statement: x")).toBe(false);
  });

  it("offers to run it in Filters instead of the parser error, and does", async () => {
    window.history.replaceState(
      null,
      "",
      `/investigate/logs#tab=sql&range=24h&q=${encodeURIComponent(PASTED)}`,
    );
    const spy = mockApi("Codename", { mode: "open" });
    const real = spy.getMockImplementation() as typeof fetch;
    spy.mockImplementation(async (url, init) =>
      String(url).endsWith("/api/query") && String(init?.body ?? "").includes("user:root")
        ? new Response(
            JSON.stringify({
              code: "invalid_sql",
              message: 'Parser Error: syntax error at or near "user"',
            }),
            { status: 400, headers: { "content-type": "application/json" } },
          )
        : real(url, init),
    );
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(<App initialTheme="dark" queryClient={client} />);
    await userEvent.click(await screen.findByRole("button", { name: "Run" }));
    expect(
      await screen.findByText("This looks like a Filters search. Run it there?"),
    ).toBeVisible();
    expect(screen.queryByText(/Parser Error/)).toBeNull();
    // No result, no columns to choose: no Columns control that does nothing (2026-11-19).
    const results = screen.getByRole("region", { name: "Results" });
    expect(within(results).queryByRole("button", { name: "Columns" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Run in Filters" }));
    await vi.waitFor(() =>
      expect(
        spy.mock.calls.some(
          ([u, init]) =>
            String(u).endsWith("/api/search/compile") &&
            JSON.parse(String(init?.body)).text === PASTED,
        ),
      ).toBe(true),
    );
    expect(screen.getByRole("tab", { name: "Filters", selected: true })).toBeVisible();
    expect(screen.getByLabelText("Search text")).toHaveValue(PASTED);
    // The SQL run's failure is gone: Filters shows only its own state (review of 692).
    expect(screen.queryByText("This looks like a Filters search. Run it there?")).toBeNull();
  });
});

describe("Columns on Logs (review of 696)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("is not offered for a result with columns but no rows", async () => {
    const sql = "SELECT time, message FROM events WHERE message = 'nothing_matches'";
    window.history.replaceState(
      null,
      "",
      `/investigate/logs#tab=sql&range=24h&q=${encodeURIComponent(sql)}`,
    );
    const spy = mockApi("Codename", { mode: "open" });
    const real = spy.getMockImplementation() as typeof fetch;
    spy.mockImplementation(async (url, init) =>
      String(url).endsWith("/api/query") && String(init?.body ?? "").includes("nothing_matches")
        ? new Response(
            JSON.stringify({
              columns: ["time", "message"],
              rows: [],
              row_count: 0,
              truncated: false,
              elapsed_ms: 1,
              executed_sql: sql,
              sources: ["linux_auth"],
            }),
            { headers: { "content-type": "application/json" } },
          )
        : real(url, init),
    );
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={
          new QueryClient({
            defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
          })
        }
      />,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Run" }));
    const results = screen.getByRole("region", { name: "Results" });
    expect(await within(results).findByText("No events match")).toBeVisible();
    expect(within(results).queryByRole("button", { name: "Columns" })).toBeNull();
    // No rows: none of the row controls either (owner, 2026-11-19).
    expect(within(results).queryByText("Click a row to expand it")).toBeNull();
    expect(within(results).queryByRole("button", { name: "Compact" })).toBeNull();
    expect(within(results).queryByRole("group", { name: "Results view" })).toBeNull();
  });
});
