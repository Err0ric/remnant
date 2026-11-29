import { QueryClient } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi, loadedRegion, withM365 } from "./mockApi";

async function renderDashboard() {
  window.history.replaceState(null, "", "/dashboard");
  window.localStorage.removeItem("dashboard.window");
  withM365(mockApi("Codename", { mode: "login", signedIn: true, role: "admin" }));
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(<App initialTheme="dark" queryClient={client} />);
  await loadedRegion("Identity");
}

afterEach(() => vi.restoreAllMocks());

const SECTIONS = ["AI Watch", "Identity", "Attacks and access", "Detections"];

describe("Dashboard drill-through (ADR-0039)", () => {
  it("gives every KPI, chart, and table row a target", async () => {
    await renderDashboard();
    for (const name of SECTIONS) {
      const region = screen.getByRole("region", { name });
      const cards = region.querySelectorAll<HTMLElement>("[data-kpi]");
      expect(cards.length, name).toBeGreaterThan(0);
      for (const card of cards) {
        // A card waiting on a setting ("Set approved countries") has no number to open.
        const needs =
          card.querySelector("button:not([data-drill])") && !card.querySelector("[data-drill]");
        if (
          needs ||
          /Needs a GeoIP file|No VPN logs|not set|Restricted|Needs a /i.test(card.textContent ?? "")
        )
          continue;
        expect(card.querySelector("[data-drill]"), `${name} > ${card.dataset.kpi}`).not.toBeNull();
      }
      for (const chart of region.querySelectorAll<HTMLElement>("figure [role=img][tabindex='0']"))
        expect(chart.hasAttribute("data-drill"), `${name} chart`).toBe(true);
      for (const row of region.querySelectorAll<HTMLElement>("tr[data-row]"))
        expect(
          row.querySelector("[data-drill], a[href]"),
          `${name} row ${row.dataset.row}`,
        ).not.toBeNull();
    }
  });

  it("opens the card's rows in Logs, labelled, and Back returns to the Dashboard", async () => {
    await renderDashboard();
    const identity = screen.getByRole("region", { name: "Identity" });
    const failed = within(identity).getByRole("button", {
      name: "Failed sign-ins: 12. Open failed sign-ins in Logs",
    });
    expect(failed).toHaveAttribute("title", "Open 12 failed sign-ins in Logs");
    // Interrupted, expired, and other are named under it and open on their own (D158).
    const apart = within(identity).getByRole("button", {
      name: "+ 37 interrupted or expired, 3 other (not counted)",
    });
    expect(apart).toHaveAttribute("title", "Open sign-ins not counted in Logs");
    await userEvent.click(failed);
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    expect(
      await screen.findByText(/^From Dashboard > Identity > Failed sign-ins, Oct 24, 12:00 AM to/),
    ).toBeVisible();
    window.history.back();
    await loadedRegion("Identity");
    expect(window.location.pathname).toBe("/dashboard");
  });

  it("opens the window before from the change pill", async () => {
    await renderDashboard();
    const attacks = screen.getByRole("region", { name: "Detections" });
    const pill = within(attacks).getAllByTitle(/from the previous 7 days in Logs$/)[0];
    await userEvent.click(pill as HTMLElement);
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    expect(
      await screen.findByText(
        /^From Dashboard > Detections > Matched events \(the previous 7 days\), Oct 17/,
      ),
    ).toBeVisible();
  });
});

describe("AI Watch drill-through (ADR-0039)", () => {
  it("opens a card and a chart day in Logs", async () => {
    await renderDashboard();
    const watch = screen.getByRole("region", { name: "AI Watch" });
    await userEvent.click(within(watch).getByTitle("Open 2 services in Logs"));
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    expect(
      await screen.findByText(/^From Dashboard > AI Watch > AI services not yet approved, Oct 4/),
    ).toBeVisible();
    window.history.back();
    const again = await loadedRegion("AI Watch");
    const chart = within(again).getByRole("img", { name: /^AI use per day/ });
    chart.focus();
    await userEvent.keyboard("{End}{Enter}");
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    expect(await screen.findByText(/^From Dashboard > AI Watch > AI use, Oct 10/)).toBeVisible();
  });
});

describe("the browser session drill's note (owner, 2026-11-26)", () => {
  it("says this device, or these devices when one person's session spans several", async () => {
    const { devicesNote } = await import("@/lib/drill");
    expect(devicesNote(1)).toBe("Includes all activity from this device in this time.");
    expect(devicesNote(2)).toBe("Includes all activity from these devices in this time.");
  });
});
