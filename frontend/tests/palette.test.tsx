import { QueryClient } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi, type MockAuth } from "./mockApi";

async function renderAt(path: string, auth: MockAuth = { mode: "open" }) {
  window.history.replaceState(null, "", path);
  try {
    window.localStorage.clear();
  } catch {
    // jsdom always has storage; kept for parity with the app code
  }
  const spy = mockApi("Codename", auth);
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(<App initialTheme="dark" queryClient={client} />);
  await screen.findByRole("navigation", { name: "Primary" });
  return spy;
}

async function openWithKeys() {
  await userEvent.keyboard("{Control>}k{/Control}");
  return screen.findByRole("dialog", { name: "Command palette" });
}

afterEach(() => vi.restoreAllMocks());

describe("Command palette", () => {
  it("opens on Ctrl+K and from the top bar, and closes on Escape", async () => {
    await renderAt("/overview");
    const dialog = await openWithKeys();
    expect(within(dialog).getByRole("combobox")).toHaveFocus();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Search pages, addresses, users, hosts, AI services" }),
    );
    expect(await screen.findByRole("dialog", { name: "Command palette" })).toBeInTheDocument();
  });

  it("finds addresses, people, and AI services and opens their pages (ADR-0038 edit 10)", async () => {
    await renderAt("/overview");
    const dialog = await openWithKeys();
    const box = within(dialog).getByRole("combobox");
    await userEvent.type(box, "203.0.113");
    const addresses = await within(dialog).findByRole("group", { name: "Addresses" });
    const hit = within(addresses).getByRole("option", { name: /203\.0\.113\.77/ });
    expect(hit).toHaveTextContent("Netherlands, AS64500 Example Net, 61 events in 30 days");
    // The first option is the address: Enter opens its page.
    await userEvent.keyboard("{Enter}");
    expect(window.location.pathname).toBe("/investigate/people");
    expect(window.location.hash).toBe("#ip=203.0.113.77");
    const again = await openWithKeys();
    await userEvent.type(within(again).getByRole("combobox"), "claude");
    const ai = await within(again).findByRole("group", { name: "AI services" });
    expect(within(ai).getByRole("option", { name: /Claude/ })).toBeInTheDocument();
    expect(within(again).getByRole("group", { name: "Logs" })).toHaveTextContent(
      'Search events for "claude"',
    );
  });

  it("opens the address page for a whole address at once, never raw SQL in Logs (P4)", async () => {
    await renderAt("/overview");
    const dialog = await openWithKeys();
    // Enter before the lookup answers: the address page, not "Search events for".
    await userEvent.type(within(dialog).getByRole("combobox"), "10.20.30.40{Enter}");
    expect(window.location.pathname).toBe("/investigate/people");
    expect(window.location.hash).toBe("#ip=10.20.30.40");
    const again = await openWithKeys();
    await userEvent.type(within(again).getByRole("combobox"), "2001:db8::7");
    const addresses = await within(again).findByRole("group", { name: "Addresses" });
    expect(within(addresses).getByRole("option", { name: /2001:db8::7/ })).toHaveTextContent(
      "Address page",
    );
  });

  it("names the Proxmox guest behind an address and says why it has no events (ADR-0045)", async () => {
    const spy = await renderAt("/overview");
    const dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "10.20.30.40");
    const inv = await within(dialog).findByRole("group", { name: "Proxmox inventory" });
    expect(
      within(inv).getByRole("option", { name: /Proxmox VM 104 build-runner on pve2/ }),
    ).toBeInTheDocument();
    const why = await within(dialog).findByRole("region", { name: "Why there are no events" });
    expect(why).toHaveTextContent("No events for 10.20.30.40 in the last 30 days.");
    expect(why).toHaveTextContent("DNS (1 source): no lookups by this address");
    expect(why).toHaveTextContent("No firewall source");
    // A name is not an address: no inventory or coverage request for it.
    await userEvent.clear(within(dialog).getByRole("combobox"));
    await userEvent.type(within(dialog).getByRole("combobox"), "claude");
    await within(dialog).findByRole("group", { name: "AI services" });
    const asked = spy.mock.calls.map(([u]) => String(u)).filter((u) => u.includes("/inventory/"));
    expect(asked.every((u) => u.includes("10.20.30.40"))).toBe(true);
  });

  it("names Logs and Ask AI, and still finds them by the old words (D206)", async () => {
    await renderAt("/overview");
    const dialog = await openWithKeys();
    const box = within(dialog).getByRole("combobox");
    await userEvent.type(box, "search");
    const nav = await within(dialog).findByRole("group", { name: "Navigate" });
    expect(within(nav).getByRole("option", { name: /^Logs(?! ›)/ })).toBeInTheDocument();
    await userEvent.clear(box);
    await userEvent.type(box, "ask");
    const nav2 = await within(dialog).findByRole("group", { name: "Navigate" });
    expect(within(nav2).getByRole("option", { name: /^Ask AI/ })).toBeInTheDocument();
    expect(within(dialog).queryByRole("option", { name: /^Ask$/ })).toBeNull();
    expect(within(dialog).queryByRole("group", { name: "Search" })).toBeNull();
    await userEvent.clear(box);
    await userEvent.type(box, "logs");
    await userEvent.click(await within(dialog).findByRole("option", { name: /^Logs(?! ›)/ }));
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
  });

  it("lists every sub-page by its own name (ADR-0038 nav pass 2)", async () => {
    await renderAt("/overview");
    const dialog = await openWithKeys();
    const box = within(dialog).getByRole("combobox");
    for (const [typed, label] of [
      ["mcp servers", "AI usage › Inventory"],
      ["claude accounts", "AI usage › Inventory"],
      ["rules", "Alerts › Rules"],
      ["collectors", "Health › Collectors"],
      // The old tab names still find Health.
      ["endpoint agents", "Health"],
      ["page rollups", "System"],
      // What was AI usage > Review.
      ["ai watch", "AI watch and catalog"],
      ["mcp rules", "AI watch and catalog"],
      ["people & devices", "People & devices"],
      ["saved searches", "Logs › Saved searches"],
      // Microsoft 365 under Investigate (owner, 2026-11-18).
      ["microsoft 365", "Microsoft 365"],
      ["entra", "Microsoft 365 › Sign-ins"],
      ["inbox rules", "Microsoft 365 › Mail"],
      ["conditional access", "Microsoft 365 › Admin"],
      ["sharepoint", "Microsoft 365 › Admin"],
    ] as const) {
      await userEvent.clear(box);
      await userEvent.type(box, typed);
      const labels = within(dialog)
        .getAllByRole("option")
        .map((o) => o.textContent ?? "");
      expect(
        labels.some((l) => l.includes(label)),
        `${typed}: ${labels.join(" | ")}`,
      ).toBe(true);
    }
  });

  it("finds pages by flavor names and goes there with Enter", async () => {
    await renderAt("/overview");
    const dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "grimoire");
    const options = within(dialog).getAllByRole("option");
    expect(options[0]).toHaveTextContent("Saved searches");
    expect(options[0]).toHaveAttribute("aria-selected", "true");
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/saved"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("offers a question to Ask AI first, and only to those who may ask", async () => {
    await renderAt("/dashboard");
    let dialog = await openWithKeys();
    const box = within(dialog).getByRole("combobox");
    await userEvent.type(box, "who signed in from 203.0.113.9");
    const first = () => within(dialog).getAllByRole("option")[0];
    await waitFor(() =>
      expect(first()).toHaveTextContent("Ask AI: who signed in from 203.0.113.9"),
    );
    await userEvent.clear(box);
    await userEvent.type(box, "failed logins today?");
    await waitFor(() => expect(first()).toHaveTextContent("Ask AI: failed logins today?"));
    // A sentence that is not a question is offered too, but after the rest.
    await userEvent.clear(box);
    await userEvent.type(box, "alice laptop");
    await waitFor(() =>
      expect(within(dialog).getByRole("option", { name: /Ask AI: alice laptop/ })).toBeVisible(),
    );
    expect(first()).not.toHaveTextContent("Ask AI");
    await userEvent.keyboard("{Escape}");
    // One word is never a question.
    dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "how");
    expect(within(dialog).queryByRole("option", { name: /Ask AI/ })).toBeNull();
  });

  it("offers no Ask AI to auditors", async () => {
    await renderAt("/dashboard", { mode: "login", signedIn: true, role: "auditor" });
    const dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "how many failed logins?");
    await screen.findAllByRole("option");
    expect(within(dialog).queryByRole("option", { name: /Ask AI/ })).toBeNull();
  });

  it("offers only the pages a role can open", async () => {
    await renderAt("/overview", { mode: "login", signedIn: true, role: "analyst" });
    const dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "users");
    expect(within(dialog).queryByText("Users and access")).not.toBeInTheDocument();
    await userEvent.clear(within(dialog).getByRole("combobox"));
    await userEvent.type(within(dialog).getByRole("combobox"), "audit");
    expect(within(dialog).queryByText("Audit log")).not.toBeInTheDocument();
  });

  it("opens a saved search ready to run", async () => {
    await renderAt("/overview");
    const dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "failed ssh by");
    await userEvent.click(await within(dialog).findByText("Failed SSH by source"));
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/saved"));
    expect(
      await screen.findByRole("region", { name: "Run Failed SSH by source" }),
    ).toBeInTheDocument();
  });

  it("searches one source, filtered on the server request", async () => {
    const spy = await renderAt("/overview");
    const dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "linux_sshd");
    await userEvent.click(await within(dialog).findByText("linux_sshd"));
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    await waitFor(() => {
      const bodies = spy.mock.calls
        .filter(([u, i]) => String(u).endsWith("/api/query") && i?.method === "POST")
        .map(([, i]) => JSON.parse(String(i?.body)) as { sources?: string[] });
      expect(bodies.some((b) => b.sources?.[0] === "linux_sshd")).toBe(true);
    });
  });

  it("switches the AI provider Ask uses", async () => {
    await renderAt("/ask");
    const dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "use cloud");
    await userEvent.click(await within(dialog).findByText("Use Cloud for Ask"));
    await waitFor(() => expect(screen.getByLabelText("Model")).toHaveValue("p2"));
  });

  it("runs the current search", async () => {
    const spy = await renderAt("/search");
    const queries = () =>
      spy.mock.calls.filter(
        ([u, i]) =>
          (String(u).endsWith("/api/query") || String(u).endsWith("/api/search/compile")) &&
          i?.method === "POST",
      ).length;
    await waitFor(() => expect(queries()).toBeGreaterThan(0));
    const before = queries();
    const dialog = await openWithKeys();
    await userEvent.type(within(dialog).getByRole("combobox"), "run the current");
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(queries()).toBeGreaterThan(before));
  });
});

describe("looksLikeQuestion", () => {
  it.each([
    ["how many failed logins", true],
    ["Show me admin changes", true],
    ["failed logins today?", true],
    ["DID alice sign in", true],
    ["how", false],
    ["what?", false],
    ["203.0.113.9", false],
    ["alice laptop", false],
    ["showcase laptop", false],
  ])("%s -> %s", async (text, want) => {
    const { looksLikeQuestion } = await import("@/lib/palette");
    expect(looksLikeQuestion(text)).toBe(want);
  });
});
