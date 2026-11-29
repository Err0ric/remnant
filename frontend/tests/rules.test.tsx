import { QueryClient } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi, type MockAuth } from "./mockApi";

async function renderAt(
  path: string,
  auth: MockAuth = { mode: "login", signedIn: true, role: "admin" },
) {
  window.history.replaceState(null, "", path);
  const spy = mockApi("Codename", auth);
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(<App initialTheme="dark" queryClient={client} />);
  return spy;
}

function bodies(spy: ReturnType<typeof mockApi>, test: (u: string) => boolean) {
  return spy.mock.calls
    .filter(([u, init]) => test(String(u)) && init?.method === "POST")
    .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);
}

afterEach(() => vi.restoreAllMocks());

describe("Detection rules", () => {
  it("lists rules with their authors, and says when none is stated", async () => {
    await renderAt("/rules");
    const table = await screen.findByRole("table", { name: "Detection rules" });
    expect(await within(table).findByText("Failed logon burst")).toBeInTheDocument();
    expect(within(table).getByText("Jordan Doe")).toBeInTheDocument();
    expect(within(table).getByText("author not stated")).toBeInTheDocument();
    expect(within(table).getAllByText("windows / security")).toHaveLength(2);
    expect(within(table).getByText("win_dc")).toBeInTheDocument();
    expect(within(table).getByText("no data")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "With data only" }));
    expect(within(table).queryByText("Disabled example")).toBeNull();
  });

  it("runs a rule, shows matches with attribution, and opens them in Logs", async () => {
    const spy = await renderAt("/rules");
    const table = await screen.findByRole("table", { name: "Detection rules" });
    await userEvent.click(
      await within(table).findByRole("button", { name: "Run Failed logon burst" }),
    );
    const panel = await screen.findByRole("region", { name: "Rule run" });
    expect(within(panel).getByText("Failed logon burst")).toBeInTheDocument();
    expect(within(panel).getByText("by Jordan Doe")).toBeInTheDocument();
    expect(await within(panel).findByRole("table", { name: "Matches" })).toBeInTheDocument();
    const [body] = bodies(spy, (u) => u.endsWith("/api/rules/r1/run"));
    expect(Date.parse(String(body?.end)) - Date.parse(String(body?.start))).toBe(86_400_000);
    await userEvent.click(within(panel).getByRole("button", { name: "Open in Logs" }));
    await vi.waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    const seeded = await vi.waitFor(() => {
      const q = bodies(spy, (u) => u.endsWith("/api/query")).find((b) =>
        String(b.sql).includes("WHERE event_id IN"),
      );
      expect(q).toBeDefined();
      return q;
    });
    expect(String(seeded?.sql)).toContain("('01a126d0-7c4f-7012-b6b0-e17359887d5f')");
    expect(seeded?.start).toBeUndefined(); // all time
  });

  it("enables selected rules and shows import refusals with reasons", async () => {
    const spy = await renderAt("/rules");
    const table = await screen.findByRole("table", { name: "Detection rules" });
    await userEvent.click(
      await within(table).findByRole("checkbox", { name: "Select Disabled example" }),
    );
    // The buttons for ticked rules sit directly above the rule list, not in the header.
    const group = screen.getByRole("group", { name: "Selected rules" });
    expect(group.nextElementSibling?.querySelector("table")).not.toBeNull();
    expect(group.closest("[data-header-actions]")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Enable selected (1)" }));
    await vi.waitFor(() =>
      expect(bodies(spy, (u) => u.endsWith("/api/rules/enabled"))).toEqual([
        { rule_ids: ["r2"], enabled: true },
      ]),
    );
    await userEvent.click(screen.getByRole("button", { name: "Import rules" }));
    await userEvent.click(screen.getByRole("button", { name: "Import" }));
    const refused = await screen.findByRole("table", { name: "Refused rules" });
    expect(within(refused).getByText(/not supported yet/)).toBeInTheDocument();
  });

  it("recommends rules for the viewer's sources and enables one only on click", async () => {
    const spy = await renderAt("/rules");
    const rec = await screen.findByRole("table", { name: "Recommended rules" });
    const row = (await within(rec).findByText("Service installed")).closest("tr");
    expect(row).not.toBeNull();
    const cells = within(row as HTMLElement);
    expect(cells.getByText("medium")).toBeInTheDocument();
    expect(cells.getByText("windows / security")).toBeInTheDocument();
    expect(cells.getByText("win_dc")).toBeInTheDocument();
    expect(cells.getByText("persistence, t1543.003")).toBeInTheDocument();
    // Listing enables nothing.
    expect(bodies(spy, (u) => u.endsWith("/api/rules/enabled"))).toEqual([]);
    await userEvent.click(cells.getByRole("button", { name: "Enable Service installed" }));
    await vi.waitFor(() =>
      expect(bodies(spy, (u) => u.endsWith("/api/rules/enabled"))).toEqual([
        { rule_ids: ["r3"], enabled: true },
      ]),
    );
    await vi.waitFor(() =>
      expect(screen.queryByRole("table", { name: "Recommended rules" })).toBeNull(),
    );
  });

  it("shows recommendations to analysts without an Enable action", async () => {
    await renderAt("/rules", { mode: "login", signedIn: true, role: "analyst" });
    const rec = await screen.findByRole("table", { name: "Recommended rules" });
    await within(rec).findByText("Service installed");
    expect(within(rec).queryByRole("button", { name: /^Enable/ })).toBeNull();
    expect(within(rec).queryByRole("checkbox")).toBeNull();
  });

  it("schedules an enabled rule from its row", async () => {
    await renderAt("/rules");
    const table = await screen.findByRole("table", { name: "Detection rules" });
    expect(within(table).queryByRole("button", { name: "Schedule Disabled example" })).toBeNull();
    await userEvent.click(
      await within(table).findByRole("button", { name: "Schedule Failed logon burst" }),
    );
    await vi.waitFor(() => expect(window.location.pathname).toBe("/alerts/schedules"));
    const form = await screen.findByRole("form", { name: "New schedule" });
    expect(within(form).getByLabelText("Runs")).toHaveValue("rule");
    await vi.waitFor(() => expect(within(form).getByLabelText("Rule")).toHaveValue("r1"));
  });

  it("imports the pinned SigmaHQ core release on click, or an uploaded zip", async () => {
    const spy = await renderAt("/rules");
    const posted = () =>
      spy.mock.calls
        .filter(([, i]) => i?.method === "POST")
        .map(([u]) => String(u))
        .filter((u) => u.includes("/api/rules/import/"));
    await userEvent.click(await screen.findByRole("button", { name: "Import SigmaHQ core rules" }));
    const panel = await screen.findByRole("region", { name: "Import SigmaHQ core rules" });
    const go = await within(panel).findByRole("button", {
      name: "Download and import r2026-07-01",
    });
    // Opening the panel fetches nothing.
    expect(posted()).toEqual([]);
    await userEvent.click(go);
    expect(await within(panel).findByRole("status")).toHaveTextContent(
      "1377 files read · 1376 imported (1376 new, 0 updated, 0 unchanged) · 0 skipped · 1 not compiling",
    );
    expect(within(panel).getByRole("table", { name: "Refused rules" })).toHaveTextContent(
      "not supported yet",
    );
    const file = new File([new Uint8Array([80, 75, 3, 4])], "sigma_core.zip", {
      type: "application/zip",
    });
    await userEvent.upload(within(panel).getByLabelText("Or upload a rule package (zip)"), file);
    await vi.waitFor(() =>
      expect(posted()).toEqual(["/api/rules/import/sigmahq", "/api/rules/import/upload"]),
    );
  });

  it("lets auditors read but not run, import, or select", async () => {
    await renderAt("/rules", { mode: "login", signedIn: true, role: "auditor" });
    const table = await screen.findByRole("table", { name: "Detection rules" });
    await within(table).findByText("Failed logon burst");
    expect(within(table).queryByRole("button", { name: /^Run / })).toBeNull();
    expect(within(table).queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Import rules" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Import SigmaHQ core rules" })).toBeNull();
  });

  it("shows rule YAML as text and keeps disabled rules unrunnable for analysts", async () => {
    await renderAt("/rules", { mode: "login", signedIn: true, role: "analyst" });
    const table = await screen.findByRole("table", { name: "Detection rules" });
    expect(
      await within(table).findByRole("button", { name: "Run Disabled example" }),
    ).toBeDisabled();
    await userEvent.click(within(table).getByRole("button", { name: "View Failed logon burst" }));
    const src = await screen.findByRole("region", { name: "Rule source" });
    expect(await within(src).findByText(/<b>not markup<\/b>/)).toBeInTheDocument();
    expect(src.querySelector("b")).toBeNull();
  });

  it("schedules every selected rule at once with one set of settings (F58)", async () => {
    const spy = await renderAt("/rules");
    const table = await screen.findByRole("table", { name: "Detection rules" });
    await userEvent.click(await within(table).findByRole("checkbox", { name: "Select all shown" }));
    await userEvent.click(screen.getByRole("button", { name: "Schedule selected" }));
    const form = await screen.findByRole("form", { name: "Schedule selected rules" });
    expect(within(form).getByText("1 not enabled will be skipped.")).toBeVisible();
    await userEvent.click(await within(form).findByRole("checkbox", { name: /SOC/ }));
    await userEvent.click(within(form).getByRole("button", { name: "Schedule 1 rule" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Scheduled 1 rule. Skipped 1.");
    const made = bodies(spy, (u) => u.endsWith("/api/schedules"));
    expect(made).toHaveLength(1);
    expect(made[0]).toMatchObject({
      kind: "rule",
      target_id: "r1",
      cron: "hourly",
      add_panel: false,
    });
    expect((made[0]?.target_ids as string[]).length).toBe(1);
  });
});

describe("Built-in detection (ADR-0040)", () => {
  it("shows refused credentials as on, and an admin can turn it off", async () => {
    const spy = await renderAt("/rules");
    const card = await screen.findByRole("region", { name: "Built-in detection" });
    expect(within(card).getByText("On")).toBeVisible();
    expect(card).toHaveTextContent("10 or more refused ingest tokens");
    await userEvent.click(within(card).getByRole("button", { name: "Turn off" }));
    await vi.waitFor(() =>
      expect(
        spy.mock.calls.some(
          ([u, i]) => String(u).endsWith("/api/rules/builtin/refusals") && i?.method === "PUT",
        ),
      ).toBe(true),
    );
  });
});
