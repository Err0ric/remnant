import { QueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi, type MockAuth } from "./mockApi";
import { choose, optionLabels } from "./choose";
import { NEEDS_VIEW_PEOPLE } from "@/features/alerts/kinds";

/** A rail area, then one of its tabs in the page header (ADR-0038). */
async function goTo(area: string, tab?: string) {
  const nav = screen.getByRole("navigation", { name: "Primary" });
  await userEvent.click(within(nav).getByRole("link", { name: area }));
  if (tab) {
    const tabs = await screen.findByRole("navigation", { name: `${area} tabs` });
    await userEvent.click(within(tabs).getByRole("link", { name: tab }));
  }
}

async function openAi(auth: MockAuth = { mode: "open" }) {
  window.history.replaceState(null, "", "/ai");
  return openAiAt(auth);
}

async function openAiAt(auth: MockAuth = { mode: "open" }) {
  const spy = mockApi("Codename", auth);
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<App initialTheme="dark" queryClient={client} />);
  await screen.findByRole("heading", { level: 1 });
  return spy;
}

afterEach(() => vi.restoreAllMocks());

async function openWithActivity(
  edit: (body: Record<string, unknown>) => void,
  auth: MockAuth = { mode: "open" },
  more?: (url: string) => Response | null,
) {
  const real = mockApi("Codename", auth);
  const impl = real.getMockImplementation() as typeof fetch;
  real.mockRestore();
  const spy = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
    const extra = more?.(String(url));
    if (extra) return extra;
    const res = await impl(url, init);
    const u = String(url);
    if (!u.includes("/api/ai/activity") || u.includes("/drill")) return res;
    const body = await res.json();
    edit(body);
    return new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
  });
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  render(
    <App
      initialTheme="dark"
      queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    />,
  );
  return spy;
}

/** The names-hidden line is a state notice in the card's body, never in its title row (D254). */
/** The notice waits on the viewer's permissions, which can arrive after the rows: wait for
 * it rather than look once (a queue-run flake on PR 694). */
async function namesHiddenInBody(card: HTMLElement) {
  const note = await waitFor(() => {
    const found = within(card)
      .getAllByRole("note")
      .find((n) => /^Names are hidden\. An admin can turn on/.test(n.textContent ?? ""));
    expect(found).toBeDefined();
    return found;
  });
  expect(note).toHaveAttribute("data-state-notice");
  expect(note).toBeVisible();
  const head = card.querySelector<HTMLElement>("[data-card-header]")!;
  expect(head).not.toContainElement(note!);
  expect(head).not.toHaveTextContent(/Names are hidden/);
}

describe("AI usage while it loads (owner, 2026-11-13)", () => {
  it("holds the place with skeleton rows on Activity, never an empty table", async () => {
    window.history.replaceState(null, "", "/ai");
    const spy = mockApi("Codename", { mode: "open" });
    const base = spy.getMockImplementation()!;
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    spy.mockImplementation(async (input, init) => {
      if (String(input).includes("/api/ai/activity")) await held;
      return base(input, init);
    });
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<App initialTheme="dark" queryClient={client} />);
    const card = await screen.findByRole("region", { name: "Use by person and service" });
    const status = within(card).getByRole("status", { name: "Loading activity rows" });
    expect(status).toHaveAttribute("aria-busy", "true");
    expect(within(card).queryByRole("table")).toBeNull();
    // The Needs attention line holds its place meanwhile.
    expect(screen.getByRole("status", { name: "Loading what needs attention" })).toBeVisible();
    expect(screen.queryByRole("region", { name: "Needs attention" })).toBeNull();
    release();
    expect(await within(card).findByRole("table")).toBeVisible();
    expect(await screen.findByRole("region", { name: "Needs attention" })).toBeVisible();
    expect(screen.queryByRole("status", { name: "Loading what needs attention" })).toBeNull();
  });
});

describe("AI usage when its request fails (D257)", () => {
  it("leaves no loading placeholder above the error", async () => {
    window.history.replaceState(null, "", "/ai");
    const spy = mockApi("Codename", { mode: "open" });
    const base = spy.getMockImplementation()!;
    spy.mockImplementation(async (input, init) =>
      String(input).includes("/api/ai/activity")
        ? new Response(JSON.stringify({ detail: "The lake is not readable" }), {
            status: 500,
            headers: { "content-type": "application/json" },
          })
        : base(input, init),
    );
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<App initialTheme="dark" queryClient={client} />);
    await screen.findByRole("heading", { level: 1 });
    const errors = await screen.findAllByRole("alert");
    expect(errors.length).toBeGreaterThan(0);
    expect(screen.queryByRole("status", { name: "Loading what needs attention" })).toBeNull();
    expect(document.querySelector('[aria-busy="true"]')).toBeNull();
    // No line claims that nothing needs attention when nothing could be read.
    expect(screen.queryByRole("region", { name: "Needs attention" })).toBeNull();
  });
});

describe("AI usage (ADR-0015)", () => {
  it("is one rail entry, with its open tab the page (D268), and no Agents page", async () => {
    await openAi();
    const nav = screen.getByRole("navigation", { name: "Primary" });
    expect(within(nav).getByRole("link", { name: "AI usage" })).toHaveAttribute(
      "aria-current",
      "true",
    );
    expect(within(nav).queryByRole("link", { name: "Agents" })).toBeNull();
  });

  it("opens Identities with the alias filled in", async () => {
    window.history.replaceState(null, "", "/identities#alias=jdoe&person=j.doe");
    mockApi("Codename", { mode: "open" });
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const form = await screen.findByRole("form", { name: "Add an alias" });
    expect(
      within(form)
        .getAllByRole("textbox")
        .map((i) => (i as HTMLInputElement).value),
    ).toEqual(["jdoe", "j.doe"]);
  });

  it("shows its tabs in the page header and keeps the open one in the path (ADR-0038)", async () => {
    await openAi();
    const tabs = screen.getByRole("navigation", { name: "AI usage tabs" });
    expect(within(tabs).getByRole("link", { name: "Activity" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    await goTo("AI usage", "Inventory");
    expect(window.location.pathname).toBe("/ai/inventory");
  });

  it("opens links from before the areas at their new address (ADR-0054)", async () => {
    window.history.replaceState(null, "", "/agents/mcp");
    await openAiAt();
    const card = await screen.findByRole("region", { name: "AI inventory" });
    expect(window.location.pathname + window.location.hash).toBe("/ai/inventory#type=mcp");
    expect(within(card).getByRole("combobox", { name: "Type" })).toHaveValue("mcp");
    cleanup();
    window.history.replaceState(null, "", "/agents/sessions");
    await openAiAt();
    await screen.findByRole("region", { name: "Use by person and service" });
    expect(window.location.pathname).toBe("/ai");
  });

  it("has no Review tab: reviewing is the Inventory, and the settings are under Settings", async () => {
    await openAi();
    const tabs = await screen.findByRole("navigation", { name: "AI usage tabs" });
    expect(
      within(tabs)
        .getAllByRole("link")
        .map((a) => a.textContent),
    ).toEqual(["Activity", "Inventory"]);
    const { canonical } = await import("@/lib/route");
    for (const [old, now] of [
      ["/ai/settings", "/ai/inventory"],
      ["/ai#settings", "/ai/inventory"],
      ["/ai/settings?from=mail", "/ai/inventory?from=mail"],
      ["/ai/watch", "/ai-settings"],
    ] as const) {
      window.history.replaceState(null, "", old);
      expect(canonical(), old).toBe(now);
    }
  });

  it("opens the Inventory from the old Review address: on All when nothing is unreviewed", async () => {
    // Nothing is unreviewed in the fixtures, so the Inventory's own rule opens it on All
    // with "0 to review" (the case with unreviewed items is tested with the Inventory).
    window.history.replaceState(null, "", "/ai/settings");
    await openAiAt();
    await waitFor(() =>
      expect(window.location.pathname + window.location.hash).toBe("/ai/inventory"),
    );
    const card = await screen.findByRole("region", { name: "AI inventory" });
    await within(card).findByText("ChatGPT");
    expect(within(card).getByRole("combobox", { name: "Status" })).toHaveValue("all");
    expect(document.querySelector("[data-header-count]")).toHaveTextContent(/^0 to review$/);
    expect(within(card).queryByText("Nothing matches these filters.")).toBeNull();
  });

  it("keeps the AI watch, MCP rules and catalog under Settings, for administrators", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    await openAiAt();
    expect(
      await screen.findByRole("heading", { level: 1, name: "AI watch and catalog" }),
    ).toBeVisible();
    for (const name of ["AI watch", "MCP server rules", "AI service catalog"])
      expect(await screen.findByRole("region", { name })).toBeVisible();
    const settings = screen.getByRole("navigation", { name: "Settings" });
    expect(within(settings).getByRole("link", { name: "AI watch and catalog" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    // The one card anatomy (D254): each title in the shared header, its sentence in the body.
    for (const name of ["AI watch", "MCP server rules", "AI service catalog"]) {
      const card = screen.getByRole("region", { name });
      const header = card.querySelector("[data-card-header]") as HTMLElement;
      expect(header).toHaveTextContent(new RegExp(`^${name}$`));
    }
  });

  it("labels the targets group Send to, its label a flex item spaced like the checkboxes", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    await openAiAt();
    const watch = await screen.findByRole("region", { name: "AI watch" });
    // One target in the mock: SOC Slack.
    const sendTo = await within(watch).findByRole("group", { name: "Send to" });
    expect(sendTo.tagName).toBe("DIV");
    expect(sendTo).toHaveClass("flex", "flex-col", "gap-1");
    expect(sendTo.firstElementChild).toHaveTextContent("Send to");
    expect(within(sendTo).getAllByRole("checkbox")).toHaveLength(1);
    expect(within(sendTo).getByLabelText("SOC Slack")).toBeVisible();
    expect(within(watch).queryByText(/no alert targets yet/)).toBeNull();
  });

  it("keeps Save a primary that is not available yet, with No changes beside it", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    await openAiAt();
    const watch = await screen.findByRole("region", { name: "AI watch" });
    const save = within(watch).getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    expect(save).toHaveClass("bg-accent", "disabled:bg-accent-subtle", "disabled:text-accent-text");
    expect(within(watch).getByText("No changes")).toBeVisible();
    await userEvent.click(within(watch).getByLabelText("Watch for new AI use"));
    expect(save).toBeEnabled();
    expect(within(watch).queryByText("No changes")).toBeNull();
    expect(within(watch).getByRole("button", { name: "Cancel" })).toBeVisible();
  });

  it("leads the no-targets note with Send to, so the label is not left alone", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    const spy = mockApi("Codename", { mode: "open" });
    const base = spy.getMockImplementation()!;
    spy.mockImplementation(async (input, init) =>
      String(input).endsWith("/api/alert-targets")
        ? new Response("[]", { status: 200, headers: { "content-type": "application/json" } })
        : base(input, init),
    );
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const watch = await screen.findByRole("region", { name: "AI watch" });
    const note = await within(watch).findByText(/^no alert targets yet/);
    expect(note.parentElement).toHaveTextContent(
      "Send to: no alert targets yet; add one under Alert targets. Sightings are still recorded in the audit log.",
    );
    expect(within(watch).queryByRole("group", { name: "Send to" })).toBeNull();
  });

  it("does not open those settings for an analyst", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    await openAiAt({ mode: "login", signedIn: true, role: "analyst" });
    await screen.findByRole("navigation", { name: "Primary" });
    expect(screen.queryByRole("region", { name: "AI watch" })).toBeNull();
    expect(screen.queryByRole("link", { name: "AI watch and catalog" })).toBeNull();
    // Told why, in place: never another page under this address.
    expect(
      await screen.findByRole("heading", { level: 1, name: "AI watch and catalog" }),
    ).toBeVisible();
    const box = screen.getByText("For administrators").closest("[data-empty]") as HTMLElement;
    expect(box).toHaveAttribute("data-empty", "restricted");
    expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
  });

  it("saves the AI watch", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    const spy = await openAiAt();
    const watch = await screen.findByRole("region", { name: "AI watch" });
    await userEvent.click(within(watch).getByLabelText("Watch for new AI use"));
    await userEvent.click(within(watch).getByRole("button", { name: "Save" }));
    const put = spy.mock.calls.find(
      ([u, i]) => String(u).endsWith("/api/ai/watch") && i?.method === "PUT",
    );
    expect(JSON.parse(String(put?.[1]?.body))).toMatchObject({ enabled: true, sensitive: true });
  });

  it("sets a service's allowed data in the catalog, with the themed control", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    const spy = mockApi("Codename", { mode: "open" });
    const base = spy.getMockImplementation()!;
    const chatgpt = {
      id: "chatgpt",
      name: "ChatGPT",
      vendor: "OpenAI",
      kind: "chat",
      domains: ["chatgpt.com"],
      status: "unreviewed",
      custom: false,
      note: "",
      data_level: null,
    };
    spy.mockImplementation(async (input, init) =>
      String(input).endsWith("/api/ai/catalog")
        ? new Response(JSON.stringify([chatgpt]), {
            status: 200,
            headers: { "content-type": "application/json" },
          })
        : base(input, init),
    );
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const catalog = await screen.findByRole("region", { name: "AI service catalog" });
    const level = await within(catalog).findByRole("combobox", {
      name: "Allowed data for ChatGPT",
    });
    expect(level).toHaveValue("");
    expect(optionLabels(level)).toEqual(["Not set", "Public", "Internal", "Confidential"]);
    await choose(level, "confidential");
    const put = spy.mock.calls.find(
      ([u, i]) => String(u).endsWith("/api/ai/services/chatgpt/data-level") && i?.method === "PUT",
    );
    expect(JSON.parse(String(put?.[1]?.body))).toEqual({ data_level: "confidential" });
  });

  it("saves the working hours for After hours (D283)", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    const spy = await openAiAt();
    const watch = await screen.findByRole("region", { name: "AI watch" });
    const hours = within(watch).getByRole("group", { name: "Working hours" });
    expect(hours).toHaveTextContent("install's time zone (UTC)");
    await userEvent.click(within(hours).getByLabelText("Sat"));
    await userEvent.click(within(hours).getByLabelText("Mon"));
    await userEvent.click(within(watch).getByRole("button", { name: "Save" }));
    const put = spy.mock.calls.find(
      ([u, i]) => String(u).endsWith("/api/ai/watch") && i?.method === "PUT",
    );
    expect(JSON.parse(String(put?.[1]?.body))).toMatchObject({
      work_days: [1, 2, 3, 4, 5],
      work_start: "08:00",
      work_end: "18:00",
    });
  });
});

describe("AI Watch detections (ADR-0055)", () => {
  it("shows the detections off while Watch for new AI use is off, and rule 3 off without labels", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    await openAiAt();
    const watch = await screen.findByRole("region", { name: "AI watch" });
    const rules = within(watch).getByRole("group", { name: "AI detections" });
    // Watch is off: every rule shows as not editable, the help line says why.
    expect(rules).toBeDisabled();
    expect(within(rules).getByLabelText("Tokens")).toBeDisabled();
    expect(rules).toHaveTextContent("While Watch for new AI use is on");
    await userEvent.click(within(watch).getByLabelText("Watch for new AI use"));
    expect(rules).toBeEnabled();
    // Ticked with no label ids, rule 3 says it does nothing yet, and the list shows a label id.
    const labels = within(rules).getByLabelText(/^Sensitivity label ids/);
    expect(labels).toHaveAttribute("placeholder", "00000000-0000-4000-8000-000000000000");
    expect(within(rules).getByText("Off until you add a label id")).toBeVisible();
    await userEvent.type(labels, "lbl-0001");
    expect(within(rules).queryByText("Off until you add a label id")).toBeNull();
  });

  it("saves each detection's switch and settings", async () => {
    window.history.replaceState(null, "", "/ai-settings");
    const spy = await openAiAt();
    const watch = await screen.findByRole("region", { name: "AI watch" });
    const rules = within(watch).getByRole("group", { name: "AI detections" });
    await userEvent.click(within(watch).getByLabelText("Watch for new AI use"));
    await userEvent.click(
      within(rules).getByLabelText("Contact with a paste site on a day with AI use"),
    );
    const tokens = within(rules).getByLabelText("Tokens");
    await userEvent.clear(tokens);
    await userEvent.type(tokens, "5000000");
    const sites = within(rules).getByLabelText(/^Paste sites, one domain per line/);
    await userEvent.type(sites, "{enter}bin.example");
    // Rule 3 has no labels until one is chosen; rule 4 starts with Microsoft's own plugin.
    await userEvent.type(within(rules).getByLabelText(/^Sensitivity label ids/), "lbl-0001");
    await userEvent.click(
      within(rules).getByLabelText("Copilot jailbreak detected (Microsoft marked it)"),
    );
    await userEvent.click(within(watch).getByRole("button", { name: "Save" }));
    const put = spy.mock.calls.find(
      ([u, i]) => String(u).endsWith("/api/ai/watch") && i?.method === "PUT",
    );
    expect(JSON.parse(String(put?.[1]?.body)).detections).toEqual({
      mcp_failures: true,
      failures: 3,
      minutes: 5,
      session_tokens: true,
      tokens: 5000000,
      paste_site: false,
      paste_domains: ["paste.example", "bin.example"],
      copilot_jailbreak: false,
      copilot_xpia: true,
      copilot_label: true,
      labels: ["lbl-0001"],
      copilot_connector: true,
      connectors: ["BingWebSearch"],
    });
  });
});

describe("Agent sessions from the hooks plugin (ADR-0026)", () => {
  it("opens a session from Activity beside the table, its steps in order", async () => {
    window.history.replaceState(null, "", "/ai");
    mockApi("Codename", { mode: "open" });
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const card = await screen.findByRole("region", { name: "Use by person and service" });
    const tableRows = await within(card).findAllByRole("row");
    await userEvent.click(
      within(tableRows[1] as HTMLElement).getByRole("button", { name: /open the session/ }),
    );
    expect(window.location.hash).toMatch(/^#open=s-77/);
    // Beside the table, not inside its card (list-detail, DESIGN.md 6.0).
    const detail = await screen.findByRole("region", { name: "Session detail" });
    expect(card.contains(detail)).toBe(false);
    expect(within(detail).getByRole("heading", { name: "Session on ws-0042" })).toBeVisible();
    // Execution by default: every step in order with its type from the server.
    const exec = await within(detail).findByRole("list", { name: "Session steps" });
    expect(
      within(exec)
        .getAllByRole("listitem")
        .map((r) => r.textContent?.replace(/^\d{1,2}:\d{2}:\d{2}\s[AP]M/, "")),
    ).toEqual([
      expect.stringMatching(/^Session started/),
      expect.stringMatching(/^Prompt42 chars/),
      expect.stringMatching(/^File accessRead \/home\/dana\/app\/auth\.py41 chars in, Flagged/),
      expect.stringMatching(/^Web or MCP accessMCP github create_issue13 chars in, Flagged/),
      expect.stringMatching(/^Turn end/),
    ]);
    // Conversation: by turn (D187): the prompt with what it led to, its calls, the end.
    await userEvent.click(within(detail).getByRole("button", { name: "Conversation" }));
    expect(window.location.hash).toMatch(/view=conversation/);
    const steps = await within(detail).findByRole("list", { name: "Session timeline" });
    const turn = within(steps).getByRole("list", { name: "Turn 1" });
    const rows = within(turn).getAllByRole("listitem");
    expect(rows.map((r) => r.textContent?.replace(/^\d{1,2}:\d{2}:\d{2}\s[AP]M/, ""))).toEqual([
      expect.stringMatching(/^Prompt 2 tool calls: github 1, Read 142 chars/),
      expect.stringMatching(
        /^Read No result \(blocked, interrupted, or still running\) \/home\/dana\/app\/auth\.py/,
      ),
      expect.stringMatching(/^MCP No result .* github create_issue/),
      expect.stringMatching(/^Finished, 2 tool calls/),
    ]);
    expect(within(steps).getByText("Session started")).toBeVisible();
    expect(within(steps).queryByText(/Turn end/)).toBeNull();
    // Times in the viewer's zone, UTC on hover; Around shows on hover or focus only.
    const t = within(turn).getAllByRole("time")[0]!;
    expect(t.getAttribute("title")).toMatch(/ UTC$/);
    const around = within(turn).getAllByRole("button", { name: /^Around this step/ })[0]!;
    expect(around).toHaveClass("opacity-0", "group-hover:opacity-100", "focus:opacity-100");
    // Execution again: the default leaves the address.
    await userEvent.click(within(detail).getByRole("button", { name: "Execution" }));
    expect(window.location.hash).not.toMatch(/view=/);
  });

  it("shows machines as text without View people in AI usage (D242)", async () => {
    window.history.replaceState(null, "", "/ai#open=s-77");
    const spy = mockApi("Codename", { mode: "open" });
    const base = spy.getMockImplementation()!;
    // What the server sends a viewer without the permission.
    spy.mockImplementation(async (input, init) => {
      const res = await base(input, init);
      const url = String(input);
      if (!url.includes("/api/ai/sessions/") && !url.includes("/api/agents/accounts")) return res;
      const body = await res.json();
      const mask = (s: Record<string, unknown>) =>
        Object.assign(s, {
          person: s.person ? (s.machine ?? "Hidden") : null,
          account: s.account ? (s.machine ?? "Hidden") : null,
          masked: true,
        });
      if (Array.isArray(body)) body.forEach(mask);
      else if (body.rows) {
        body.masked = true;
        body.rows.forEach((r: Record<string, unknown>, i: number) =>
          Object.assign(r, { email: "ws-0418", os_users: [], key: `row-${i}` }),
        );
      } else mask(body);
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const detail = await screen.findByRole("region", { name: "Session detail" });
    expect(within(detail).queryByRole("link", { name: /dana|Hidden/ })).toBeNull();
    // A machine is not looked up as an account: no other account's tier.
    expect(await within(detail).findByText("Claude account hidden")).toBeVisible();
    // The numbers are the same; the person is the machine the server sent.
    const kpis = within(detail).getByRole("group", { name: "This session in numbers" });
    expect(kpis).toHaveTextContent(/Requests1.*Tool calls2/);
    expect(await within(detail).findByRole("img", { name: /^Session timeline:/ })).toBeVisible();
    expect(within(detail).queryByText(/example\.com/)).toBeNull();
  });
});

type Json = Record<string, unknown>;

interface Changes {
  summary?: Json;
  /** The steps answer's steps, changed. */
  steps?: (steps: Json[]) => Json[];
}

/** AI usage Activity with one session open beside the table, the answers changed by
 * `changes`. */
async function openSession(changes: Changes = {}, hash = "open=s-77") {
  window.history.replaceState(null, "", `/ai#${hash}`);
  const spy = mockApi("Codename", { mode: "open" });
  const base = spy.getMockImplementation()!;
  const reply = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  spy.mockImplementation(async (input, init) => {
    const res = await base(input, init);
    const url = String(input);
    if (url.includes("/s-77/summary")) return reply({ ...(await res.json()), ...changes.summary });
    if (url.includes("/s-77?") && changes.steps) {
      const body = await res.json();
      return reply({ ...body, steps: changes.steps(body.steps) });
    }
    return res;
  });
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  render(
    <App
      initialTheme="dark"
      queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    />,
  );
  const detail = await screen.findByRole("region", { name: "Session detail" });
  const kpis = within(detail).getByRole("group", { name: "This session in numbers" });
  await within(kpis).findByText("Requests");
  await waitFor(() => expect(kpis.querySelector("[aria-busy], [data-skeleton]")).toBeNull());
  return { detail, kpis, spy };
}

/** A step of s-77 at 18:00 plus `sec` seconds, every field empty. */
const stepAt = (sec: number) => ({
  time: new Date(Date.UTC(2026, 9, 22, 18, 0, sec)).toISOString(),
  role: null,
  tool: null,
  mcp_server: null,
  mcp_tool: null,
  path: null,
  web_host: null,
  program: null,
  prompt_chars: null,
  input_chars: null,
  output_chars: null,
});

const stepRows = (detail: HTMLElement) =>
  within(within(detail).getByRole("list", { name: "Session steps" }))
    .queryAllByRole("listitem")
    .map((r) => r.textContent ?? "");

const tile = (kpis: HTMLElement, label: string) =>
  kpis.querySelector(`[data-kpi="${label}"]`) as HTMLElement;

describe("Agents session detail (BACKLOG P1)", () => {
  it("shows the whole session's numbers, Not reported for tokens, zeros muted", async () => {
    const { detail, kpis, spy } = await openSession({ summary: { files: 0 } });
    await waitFor(() => expect(tile(kpis, "Requests")).toHaveTextContent("Requests1"));
    // The session's reads hold the whole session (30 days).
    const urls = spy.mock.calls.map(([u]) => String(u));
    expect(urls.filter((u) => /\/s-77(\/summary)?\?days=30$/.test(u))).toHaveLength(2);
    // Blocked as the flags read it: no result in an ended session.
    expect(tile(kpis, "Tool calls")).toHaveTextContent("Tool calls22 failed or blocked");
    const tokens = within(tile(kpis, "Tokens")).getByText("Not reported");
    expect(tokens.parentElement).toHaveClass("text-text-muted");
    // Words on one line in the body size, never wrapped in the number font (fix list S2).
    expect(tokens).toHaveClass("whitespace-nowrap", "text-md", "font-normal");
    expect(within(tile(kpis, "Files")).getByText("0")).toHaveClass("text-text-muted");
    expect(tile(kpis, "Flags")).toHaveTextContent("Blocked or failed call, New MCP server");
    // Content: one line saying none is collected, and no way to open it.
    expect(
      within(detail).getByText("Content is not collected. Sizes and names only."),
    ).toBeVisible();
    expect(within(detail).getByRole("button", { name: "Show events in Logs" })).toBeVisible();
  });

  it("shows tokens in and out when telemetry reported them", async () => {
    const { kpis } = await openSession({
      summary: { tokens_in: 1500, tokens_out: 300, files_outside: 1 },
    });
    await waitFor(() => expect(tile(kpis, "Tokens")).toHaveTextContent("1,800In 1,500, out 300"));
    expect(tile(kpis, "Files")).toHaveTextContent("1 outside the folder");
  });

  it("shows flagged steps only, in the address, and says when the steps are cut", async () => {
    const { detail } = await openSession({ summary: { steps_cut: true, steps: 9000 } });
    expect(await within(detail).findByText(/Showing the first 5 of 9,000 steps/)).toBeVisible();
    await userEvent.click(within(detail).getByRole("button", { name: "Flagged only" }));
    expect(window.location.hash).toMatch(/show=flagged/);
    const rows = within(within(detail).getByRole("list", { name: "Session steps" })).getAllByRole(
      "listitem",
    );
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringMatching(/File access/),
      expect.stringMatching(/Web or MCP access/),
    ]);
    await userEvent.click(within(detail).getByRole("button", { name: "All" }));
    expect(window.location.hash).not.toMatch(/show=/);
  });

  it("flags from the whole rule: failures, no result, new MCP servers, never bookkeeping", async () => {
    const failure = {
      time: "2026-10-22T18:00:10+00:00",
      event: "post_tool_use_failure",
      role: "tool_result",
      tool: "Read",
      mcp_server: null,
      mcp_tool: null,
      path: "/home/dana/app/auth.py",
      web_host: null,
      program: null,
      prompt_chars: null,
      input_chars: null,
      output_chars: null,
      event_id: "e3f",
      type: "tool_result",
    };
    const bookkeeping = { ...failure, event: "pre_tool_use", tool: "SubagentHandback" };
    const { detail } = await openSession({
      summary: { new_mcp: [], failed: 1, unanswered: 1, blocked: 2 },
      steps: (steps) => [
        ...steps.slice(0, 3),
        failure,
        {
          ...bookkeeping,
          time: "2026-10-22T18:02:00+00:00",
          event_id: "e9",
          type: "tool_call",
          counted: false,
        },
        ...steps.slice(3),
      ],
    });
    await userEvent.click(within(detail).getByRole("button", { name: "Flagged only" }));
    // The failed Read (call and result) and the MCP call with no result in an ended session;
    // the bookkeeping call with no result is not a call the server counts (D186).
    expect(stepRows(detail)).toEqual([
      expect.stringMatching(/^.*File accessRead \/home/),
      expect.stringMatching(/^.*Tool resultRead Failed/),
      expect.stringMatching(/^.*Web or MCP accessMCP github/),
    ]);
    // Conversation keeps the same steps, by turn.
    await userEvent.click(within(detail).getByRole("button", { name: "Conversation" }));
    const turn = within(detail).getByRole("list", { name: "Turn 1" });
    const rows = within(turn)
      .getAllByRole("listitem")
      .map((r) => r.textContent);
    expect(rows).toEqual([
      expect.stringMatching(/^.*Prompt 3 tool calls/),
      expect.stringMatching(/Read Failed/),
      expect.stringMatching(/MCP No result/),
      expect.stringMatching(/Finished, 3 tool calls, 1 failed$/),
    ]);
    expect(within(detail).queryByText("Session started")).toBeNull();
  });

  it("says when no step is flagged, with Show all", async () => {
    const { detail } = await openSession(
      { summary: { new_mcp: [], state: "open" } },
      "open=s-77&show=flagged",
    );
    expect(await within(detail).findByText("No flagged steps in this session.")).toBeVisible();
    await userEvent.click(within(detail).getByRole("button", { name: "Show all" }));
    expect(window.location.hash).not.toMatch(/show=/);
  });

  it("on a cut list never flags a call whose result may be past the cut", async () => {
    // Cut before the turn ended: the calls' results may come after step 4.
    const cut = await openSession(
      {
        summary: { new_mcp: [], steps_cut: true, steps: 9000 },
        steps: (steps) => steps.slice(0, 4),
      },
      "open=s-77&show=flagged",
    );
    expect(
      await within(cut.detail).findByText("None of the first 4 steps is flagged."),
    ).toBeVisible();
    expect(
      within(cut.detail).getByText(
        "The whole session has 2 failed or blocked calls, past the steps shown.",
      ),
    ).toBeVisible();
  });

  it("opens a sent link to a session the list does not show, with its own numbers", async () => {
    const { detail, kpis } = await openSession();
    expect(within(detail).getByRole("heading", { name: "Session on ws-0042" })).toBeVisible();
    await waitFor(() => expect(tile(kpis, "Flags")).toHaveTextContent("New MCP server"));
  });

  it("opens the session's records in Logs with its window", async () => {
    const { detail } = await openSession();
    await userEvent.click(within(detail).getByRole("button", { name: "Show events in Logs" }));
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    // A minute either side of the first and last records.
    const local = (iso: string) =>
      new Date(iso).toLocaleString("en-US", {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
      });
    expect(
      await screen.findByText(
        `From AI usage > Session on ws-0042, ${local("2026-10-22T17:59:00Z")} to ${local("2026-10-22T18:05:00Z")}`,
        { exact: false },
      ),
    ).toBeVisible();
    await userEvent.click(screen.getByRole("tab", { name: "SQL" }));
    await waitFor(() =>
      expect(document.body.textContent).toContain("template_id = 'claude_hooks'"),
    );
  });

  it("says flagged steps need the numbers when they did not load", async () => {
    window.history.replaceState(null, "", "/ai#open=s-77&show=flagged");
    const spy = mockApi("Codename", { mode: "open" });
    const base = spy.getMockImplementation()!;
    spy.mockImplementation(async (input, init) =>
      String(input).includes("/summary")
        ? new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 })
        : base(input, init),
    );
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const detail = await screen.findByRole("region", { name: "Session detail" });
    expect(
      await within(detail).findByText(
        "Flagged steps could not be worked out: this session's numbers did not load.",
      ),
    ).toBeVisible();
    // The bar claims nothing about flags it cannot know: no segment says "not flagged".
    const drawn = await within(detail).findByRole("img", { name: /^Session timeline:/ });
    for (const el of drawn.querySelectorAll<HTMLElement>("[data-segment]")) {
      expect(el.getAttribute("title")).not.toMatch(/not flagged/);
    }
    const box = within(detail)
      .getByText("Flagged steps could not be worked out: this session's numbers did not load.")
      .closest("[data-empty]") as HTMLElement;
    expect(within(box).getByRole("button", { name: "Retry" })).toBeVisible();
  });

  it("draws the session as a bar of its steps, with a legend counted by the server", async () => {
    const { detail } = await openSession({
      summary: {
        types: { prompt: 3, tool_call: 0, tool_result: 7, file_access: 1, access: 1, other: 2 },
        failed: 1,
      },
    });
    const bar = await within(detail).findByRole("img", { name: /^Session timeline:/ });
    // One graphic with a spoken summary of the whole session's counts.
    expect(bar).toHaveAccessibleName(
      "Session timeline: 3 prompt, 0 tool call, 7 tool result, 1 file access, 1 web or MCP access, 2 other, 1 failed, 2 reached outside the session",
    );
    // One segment per step in order, colored by the server's type; other is an outline.
    expect(
      [...bar.querySelectorAll("[data-segment]")].map((s) => s.getAttribute("data-segment")),
    ).toEqual(["other", "prompt", "file_access", "access", "other"]);
    // Ice and graphite, the neutral for results; reaching outside the session is hatched.
    // Filled inline from the series variables, so the built CSS cannot leave a type empty.
    expect((bar.querySelector('[data-segment="prompt"]') as HTMLElement).style.background).toBe(
      "var(--series-ice)",
    );
    const file = bar.querySelector('[data-segment="file_access"]') as HTMLElement;
    expect(file).toHaveAttribute("data-hatched", "true");
    expect(file.style.background).toContain("var(--series-graphite)");
    expect(file.getAttribute("title")).toMatch(/reached outside the session/);
    const access = bar.querySelector('[data-segment="access"]') as HTMLElement;
    expect(access.style.background).toContain("var(--series-ice)");
    expect(bar.querySelector('[data-segment="prompt"]')).not.toHaveAttribute("data-hatched");
    expect(
      within(detail).getByText(
        "Hatched: a file access or a web or MCP access, the steps that reach outside the session.",
      ),
    ).toBeVisible();
    expect(bar.querySelector('[data-segment="other"]')).toHaveClass("border-text-muted");
    // Between the numbers and the View switch, as in the mock.
    const kpis = within(detail).getByRole("group", { name: "This session in numbers" });
    const view = within(detail).getByRole("group", { name: "View" });
    expect(kpis.compareDocumentPosition(bar) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(bar.compareDocumentPosition(view) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // The legend names every type with the whole session's count, and the failed mark; the
    // three kinds of tool call sit under one total, the Tool calls tile's number (fix list
    // S3: "Tool call 0" read beside "Tool calls 2").
    const legend = within(detail).getByRole("list", { name: "Step types" });
    expect([...legend.querySelectorAll(":scope > li")].map((li) => li.textContent)).toEqual([
      "Prompt3",
      "Tool result7",
      "Other2",
      "Failed1",
      "Tool calls 2:In the session0File access1Web or MCP access1",
    ]);
    const calls = legend.querySelector('[data-legend="tool_calls"]') as HTMLElement;
    const kinds = within(calls).getByRole("list", { name: "Tool calls by kind" });
    expect(within(kinds).getAllByRole("listitem")).toHaveLength(3);
    const tiles = within(detail).getByRole("group", { name: "This session in numbers" });
    expect(tile(tiles, "Tool calls")).toHaveTextContent(/^Tool calls2/);
    expect(calls.textContent).toMatch(/^Tool calls 2:/);
    // No tab stops of its own: the steps are reached in the list.
    expect(bar.querySelectorAll("[tabindex], button, a")).toHaveLength(0);
  });

  it("opens a segment's step below: scrolled to and focused", async () => {
    const { detail } = await openSession();
    const bar = await within(detail).findByRole("img", { name: /^Session timeline:/ });
    await userEvent.click(bar.querySelector('[data-segment="access"]')!);
    const row = document.activeElement as HTMLElement;
    expect(row.dataset.steps).toBe("e4");
    expect(row).toHaveTextContent(/Web or MCP accessMCP github/);
    expect(row).toHaveClass("bg-row-selected");
    // In Conversation the same step is its call row; the turn end is its own row.
    await userEvent.click(within(detail).getByRole("button", { name: "Conversation" }));
    await userEvent.click(bar.querySelectorAll('[data-segment="other"]')[1]!);
    expect(document.activeElement).toHaveTextContent(/^.*Finished, 2 tool calls/);
  });

  it("says the bar shows the loaded steps of a cut session, and dims what is not flagged", async () => {
    const { detail } = await openSession(
      { summary: { steps_cut: true, steps: 9000 } },
      "open=s-77&show=flagged",
    );
    const bar = await within(detail).findByRole("img", {
      name: /the bar shows the first 5 steps$/,
    });
    expect(
      within(detail).getByText(
        "The bar shows the first 5 steps; the counts are for the whole session.",
      ),
    ).toBeVisible();
    // Flagged only: the unanswered calls stay, the rest is dimmed.
    expect(bar.querySelector('[data-segment="prompt"]')).toHaveClass("opacity-25");
    expect(bar.querySelector('[data-segment="access"]')).not.toHaveClass("opacity-25");
  });

  it("opens a flagged step from a run whose first step is not flagged (Flagged only)", async () => {
    // Two parallel Bash calls; the one result goes to the first, so the second has none.
    const bash = (id: string, event: string, type: string, sec: number) => ({
      ...stepAt(sec),
      event,
      tool: "Bash",
      program: "git",
      event_id: id,
      type,
    });
    const { detail } = await openSession(
      {
        summary: { new_mcp: [], unanswered: 1, blocked: 1 },
        steps: (steps) => [
          steps[0]!,
          steps[1]!,
          bash("b1", "pre_tool_use", "tool_call", 20),
          bash("b2", "pre_tool_use", "tool_call", 21),
          bash("r1", "post_tool_use", "tool_result", 22),
          steps[4]!,
        ],
      },
      "open=s-77&show=flagged",
    );
    const bar = await within(detail).findByRole("img", { name: /^Session timeline:/ });
    const run = bar.querySelector('[data-segment="tool_call"]') as HTMLElement;
    expect(run).not.toHaveClass("opacity-25");
    expect(run).toHaveAttribute("data-opens", "b2");
    await userEvent.click(run);
    expect((document.activeElement as HTMLElement).dataset.steps).toBe("b2");
    // Everything else is dimmed, says why, and does nothing.
    const result = bar.querySelector('[data-segment="tool_result"]') as HTMLElement;
    expect(result).toHaveClass("opacity-25");
    expect(result.getAttribute("title")).toMatch(/\(not flagged\)$/);
    expect(result).not.toHaveAttribute("data-opens");
  });

  it("opens the flagged step of a slice in a long session (Flagged only)", async () => {
    const many = Array.from({ length: 1200 }, (_, i) => ({
      ...stepAt(i),
      event: i % 2 ? (i === 801 ? "post_tool_use_failure" : "post_tool_use") : "pre_tool_use",
      tool: "Bash",
      event_id: `x${i}`,
      type: i % 2 ? "tool_result" : "tool_call",
    }));
    const { detail } = await openSession(
      { summary: { new_mcp: [], state: "open", failed: 1, blocked: 1 }, steps: () => many },
      "open=s-77&show=flagged",
    );
    const bar = await within(detail).findByRole("img", { name: /^Session timeline:/ });
    const lit = [...bar.querySelectorAll<HTMLElement>("[data-segment]")].filter(
      (el) => !el.classList.contains("opacity-25"),
    );
    // A sliced bar leaves no gaps and sets no minimum widths, so it fits a phone-width pane.
    const row = bar.querySelector<HTMLElement>('[data-bar="segments"]')!;
    expect(row.className).toMatch(/overflow-hidden/);
    expect(row.className).not.toMatch(/gap-px/);
    expect(bar.querySelector(".min-w-px")).toBeNull();
    // Only the slices holding the failed call or its result are lit, each opening that step.
    expect(lit.map((el) => el.dataset.opens)).toEqual(
      lit.length === 1 ? ["x800"] : ["x800", "x801"],
    );
    for (const el of lit) {
      await userEvent.click(el);
      expect((document.activeElement as HTMLElement).dataset.steps).toBe(el.dataset.opens);
    }
  });

  it("never marks a failed bookkeeping call on the bar, as the server never counts it", async () => {
    const { detail } = await openSession({
      steps: (steps) => [
        ...steps.slice(0, 4),
        {
          ...stepAt(30),
          event: "post_tool_use_failure",
          tool: "SubagentHandback",
          event_id: "h1",
          type: "tool_result",
          counted: false,
        },
        steps[4]!,
      ],
    });
    const bar = await within(detail).findByRole("img", { name: /^Session timeline:/ });
    expect(bar.querySelector("[data-failed]")).toBeNull();
    expect(bar.getAttribute("aria-label")).not.toMatch(/failed/);
    const legend = within(detail).getByRole("list", { name: "Step types" });
    expect(within(legend).queryByText("Failed")).toBeNull();
  });

  it("opens the turn that follows a step Conversation does not list (a second session start)", async () => {
    const { detail } = await openSession({
      steps: (steps) => [
        steps[0]!,
        steps[1]!,
        { ...steps[0]!, time: "2026-10-22T18:00:07+00:00", event_id: "s2" },
        ...steps.slice(2),
      ],
    });
    await userEvent.click(within(detail).getByRole("button", { name: "Conversation" }));
    const bar = await within(detail).findByRole("img", { name: /^Session timeline:/ });
    const second = bar.querySelectorAll<HTMLElement>('[data-segment="other"]')[1]!;
    expect(second).toHaveAttribute("data-opens", "e3");
    await userEvent.click(second);
    expect((document.activeElement as HTMLElement).dataset.steps).toBe("e3");
  });

  it("draws a slice as its majority type and ticks it when any step reached outside", async () => {
    const many = Array.from({ length: 1200 }, (_, i) => ({
      ...stepAt(i),
      event: i % 2 ? "post_tool_use" : "pre_tool_use",
      tool: "Bash",
      event_id: `m${i}`,
      type: i === 3 ? "file_access" : i % 2 ? "tool_result" : "tool_call",
      ...(i === 3 ? { tool: "Read", path: "/home/dana/app/a.py" } : {}),
    }));
    const { detail } = await openSession({ steps: () => many });
    const bar = await within(detail).findByRole("img", { name: /^Session timeline:/ });
    const segs = bar.querySelectorAll<HTMLElement>("[data-bar=segments] > span");
    const ticks = bar.querySelectorAll<HTMLElement>("[data-bar=ticks] > span");
    // The three rows line up: one cell per segment.
    expect(ticks).toHaveLength(segs.length);
    // Drawn exactly as the legend's Tool call (no hatch), and ticked below.
    const legendCall = within(detail)
      .getByRole("list", { name: "Step types" })
      .querySelector('[data-mark="tool_call"]') as HTMLElement;
    expect(segs[0]).toHaveAttribute("data-segment", "tool_call");
    expect(segs[0]!.style.background).toBe(legendCall.style.background);
    expect(segs[0]).not.toHaveAttribute("data-hatched");
    expect(ticks[0]).toHaveAttribute("data-tick", "true");
    expect(ticks[0]!.style.background).toBe("var(--text-secondary)");
    expect(segs[0]!.getAttribute("title")).toMatch(
      /; 1 of these steps reached outside the session$/,
    );
    // The next slice holds no outside step: no tick, nothing about outside on hover.
    expect(ticks[1]).not.toHaveAttribute("data-tick");
    expect(segs[1]!.getAttribute("title")).not.toMatch(/outside/);
    expect(
      within(detail).getByText(
        "Tick below: at least one step in this part of the bar reached outside the session (a file, the web, or an MCP server).",
      ),
    ).toBeVisible();
  });

  it("says the numbers did not load, with Retry, and no zeros", async () => {
    window.history.replaceState(null, "", "/ai#open=s-77");
    const spy = mockApi("Codename", { mode: "open" });
    const base = spy.getMockImplementation()!;
    spy.mockImplementation(async (input, init) =>
      String(input).includes("/summary")
        ? new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 })
        : base(input, init),
    );
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const detail = await screen.findByRole("region", { name: "Session detail" });
    expect(await within(detail).findByText(/This session's numbers did not load/)).toBeVisible();
    expect(within(detail).getByRole("button", { name: "Retry Requests" })).toBeVisible();
    expect(within(detail).queryByText("Not reported")).toBeNull();
  });
});

describe("AI inventory (ADR-0038 section 7)", () => {
  it("lists every type, splits Active from Excluded, and excludes with a reason", async () => {
    window.history.replaceState(null, "", "/ai/inventory");
    const spy = mockApi("Codename", { mode: "open" });
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const card = await screen.findByRole("region", { name: "AI inventory" });
    await within(card).findByText("ChatGPT");
    expect(within(card).queryByText("Lab Notes App")).toBeNull();
    // One filter bar: State, Type, Status. Nothing is unreviewed here, so Status opens on
    // All and the header says "0 to review" (ADR-0052 section 3.3).
    const type = within(card).getByRole("combobox", { name: "Type" });
    expect(optionLabels(type)).toContain("MCP servers (1)");
    // Only types with items in the view: the one app is excluded, so it is not offered here.
    expect(optionLabels(type).some((o) => /^Microsoft 365 apps/.test(o))).toBe(false);
    expect(within(card).getByRole("combobox", { name: "Status" })).toHaveValue("all");
    expect(document.querySelector("[data-header-count]")).toHaveTextContent(/^0 to review$/);
    expect(within(card).queryByRole("button", { name: "Reset" })).toBeNull();
    await choose(within(card).getByRole("combobox", { name: "Status" }), "approved");
    expect(window.location.pathname + window.location.hash).toBe("/ai/inventory#status=approved");
    expect(within(card).queryByText("ChatGPT")).toBeNull();
    expect(within(card).getByText("1 of 2 items")).toBeVisible();
    await userEvent.click(within(card).getByRole("button", { name: "Reset" }));
    await within(card).findByText("ChatGPT");
    await userEvent.click(within(card).getByRole("button", { name: "Exclude github" }));
    const form = within(card).getByRole("form", { name: "Exclude github" });
    await userEvent.type(within(form).getByLabelText("Reason"), "IT's own server");
    await userEvent.click(within(form).getByRole("button", { name: "Exclude" }));
    expect(
      spy.mock.calls.some(
        ([u, init]) => String(u).includes("/api/ai/inventory/exclusions") && init?.method === "PUT",
      ),
    ).toBe(true);
    await userEvent.click(within(card).getByRole("button", { name: /^Excluded/ }));
    const row = (await within(card).findByText("Lab Notes App")).closest("tr") as HTMLElement;
    expect(row).toHaveTextContent("Pilot app");
    // Group by sits in the filter bar, not in the card's title row (D254); the exports are
    // the page header's two secondary buttons (one filter row, owner 2026-11-16).
    const bar = within(card).getByRole("group", { name: "Filter the inventory" });
    const actions = document.querySelector<HTMLElement>("[data-header-actions]")!;
    expect(within(actions).getByRole("button", { name: /^Export CSV/ })).toBeVisible();
    expect(within(actions).getByRole("button", { name: /^Export JSON/ })).toBeVisible();
    expect(within(bar).queryByRole("button", { name: /^Export/ })).toBeNull();
    // One excluded item makes one group whatever the grouping: no Group by there.
    expect(within(bar).queryByLabelText("Group by")).toBeNull();
    await userEvent.click(within(card).getByRole("button", { name: /^Active/ }));
    expect(await within(bar).findByLabelText("Group by")).toBeVisible();
    const head = card.querySelector<HTMLElement>("[data-card-header]")!;
    expect(within(head).queryByRole("button")).toBeNull();
    expect(within(head).queryByRole("combobox")).toBeNull();
  });

  async function openInventory(role: "admin" | "analyst") {
    window.history.replaceState(null, "", "/ai/inventory");
    const spy = mockApi("Codename", { mode: "login", signedIn: true, role });
    const base = spy.getMockImplementation() as typeof fetch;
    // One service still to review, beside the approved MCP server.
    spy.mockImplementation(async (input, init) => {
      const res = await base(input, init);
      if (!/\/api\/ai\/inventory\?/.test(String(input))) return res;
      const body = await res.json();
      body.items[0].status = "unreviewed";
      body.to_review = 1; // the server counts it
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const card = await screen.findByRole("region", { name: "AI inventory" });
    await within(card).findByText("ChatGPT");
    return { spy, card };
  }

  it("opens on Unreviewed when something waits, and an admin reviews it in place", async () => {
    const { spy, card } = await openInventory("admin");
    expect(within(card).getByRole("combobox", { name: "Status" })).toHaveValue("unreviewed");
    expect(document.querySelector("[data-header-count]")).toHaveTextContent(/^1 to review$/);
    // The usual view: a clean address and no Reset. The approved server is under All.
    expect(window.location.hash).toBe("");
    expect(within(card).queryByRole("button", { name: "Reset" })).toBeNull();
    expect(within(card).queryByText("github")).toBeNull();
    // Devices here are every device, unlike Activity's "Devices not matched"; hover says so.
    expect(within(card).getByRole("columnheader", { name: "Devices" })).toHaveAttribute(
      "title",
      "Every device seen using it, with or without a person matched",
    );
    // The row's picker keeps the width of "Not approved" in a squeezed cell.
    expect(within(card).getByRole("combobox", { name: "Review status of ChatGPT" })).toHaveClass(
      "w-max",
    );
    await choose(
      within(card).getByRole("combobox", { name: "Review status of ChatGPT" }),
      "approved",
    );
    const sent = spy.mock.calls.find(
      ([u, init]) =>
        String(u).endsWith("/api/ai/services/chatgpt/status") && init?.method === "PUT",
    );
    expect(JSON.parse(String(sent?.[1]?.body))).toEqual({ status: "approved" });
    // The Excluded view is out of review: it lists everything excluded, whatever the default.
    await userEvent.click(within(card).getByRole("button", { name: /^Excluded/ }));
    const excluded = (await within(card).findByText("Lab Notes App")).closest("tr") as HTMLElement;
    expect(within(card).getByRole("combobox", { name: "Status" })).toHaveValue("all");
    expect(within(excluded).queryByRole("combobox")).toBeNull();
    await userEvent.click(within(card).getByRole("button", { name: /^Active/ }));
    expect(within(card).getByRole("combobox", { name: "Status" })).toHaveValue("unreviewed");
    // An MCP server is reviewed through its rule; Unreviewed clears the rule.
    await choose(within(card).getByRole("combobox", { name: "Status" }), "all");
    await choose(
      within(card).getByRole("combobox", { name: "Review status of github" }),
      "not_approved",
    );
    const rule = spy.mock.calls.find(
      ([u, init]) => String(u).endsWith("/api/ai/mcp-rules") && init?.method === "PUT",
    );
    expect(JSON.parse(String(rule?.[1]?.body))).toEqual({
      pattern: "github",
      status: "not_approved",
    });
    await userEvent.click(within(card).getByRole("button", { name: "Reset" }));
    // The export is the view: it carries the Status filter.
    await userEvent.click(screen.getByRole("button", { name: /^Export CSV/ }));
    expect(
      spy.mock.calls.some(([u]) => /inventory\/export\?.*status=unreviewed/.test(String(u))),
    ).toBe(true);
  });

  it("says so when a review is not saved", async () => {
    const { spy, card } = await openInventory("admin");
    const base = spy.getMockImplementation() as typeof fetch;
    spy.mockImplementation(async (input, init) =>
      String(input).endsWith("/api/ai/services/chatgpt/status")
        ? new Response(JSON.stringify({ error: { code: "internal", message: "It broke" } }), {
            status: 500,
            headers: { "content-type": "application/json" },
          })
        : base(input, init),
    );
    await choose(
      within(card).getByRole("combobox", { name: "Review status of ChatGPT" }),
      "approved",
    );
    expect(await within(card).findByRole("alert")).toHaveTextContent(
      /^The review status was not saved: /,
    );
  });

  it("shows the status as text to an analyst: review stays with admins", async () => {
    const { card } = await openInventory("analyst");
    expect(within(card).getByRole("combobox", { name: "Status" })).toHaveValue("unreviewed");
    expect(within(card).queryByRole("combobox", { name: /^Review status of/ })).toBeNull();
    const row = within(card).getByText("ChatGPT").closest("tr") as HTMLElement;
    expect(within(row).getByText("Unreviewed")).toBeVisible();
  });
});

describe("Agents merged into AI usage (ADR-0054 rows 1 and 8)", () => {
  it.each([
    ["/agents", "/ai"],
    ["/agents/overview", "/ai"],
    ["/agents/sessions", "/ai"],
    ["/agents#overview", "/ai"],
    ["/agents/tools", "/ai/inventory#type=mcp"],
    ["/agents/mcp?from=mail", "/ai/inventory?from=mail#type=mcp"],
    ["/agents/accounts", "/ai/inventory#type=claude_account"],
    ["/ai/services#time=24h", "/ai#time=24h"],
    ["/ai/people", "/ai"],
  ])("sends the old address %s to %s", async (old, now) => {
    const { canonical } = await import("@/lib/route");
    window.history.replaceState(null, "", old);
    expect(canonical()).toBe(now);
  });

  it("lists Claude accounts as an Inventory type, with the tier and its evidence", async () => {
    window.history.replaceState(null, "", "/agents/accounts");
    const spy = mockApi("Codename", { mode: "open" });
    const base = spy.getMockImplementation()!;
    spy.mockImplementation(async (input, init) => {
      const res = await base(input, init);
      if (!/\/api\/ai\/inventory\?/.test(String(input))) return res;
      const body = await res.json();
      body.items.push({
        type: "claude_account",
        key: "dana@mail.test",
        name: "dana@mail.test",
        status: null,
        people: 1,
        devices: 1,
        first_seen: "2026-10-20T09:00:00+00:00",
        last_seen: "2026-10-29T09:00:00+00:00",
        where: ["Claude Code hooks plugin"],
        excluded: null,
        tier: "personal",
        evidence: "mail.test is not an organization domain",
      });
      // Something waits for review, so the Status filter would open on Unreviewed: a type
      // with no review status must still list its rows (designer gate, #709).
      body.to_review = Math.max(1, body.to_review ?? 0);
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const card = await screen.findByRole("region", { name: "AI inventory" });
    await waitFor(() =>
      expect(window.location.pathname + window.location.hash).toBe(
        "/ai/inventory#type=claude_account",
      ),
    );
    const type = within(card).getByRole("combobox", { name: "Type" });
    expect(type).toHaveValue("claude_account");
    expect(optionLabels(type)).toContain("Claude accounts (1)");
    const row = (await within(card).findByText("dana@mail.test")).closest("tr") as HTMLElement;
    expect(within(row).getByText("Claude account")).toBeVisible();
    expect(within(row).getByText("Personal")).toHaveAttribute(
      "title",
      "mail.test is not an organization domain",
    );
    expect(within(row).getByText("No review")).toBeVisible();
    expect(within(card).queryByText("ChatGPT")).toBeNull();
    expect(within(card).queryByRole("combobox", { name: "Status" })).toBeNull();
  });
});

describe("The inventory without View people in AI usage (D242)", () => {
  /** What the server sends a viewer without the permission. */
  function masked(spy: ReturnType<typeof mockApi>) {
    const base = spy.getMockImplementation()!;
    spy.mockImplementation(async (input, init) => {
      const res = await base(input, init);
      if (!/\/api\/ai\/inventory\?/.test(String(input))) return res;
      const body = await res.json();
      body.masked = true;
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
  }

  it("says names are hidden on the inventory", async () => {
    window.history.replaceState(null, "", "/ai/inventory");
    const spy = mockApi("Codename", { mode: "open" });
    masked(spy);
    vi.resetModules();
    const { loadBranding } = await import("@/lib/branding");
    await loadBranding();
    const { App } = await import("@/app/App");
    render(
      <App
        initialTheme="dark"
        queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      />,
    );
    const card = await screen.findByRole("region", { name: "AI inventory" });
    await within(card).findByText("ChatGPT");
    await namesHiddenInBody(card);
  });
});

describe("AI usage: the time filter (ADR-0052 section 3.7; owner, 2026-11-13)", () => {
  const asked = (spy: ReturnType<typeof mockApi>) =>
    spy.mock.calls
      .map(([u]) => new URL(String(u), "http://x"))
      .filter((u) => u.pathname === "/api/ai/activity");

  it("has the five choices in the address, and Custom asks with a start and an end", async () => {
    const spy = await openAi();
    const time = await screen.findByRole("group", { name: "Time" });
    expect(
      within(time)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["1 hour", "24 hours", "7 days", "30 days", "Custom"]);
    expect(within(time).getByRole("button", { name: "7 days" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.queryByText(/All time/)).toBeNull();
    // The default is not in the address and shows no Reset; another choice is, and does.
    expect(window.location.hash).toBe("");
    expect(screen.queryByRole("button", { name: "Reset" })).toBeNull();
    await userEvent.click(within(time).getByRole("button", { name: "30 days" }));
    expect(window.location.hash).toBe("#time=30d");
    expect(screen.getByRole("button", { name: "Reset" })).toBeVisible();
    await waitFor(() => {
      const start = Date.parse(String(asked(spy).at(-1)?.searchParams.get("start")));
      expect(Date.now() - start).toBeGreaterThan(29.9 * 86_400_000);
    });
    expect(asked(spy).at(-1)?.searchParams.get("end")).toBeNull();

    await userEvent.click(within(time).getByRole("button", { name: "Custom" }));
    const { fireEvent } = await import("@testing-library/react");
    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-11-01T08:00" } });
    fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-11-02T08:00" } });
    await waitFor(() => expect(asked(spy).at(-1)?.searchParams.get("end")).not.toBeNull());
    const frag = new URLSearchParams(window.location.hash.slice(1));
    expect(frag.get("time")).toBe("custom");
    expect(frag.get("from")).toBe(new Date("2026-11-01T08:00").toISOString());
    expect(asked(spy).at(-1)?.searchParams.get("start")).toBe(frag.get("from"));
    await userEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(window.location.hash).toBe("");
  });

  it("opens on the time an address names, and keeps it across the page's tabs", async () => {
    window.history.replaceState(null, "", "/ai#time=24h");
    await openAiAt();
    const pressed = async () =>
      within(await screen.findByRole("group", { name: "Time" })).getByRole("button", {
        name: "24 hours",
      });
    expect(await pressed()).toHaveAttribute("aria-pressed", "true");
    const tabs = screen.getByRole("navigation", { name: "AI usage tabs" });
    const inventory = within(tabs).getByRole("link", { name: "Inventory" });
    expect(inventory).toHaveAttribute("href", "/ai/inventory#time=24h");
    await userEvent.click(inventory);
    expect(window.location.pathname + window.location.hash).toBe("/ai/inventory#time=24h");
    await userEvent.click(within(tabs).getByRole("link", { name: "Activity" }));
    expect(window.location.pathname + window.location.hash).toBe("/ai#time=24h");
    expect(await pressed()).toHaveAttribute("aria-pressed", "true");
    // With the usual time, a tab link has no fragment.
    await userEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(within(tabs).getByRole("link", { name: "Inventory" })).toHaveAttribute(
      "href",
      "/ai/inventory",
    );
  });
});

describe("AI usage Activity (ADR-0054, D283)", () => {
  it("opens on Activity with the panels and the scored table", async () => {
    window.history.replaceState(null, "", "/ai");
    const spy = await openAiAt();
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    const rows = await within(table).findAllByRole("row");
    // The header row, then the session (score 6), then the hourly rows by score.
    expect(rows.slice(1).map((r) => within(r).getAllByRole("cell")[0]?.textContent)).toEqual([
      "6",
      "5",
      "0",
    ]);
    const session = rows[1] as HTMLElement;
    expect(session).toHaveTextContent("Session");
    expect(session).toHaveTextContent("Blocked or failed call");
    expect(within(session).getAllByRole("cell")[0]).toHaveAttribute(
      "title",
      "Unreviewed 2, New MCP server 3, After hours 1",
    );
    expect(rows[2]).toHaveTextContent("Activity by hour");
    expect(screen.getByRole("region", { name: "Approval" })).toHaveTextContent("Unreviewed");
    // The whole AI usage answer is not read on this tab.
    expect(spy.mock.calls.some(([u]) => String(u).includes("/api/ai/usage"))).toBe(false);
    // Flagged only leaves out the row with no flags.
    await userEvent.click(within(table).getByRole("button", { name: "Flagged only" }));
    expect(within(table).getByText("1 session · 1 Activity by hour row")).toBeInTheDocument();
    // The status is the Service column's badge, not repeated as a chip.
    expect(within(table).queryByText("Unreviewed", { selector: "span.rounded-badge" })).toBeNull();
    expect(screen.getByRole("region", { name: "Services" })).toHaveTextContent(
      "1 person, 1 device not matched",
    );
    // "Devices" on Activity are those not matched to a person, and the labels say so.
    expect(screen.getByRole("region", { name: "Approval" })).toHaveTextContent(
      "Devices not matched",
    );
    // No Copilot slice, so no note on what it counts.
    expect(document.querySelector("[data-copilot-note]")).toBeNull();
    // The Service facet is as wide as its value, not its longest service name.
    const facet = within(table).getByRole("combobox", { name: "Service" });
    expect(facet.querySelectorAll("[data-select-sizer]")).toHaveLength(0);
    // Status and Kind too, so the row is even.
    for (const name of ["Status", "Kind"])
      expect(
        within(table).getByRole("combobox", { name }).querySelectorAll("[data-select-sizer]"),
      ).toHaveLength(0);
    // A session row opens the session pane beside the table, from a button (keyboard too),
    // and the session stays in the address.
    const first = within(table).getAllByRole("row")[1] as HTMLElement;
    expect(within(first).getByRole("link", { name: "alice@example.com" })).toBeInTheDocument();
    await userEvent.click(within(first).getByRole("button", { name: /open the session/ }));
    expect(await screen.findByRole("region", { name: "The open session" })).toBeInTheDocument();
    expect(window.location.hash).toContain("open=s-77");
    // The pane's account tiers are read for the page's time, not a fixed 30 days.
    await waitFor(() =>
      expect(
        spy.mock.calls.some(([u]) => /\/api\/agents\/accounts\?.*start=/.test(String(u))),
      ).toBe(true),
    );
    // An Activity by hour row opens its own events in Logs, from SQL the server builds.
    const hourly = within(table).getAllByRole("row")[2] as HTMLElement;
    await userEvent.click(within(hourly).getByRole("button", { name: /open in Logs/ }));
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    const asked = spy.mock.calls.map(([u]) => String(u)).find((u) => u.includes("/drill"));
    expect(asked).toContain("address=10.20.1.5");
    expect(asked).not.toContain("person=");
  });

  it("says the list holds the newest rows of how many (ADR-0058)", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity((body) => {
      body.cut = true;
      body.total_rows = 6004;
    });
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    expect(
      await within(table).findByText("Top risks are from the newest 3 of 6,004 rows"),
    ).toBeInTheDocument();
    // The count by kind is the list's, not the range's.
    expect(
      within(table).getByText("In the list: 1 session · 2 Activity by hour rows"),
    ).toBeInTheDocument();
  });

  it("says Volume outlier is judged on each row's own kept days, never from one day for the page (owner, 2026-12-06)", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity(() => undefined);
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    const about = await within(table).findByRole("img", { name: /^How this is counted/ });
    expect(about).toHaveAccessibleName(
      expect.stringContaining(
        "Volume outlier: the last active day has over 3 times the person's usual daily events " +
          "for that service, at least 20. A row can get this flag only if that person used that " +
          "service on at least 7 days in the 30 days before, and those days are still stored. " +
          "After hours: ",
      ),
    );
    expect(about.getAttribute("aria-label")).not.toMatch(/judged from|in this range yet/);
  });

  it("has no cut note when the list holds every row", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity(() => undefined);
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    await within(table).findAllByRole("row");
    expect(within(table).queryByText(/Top risks are from the newest/)).toBeNull();
    expect(within(table).getByText("1 session · 2 Activity by hour rows")).toBeInTheDocument();
  });

  it("says one event, not one events, after a row's Activity of 1", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity(() => undefined);
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    expect(
      await within(table).findByRole("button", { name: "1 event: open in Logs" }),
    ).toBeInTheDocument();
    expect(
      within(table).getByRole("button", { name: "4 events: open in Logs" }),
    ).toBeInTheDocument();
  });

  it("offers no open control on a row with nothing to open", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity((body) => {
      for (const r of body.rows as { kind: string; addresses: string[]; machines: string[] }[])
        if (r.kind === "hourly") r.addresses = r.machines = [];
    });
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    const hourly = (await within(table).findAllByRole("row"))[2] as HTMLElement;
    expect(within(hourly).queryByRole("button")).toBeNull();
  });

  it("says when a row's events could not be opened", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity(
      () => undefined,
      { mode: "open" },
      (u) =>
        u.includes("/api/ai/activity/drill")
          ? new Response(JSON.stringify({ detail: "Not a service in the catalog" }), {
              status: 400,
              headers: { "content-type": "application/json" },
            })
          : null,
    );
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    const hourly = (await within(table).findAllByRole("row"))[2] as HTMLElement;
    await userEvent.click(within(hourly).getByRole("button", { name: /open in Logs/ }));
    expect(await within(table).findByRole("alert")).toHaveTextContent(
      "Not a service in the catalog",
    );
  });

  it("reads its 90 days when Custom has no start, and says it read less", async () => {
    window.history.replaceState(null, "", "/ai#time=custom");
    const spy = await openWithActivity((body) => {
      body.start = "2026-07-12T12:00:00+00:00";
    });
    expect(
      await screen.findByText(/Activity shows at most 90 days: Jul 12 to/),
    ).toBeInTheDocument();
    const asked = spy.mock.calls
      .map(([u]) => String(u))
      .find((u) => u.includes("/api/ai/activity?"));
    expect(asked).toContain("days=90");
    expect(asked).not.toContain("start=");
  });

  it("says no sources can be read on Activity too", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity(
      (body) => {
        body.sources = [];
        body.rows = [];
      },
      { mode: "login", signedIn: true, role: "analyst" },
    );
    expect(await screen.findByText("You cannot read any sources yet.")).toBeInTheDocument();
  });

  it("hides names as text, with the notice, for a viewer without the permission", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity((body) => {
      const rows = body.rows as { person: string | null; device: string | null; masked: boolean }[];
      rows[0] = { ...rows[0]!, person: "Hidden", device: null, masked: true };
    });
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    const first = (await within(table).findAllByRole("row"))[1] as HTMLElement;
    expect(within(first).getByText("Hidden")).toBeInTheDocument();
    expect(within(first).queryByRole("link", { name: "Hidden" })).toBeNull();
    expect(screen.getByText(/names are hidden/i)).toBeInTheDocument();
  });

  it("filters from the panels and keeps the filters in the address", async () => {
    window.history.replaceState(null, "", "/ai");
    await openAiAt();
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    await within(table).findAllByRole("row");
    // A service in the donut's legend filters the table to it.
    const services = screen.getByRole("region", { name: "Services" });
    await userEvent.click(within(services).getByRole("button", { name: /ChatGPT/ }));
    expect(window.location.hash).toContain("svc=chatgpt");
    expect(within(table).getByText("2 Activity by hour rows")).toBeInTheDocument();
    // A status in Approval filters by it.
    const approval = screen.getByRole("region", { name: "Approval" });
    await userEvent.click(within(approval).getByRole("button", { name: "Approved" }));
    expect(window.location.hash).toContain("status=approved");
    expect(within(table).getByText("No rows match.")).toBeInTheDocument();
  });

  it("lists a Copilot conversation with its app, its chips, and its events in Logs (D284)", async () => {
    window.history.replaceState(null, "", "/ai");
    const spy = await openWithActivity((body) => {
      const rows = body.rows as Record<string, unknown>[];
      rows.push({
        ...rows[1],
        kind: "copilot",
        key: "c|t-1|Word",
        person: "bob@example.com",
        device: null,
        service_id: "microsoft_copilot",
        service: "Microsoft Copilot",
        activity: 3,
        sources: ["Microsoft 365"],
        flags: ["unreviewed", "after_hours"],
        chips: ["jailbreak", "xpia"],
        score: 3,
        addresses: [],
        machines: [],
        app_host: "Word",
        thread_id: "t-1",
        resources: 12,
      });
      (body.services as Record<string, unknown>[]).push({
        service_id: "microsoft_copilot",
        name: "Microsoft Copilot",
        status: "unreviewed",
        events: 40,
        people: 1,
        devices: 0,
      });
    });
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    // The slice counts events while the table counts conversations: one line under the
    // donut, the whole of it in the card's (i).
    const services = screen.getByRole("region", { name: "Services" });
    await waitFor(() =>
      expect(services).toHaveTextContent("Copilot counts events, not the table's conversations"),
    );
    expect(
      within(services).getByRole("img", { name: /^How this is counted: Events per service/ }),
    ).toHaveAccessibleName(
      expect.stringContaining(
        "Microsoft Copilot counts its Copilot interactions and the DNS, proxy, and other " +
          "events that name its sites; the table below counts its conversations.",
      ),
    );
    const rows = await within(table).findAllByRole("row");
    const copilot = rows.find((r) =>
      r.textContent?.includes("Copilot conversation"),
    ) as HTMLElement;
    expect(copilot).toHaveTextContent("Microsoft Copilot · Word");
    expect(copilot).toHaveTextContent("Jailbreak flagged");
    expect(copilot).toHaveTextContent("Cross-prompt injection flagged");
    expect(copilot).toHaveTextContent("12 resources read");
    // Chips are not scored: the score's hover lists the flags only.
    expect(within(copilot).getAllByRole("cell")[0]).toHaveAttribute(
      "title",
      "Unreviewed 2, After hours 1",
    );
    expect(
      within(table).getByText("1 session · 2 Activity by hour rows · 1 Copilot conversation"),
    ).toBeInTheDocument();
    // Kind narrows to the conversations.
    await userEvent.click(within(table).getByRole("combobox", { name: "Kind" }));
    await userEvent.click(await screen.findByRole("option", { name: "Copilot conversation" }));
    expect(window.location.hash).toContain("kind=copilot");
    expect(within(table).getByText("1 Copilot conversation")).toBeInTheDocument();
    // Its open control opens the thread's events in Logs, by thread id, with no person.
    const only = within(table).getAllByRole("row")[1] as HTMLElement;
    await userEvent.click(within(only).getByRole("button", { name: /interactions: open in Logs/ }));
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    const asked = spy.mock.calls.map(([u]) => String(u)).find((u) => u.includes("/drill"));
    expect(asked).toContain("thread=t-1");
    expect(asked).not.toContain("bob");
  });

  it("lists a browser session with its counts, Files uploaded, and its records in Logs (ADR-0056)", async () => {
    window.history.replaceState(null, "", "/ai");
    const spy = await openWithActivity((body) => {
      const rows = body.rows as Record<string, unknown>[];
      rows.push({
        ...rows[1],
        kind: "browser",
        key: "b|chatgpt|2026-10-10T09:00:00+00:00|ws-0042",
        person: "carol@example.com",
        device: "ws-0042",
        activity: 4,
        sources: ["Browser extension"],
        flags: ["unreviewed", "after_hours"],
        chips: ["files_uploaded"],
        score: 3,
        addresses: ["192.0.2.10"],
        machines: ["ws-0042"],
        active_seconds: 540,
        prompts: 3,
        prompt_chars: 1200,
        uploads: 1,
        upload_bytes: 48213,
        pastes: 2,
        paste_chars: 1800,
      });
    });
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    const rows = await within(table).findAllByRole("row");
    const browser = rows.find((r) => r.textContent?.includes("Browser extension")) as HTMLElement;
    expect(browser).toHaveTextContent("Browser session");
    for (const text of [
      "Files uploaded",
      "9 min active",
      "3 prompts, 1,200 characters",
      "1 upload, 47 KB",
      "2 pastes, 1,800 characters",
    ])
      expect(within(browser).getByText(text)).toBeInTheDocument();
    // The browser's own report, from the address it came from (T97).
    expect(within(browser).getByText("Browser extension")).toHaveAttribute(
      "title",
      "As the browser reported it, from 192.0.2.10",
    );
    // Chips are not scored: the score's hover lists the flags only.
    expect(within(browser).getAllByRole("cell")[0]).toHaveAttribute(
      "title",
      "Unreviewed 2, After hours 1",
    );
    expect(
      within(table).getByText("1 session · 2 Activity by hour rows · 1 browser session"),
    ).toBeInTheDocument();
    // Kind narrows to the browser rows.
    await userEvent.click(within(table).getByRole("combobox", { name: "Kind" }));
    await userEvent.click(await screen.findByRole("option", { name: "Browser session" }));
    expect(window.location.hash).toContain("kind=browser");
    expect(within(table).getByText("1 browser session")).toBeInTheDocument();
    // Its open control opens its devices' records in Logs, with no person.
    const only = within(table).getAllByRole("row")[1] as HTMLElement;
    await userEvent.click(within(only).getByRole("button", { name: /records: open in Logs/ }));
    await waitFor(() => expect(window.location.pathname).toBe("/investigate/logs"));
    const asked = spy.mock.calls.map(([u]) => String(u)).find((u) => u.includes("/drill"));
    expect(asked).toContain("kind=browser");
    expect(asked).toContain("named=true");
    expect(asked).toContain("machine=ws-0042");
    expect(asked).not.toContain("carol");
    // The Logs page says the drill reads the whole device (owner, 2026-11-26).
    expect(
      await screen.findByText(/Includes all activity from this device in this time\.$/),
    ).toBeInTheDocument();
  });
});

describe("Match labels on AI usage Activity (ADR-0048 L1 to L5, B7, B8)", () => {
  const json = (body: unknown) =>
    new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
  const at = "2026-10-10T07:58:00+00:00";
  // One Activity by hour row per way a person was found, beside the mock's own rows.
  const matched: Record<string, Record<string, unknown>> = {
    firewall: { how: "firewall", source: "paloalto_threat", person: "corp\\frank" },
    log: { how: "log", source: "proxy", person: "carol@example.com" },
    userid: {
      how: "userid",
      at,
      source: "paloalto_userid",
      person: "corp\\bob",
      assumed: true,
      assumed_until: "2026-10-10T19:58:00+00:00",
    },
    older: { how: "userid", at, source: "paloalto_userid", person: "corp\\bob", older: true },
    vpn: { how: "vpn", at, source: "paloalto_globalprotect", person: "corp\\carol" },
    logon: {
      how: "logon",
      at,
      source: "dc",
      person: "dave@example.com",
      assumed: true,
      assumed_until: "2026-10-10T19:58:00+00:00",
    },
    signin: { how: "signin", at, source: "m365_signin", person: "erin@example.com" },
  };

  function addRows(body: Record<string, unknown>, masked = false) {
    const rows = body.rows as Record<string, unknown>[];
    const hourly = rows[1]!;
    for (const [k, m] of Object.entries(matched))
      rows.push({
        ...hourly,
        key: `h|${k}`,
        service: `Service ${k}`,
        level: "attributed",
        lookup_ip: "10.20.1.11",
        ...m,
        ...(masked ? { person: "ws-0041", masked: true } : {}),
      });
    rows.push(
      {
        ...hourly,
        key: "h|handover",
        service: "Service handover",
        person: null,
        device: "10.20.3.40",
        level: "possible",
        possible: masked ? [] : ["corp\\dave", "corp\\erin"],
        possible_count: 2,
        reason: "handover",
        lookup_ip: "10.20.3.40",
        lookup_from: "2026-10-10T11:10:00+00:00",
        last: "2026-10-10T11:50:00+00:00",
        masked,
      },
      {
        ...hourly,
        key: "h|many",
        service: "Service many",
        person: null,
        device: "ws-0050",
        level: "possible",
        possible: masked ? [] : ["alice@example.com", "bob@example.com", "carol@example.com"],
        possible_count: 5,
        reason: "several",
        lookup_ip: "10.20.1.30",
        masked,
      },
    );
    // The mock's own hourly rows were not matched, and its session has no match fields.
    for (const r of rows) if (r.kind === "hourly" && !r.level) r.level = "none";
    body.possible_rows = 2;
  }

  const rowOf = (table: HTMLElement, service: string) =>
    within(table)
      .getAllByRole("row")
      .find((r) => r.textContent?.includes(service)) as HTMLElement;
  const label = (row: HTMLElement) =>
    within(row).getAllByRole("cell")[1]!.querySelector<HTMLElement>(".text-xs");
  // The whole sentence, the label's hover before the link's own line.
  const said = (row: HTMLElement) => label(row)?.getAttribute("title")?.split("\n")[0];

  it("says how each person was found in a short word, the sentence on hover", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity((body) => addRows(body));
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    await within(table).findAllByRole("row");
    const row = (service: string) => rowOf(table, `Service ${service}`);
    const shortWords = Object.fromEntries(
      [...Object.keys(matched), "handover", "many"].map((k) => [k, label(row(k))?.textContent]),
    );
    expect(shortWords).toEqual({
      firewall: "Firewall log",
      log: "Log line",
      userid: "User-ID",
      older: "User-ID",
      vpn: "GlobalProtect",
      logon: "Logon",
      signin: "Sign-in",
      handover: "Possible: 2 people",
      many: "Possible: 5 people",
    });
    expect(said(row("firewall"))).toBe("Named in the firewall's log (paloalto_threat)");
    expect(said(row("log"))).toBe("Named on the log line (proxy)");
    expect(said(row("userid"))).toMatch(
      /^Attributed by User-ID at Oct 10, \d+:58 [AP]M \(paloalto_userid\), no sign-out seen, assumed until Oct 10, \d+:58 [AP]M$/,
    );
    expect(said(row("older"))).toMatch(
      /^Attributed by User-ID at .+ \(paloalto_userid\), more than an hour before this use$/,
    );
    expect(said(row("vpn"))).toMatch(
      /^Attributed by GlobalProtect login at .+ \(paloalto_globalprotect\)$/,
    );
    expect(said(row("logon"))).toMatch(
      /^Attributed by logon at .+ \(dc\), no sign-out seen, assumed until /,
    );
    expect(said(row("signin"))).toMatch(/^Attributed by company sign-in at .+ \(m365_signin\)$/);
    expect(said(row("handover"))).toBe(
      "Possible: corp\\dave or corp\\erin; the address changed hands in this hour",
    );
    expect(said(row("many"))).toBe(
      "Possible: alice@example.com, bob@example.com or carol@example.com and 2 more; several " +
        "people signed in on this machine",
    );
    // Muted, on the name's line, never link blue; names are text, never links.
    expect(label(row("userid"))).toHaveClass("text-text-secondary", "truncate");
    expect(label(row("userid"))).not.toHaveClass("text-accent-text");
    expect(within(row("handover")).queryByRole("link", { name: "corp\\dave" })).toBeNull();
    // A session, and a row matched to nobody, carry no label.
    for (const r of within(table).getAllByRole("row").slice(1))
      if (/Session|10\.20\.1\.5/.test(r.textContent ?? "")) expect(label(r)).toBeNull();
  });

  it("opens who had the address in the row's hour, naming the people the label names", async () => {
    window.history.replaceState(null, "", "/ai");
    const span = (person: string, start: string) => ({
      kind: "userid",
      start,
      end: null,
      capped: false,
      person,
      machine: null,
      mac: null,
      source: "paloalto_userid",
    });
    const spy = await openWithActivity(
      (body) => addRows(body),
      { mode: "open" },
      (u) =>
        u.includes("/api/addresses/10.20.3.40?")
          ? json({
              ip: "10.20.3.40",
              at: "2026-10-10T11:50:00+00:00",
              max_age_hours: 24,
              holders: [],
              masked: false,
              spans: [
                span("corp\\erin", "2026-10-10T11:35:00+00:00"),
                span("corp\\dave", "2026-10-10T11:05:00+00:00"),
              ],
            })
          : null,
    );
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    await within(table).findAllByRole("row");
    const link = within(rowOf(table, "Service handover")).getByRole("link", {
      name: "Possible: 2 people",
    });
    expect(link).toHaveAttribute(
      "href",
      "/investigate/people#ip=10.20.3.40&at=2026-10-10T11%3A50%3A00%2B00%3A00" +
        "&since=2026-10-10T11%3A10%3A00%2B00%3A00",
    );
    await userEvent.click(link);
    const card = await screen.findByRole("region", {
      name: "Who had this address at Oct 10, 11:10 AM to 11:50 AM",
    });
    // One line per holder: the name a link, then the label's words, the source in mono.
    for (const name of ["corp\\dave", "corp\\erin"])
      expect(await within(card).findByRole("link", { name })).toBeVisible();
    const lines = [...card.querySelectorAll("p")].map((p) => p.textContent);
    expect(lines).toEqual([
      "corp\\erin, by User-ID at Oct 10, 11:35 AM (paloalto_userid)",
      "corp\\dave, by User-ID at Oct 10, 11:05 AM (paloalto_userid)",
    ]);
    expect(within(card).getAllByText("paloalto_userid")[0]).toHaveClass("font-mono");
    // Below the summary and its KPI row, as the page's other cards are.
    const summary = screen.getByRole("region", { name: "Summary" });
    expect(summary).toContainElement(card);
    expect(
      spy.mock.calls.some(([u]) =>
        String(u).includes(
          "/api/addresses/10.20.3.40?at=2026-10-10T11%3A50%3A00%2B00%3A00" +
            "&since=2026-10-10T11%3A10%3A00%2B00%3A00",
        ),
      ),
    ).toBe(true);
  });

  it("counts the rows possible under Services and lists them in the table", async () => {
    // Another filter is on: the line turns it off, so the table lists the rows it counts.
    window.history.replaceState(null, "", "/ai#kind=session");
    await openWithActivity((body) => addRows(body));
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    await within(table).findAllByRole("row");
    const services = screen.getByRole("region", { name: "Services" });
    await userEvent.click(within(services).getByRole("button", { name: "2 rows possible" }));
    expect(window.location.hash).toContain("match=possible");
    expect(window.location.hash).not.toContain("kind=");
    // The table agrees with the line: the server's count, the rows it lists.
    expect(within(table).getByText("2 Activity by hour rows")).toBeInTheDocument();
    expect(within(table).getByRole("combobox", { name: "Match" })).toHaveTextContent("Possible");
    await userEvent.click(within(table).getByRole("button", { name: "Reset" }));
    expect(window.location.hash).not.toContain("match=");
  });

  it("says how many of the rows possible are in the list when the list is cut", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity((body) => {
      addRows(body);
      body.cut = true;
      body.total_rows = 6004;
      body.possible_rows = 12;
    });
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    await within(table).findAllByRole("row");
    const services = screen.getByRole("region", { name: "Services" });
    await userEvent.click(
      within(services).getByRole("button", { name: "12 rows possible, 2 in the list" }),
    );
    // The table lists those 2 and says they are the list's.
    expect(within(table).getByText("In the list: 2 Activity by hour rows")).toBeInTheDocument();
  });

  it("names no possible person without View people in AI usage", async () => {
    window.history.replaceState(null, "", "/ai");
    await openWithActivity((body) => {
      addRows(body, true);
      const rows = body.rows as Record<string, unknown>[];
      rows[0] = { ...rows[0]!, person: "Hidden", device: null, masked: true };
    });
    const table = await screen.findByRole("region", { name: "Use by person and service" });
    await within(table).findAllByRole("row");
    expect(said(rowOf(table, "Service handover"))).toBe(
      "Possible: 2 people; the address changed hands in this hour",
    );
    expect(said(rowOf(table, "Service many"))).toBe(
      "Possible: 5 people; several people signed in on this machine",
    );
    // An attributed label names its source and time, never the person.
    expect(said(rowOf(table, "Service userid"))).toMatch(/^Attributed by User-ID/);
    expect(table).not.toHaveTextContent(/corp\\|example\.com/);
    for (const el of table.querySelectorAll(".text-xs[title]"))
      expect(el.getAttribute("title")).not.toMatch(/corp\\|example\.com/);
    // "Hidden" says what it needs on hover.
    expect(within(table).getByText("Hidden")).toHaveAttribute("title", NEEDS_VIEW_PEOPLE);
  });
});
