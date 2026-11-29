import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AdminChanges } from "@/features/m365/AdminChanges";
import { AdminChangeView } from "@/features/search/AdminChangeView";
import { EventDetail } from "@/features/search/EventDetail";
import { api, type M365Overview, type QueryResult } from "@/lib/api";
import { ADMIN_EVENT, ADMIN_ID, ADMIN_RAW, ADMIN_VIEW, mockApi } from "./mockApi";

const AT = "2026-11-18T09:30:00+00:00";
// An Exchange record that is not an admin change (a mailbox read): the server answers 404.
const OTHER_ID = "01a1e3b0-5c2d-7a10-8f00-00000000beef";
const OTHER_RAW = '{"Operation":"MailItemsAccessed"}';

let writeText: ReturnType<typeof vi.fn>;

beforeEach(() => {
  writeText = vi.fn(() => Promise.resolve());
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
});

afterEach(() => vi.restoreAllMocks());

function wrap(children: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{children}</QueryClientProvider>);
}

/** `mockApi`, answering the full event of OTHER_ID as an Exchange record. */
function withOther(): ReturnType<typeof mockApi> {
  const spy = mockApi();
  const real = spy.getMockImplementation() as typeof fetch;
  spy.mockImplementation(async (url, init) =>
    String(url).endsWith("/api/query") && String(init?.body ?? "").includes(OTHER_ID)
      ? new Response(
          JSON.stringify({
            columns: ADMIN_EVENT.columns,
            rows: [[OTHER_ID, "m365_mgmt", AT, "m365_management_activity", "bob", "x", OTHER_RAW]],
            row_count: 1,
            truncated: false,
            elapsed_ms: 1,
            executed_sql: "",
            sources: [],
          }),
          { headers: { "content-type": "application/json" } },
        )
      : real(url, init),
  );
  return spy;
}

describe("The admin change view (ADR-0053 row 5)", () => {
  it("reads the sentence, then what changed, what it does, and the warnings", async () => {
    mockApi();
    wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} timeZone="UTC" />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(view.querySelector("p")?.textContent).toBe(
      "admin@example.com changed the transport rule Block spoofed mail at Nov 18, 9:30 AM.",
    );
    // The time is the app's format, UTC on hover.
    expect(within(view).getAllByText("Nov 18, 9:30 AM")[0]).toHaveAttribute(
      "title",
      "2026-11-18 09:30 UTC",
    );
    expect(
      within(view)
        .getAllByRole("heading")
        .map((h) => h.textContent),
    ).toEqual(["What changed", "What it does", "Warnings"]);
    const rows = [...view.querySelectorAll("dt")].map(
      (dt) => `${dt.textContent} | ${dt.nextElementSibling?.textContent}`,
    );
    expect(rows).toEqual([
      "Except when the From address is | Added ceo@example.com",
      "Priority | Changed 0 to 2",
      "Mode | Set to Enforce (its earlier value is not in the logs)",
      "Comments | Cleared (was temporary)",
    ]);
    expect(
      within(view).getByText("Compared with every change since this rule was created, on", {
        exact: false,
      }),
    ).toBeVisible();
    // A complete history: no settings list.
    expect(within(view).queryByRole("heading", { name: "Settings" })).toBeNull();
    // Values are log data, in mono.
    expect(within(view).getByText("ceo@example.com")).toHaveClass("font-mono");
  });

  it("shows a warning's text, reason, and ATT&CK ids under Known weak patterns only", async () => {
    mockApi();
    wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} timeZone="UTC" />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(within(view).getByText("Known weak patterns only")).toBeVisible();
    const warning = within(view).getByText("Lets mail through by its From address").closest("li")!;
    expect(
      within(warning).getByText(
        "The From address can be faked, so a spoofed message can use it to get past this rule",
      ),
    ).toBeVisible();
    expect(within(warning).getByText("T1656")).toBeVisible();
    expect(within(warning).getByText("T1566")).toBeVisible();
  });

  it("shows a value holding markup as text, cut at 300 with the whole value on hover", async () => {
    const markup = `<script>alert(1)</script><b>bold</b>${"x".repeat(400)}`;
    vi.spyOn(api, "adminChange").mockResolvedValue({
      ...ADMIN_VIEW,
      family: null,
      sentence: [{ text: markup, value: true, time: false }],
      changes: [],
      history: null,
      purpose: null,
      warnings: [],
      parameters: [{ name: "Comments", value: markup }],
    } as never);
    const { container } = wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(container.querySelector("script, b")).toBeNull();
    const shown = view.querySelector("p > span")!;
    expect(shown.textContent).toBe(`${markup.slice(0, 300)}…`);
    expect(shown).toHaveAttribute("title", markup);
    // An unknown cmdlet: its parameters as Name: value lines.
    const line = within(view).getByRole("listitem");
    expect(line.textContent).toBe(`Comments: ${markup.slice(0, 300)}…`);
  });

  it("says a blank value in words, and links to Identities for an admin only", async () => {
    const view = {
      ...ADMIN_VIEW,
      changes: [
        {
          change: "added",
          setting: "Sending server",
          name: "SendingInfrastructure",
          old: null,
          new: "",
        },
      ],
      warnings: [{ ...ADMIN_VIEW.warnings[0], action: "identities" }],
    };
    vi.spyOn(api, "adminChange").mockResolvedValue(view as never);
    for (const role of ["admin", "analyst"] as const) {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      client.setQueryData(["auth-state"], { mode: "login", user: { role }, csrf_token: null });
      const { unmount } = render(
        <QueryClientProvider client={client}>
          <AdminChangeView eventId={ADMIN_ID} at={AT} />
        </QueryClientProvider>,
      );
      const region = await screen.findByRole("region", { name: "Admin change" });
      expect(within(region).getByText("(blank)")).toBeVisible();
      const link = within(region).queryByRole("link", { name: "Set organization domains" });
      if (role === "admin") expect(link).toHaveAttribute("href", "/identities");
      else expect(link).toBeNull();
      unmount();
    }
  });

  it("ends a capped list with its count of settings left out", async () => {
    const more = {
      change: "more",
      setting: "and 7 more settings changed",
      name: "",
      old: null,
      new: null,
    };
    vi.spyOn(api, "adminChange").mockResolvedValue({ ...ADMIN_VIEW, changes: [more] } as never);
    wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(within(view).getByText("and 7 more settings changed")).toBeVisible();
    expect(within(view).queryByText("(blank)")).toBeNull();
  });

  it("claims no comparison when no earlier record was read", async () => {
    const history = { ...ADMIN_VIEW.history!, read: 0 };
    vi.spyOn(api, "adminChange").mockResolvedValue({
      ...ADMIN_VIEW,
      changes: [],
      history,
    } as never);
    wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(within(view).queryByText("No setting changed against the earlier records.")).toBeNull();
  });

  it("says so when nothing changed against the earlier records", async () => {
    vi.spyOn(api, "adminChange").mockResolvedValue({ ...ADMIN_VIEW, changes: [] } as never);
    wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(within(view).getByText("No setting changed against the earlier records.")).toBeVisible();
  });

  it("renders nothing for an event that is not an admin change, whose raw stays open", async () => {
    const spy = withOther();
    const { container } = wrap(<EventDetail columns={["event_id"]} row={[OTHER_ID]} />);
    expect(await screen.findByText(OTHER_RAW, { selector: "pre" })).toBeVisible();
    expect(spy.mock.calls.some(([u]) => String(u).includes(`${OTHER_ID}/admin-change`))).toBe(true);
    expect(screen.queryByRole("region", { name: "Admin change" })).toBeNull();
    expect(container.querySelector("[aria-expanded]")).toBeNull();
  });

  it("keeps the raw event open for a change the view cannot word in full yet", async () => {
    mockApi();
    vi.spyOn(api, "adminChange").mockResolvedValue({
      ...ADMIN_VIEW,
      family: null,
      cmdlet: "Add member to role",
      changes: [],
      history: null,
      purpose: null,
      warnings: [],
      parameters: [],
    } as never);
    wrap(<EventDetail columns={["event_id"]} row={[ADMIN_ID]} />);
    await screen.findByRole("region", { name: "Admin change" });
    expect(screen.queryByRole("button", { name: "Raw event" })).toBeNull();
    expect(screen.getByText(ADMIN_RAW, { selector: "pre" })).toBeVisible();
  });

  it("starts an admin change's raw event collapsed; it opens on click and Copy is exact", async () => {
    mockApi();
    wrap(<EventDetail columns={["event_id"]} row={[ADMIN_ID]} />);
    await screen.findByRole("region", { name: "Admin change" });
    const toggle = screen.getByRole("button", { name: "Raw event" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(document.querySelector("pre")).toBeNull();
    // Copy is one click away while the raw event is closed.
    await userEvent.click(screen.getByRole("button", { name: "Copy raw event" }));
    expect(writeText).toHaveBeenLastCalledWith(ADMIN_RAW);
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(document.querySelector("pre")?.textContent).toBe(ADMIN_RAW);
  });
});

describe("The admin change view, review of 686", () => {
  it("says a removal removed, and lists the settings it had", async () => {
    vi.spyOn(api, "adminChange").mockResolvedValue({
      ...ADMIN_VIEW,
      cmdlet: "Remove-TransportRule",
      changes: [],
      settings: [{ name: "Quarantine", setting: "Quarantine", value: "True" }],
    } as never);
    wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(within(view).getByText("Removed, with the settings listed below.")).toBeVisible();
    expect(within(view).queryByText("No setting changed against the earlier records.")).toBeNull();
    const lines = within(view)
      .getAllByRole("listitem")
      .map((li) => li.textContent);
    expect(lines).toContain("Quarantine: True");
  });

  it("says a removal's settings are not in the logs when none are known", async () => {
    vi.spyOn(api, "adminChange").mockResolvedValue({
      ...ADMIN_VIEW,
      cmdlet: "Remove-TransportRule",
      changes: [],
      settings: [],
    } as never);
    wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(within(view).getByText("Removed. Its settings are not in the logs.")).toBeVisible();
    expect(within(view).queryByText("Settings")).toBeNull();
  });

  it("names a list family's removed entries once, under What changed", async () => {
    const entry = { change: "removed", setting: "Entries", name: "Ids", old: "RjAx", new: null };
    vi.spyOn(api, "adminChange").mockResolvedValue({
      ...ADMIN_VIEW,
      cmdlet: "Remove-TenantAllowBlockListSpoofItems",
      history: null,
      changes: [entry],
      settings: [{ name: "Ids", setting: "Entries", value: "RjAx" }],
      warnings: [],
    } as never);
    wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} />);
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(within(view).getAllByText("RjAx")).toHaveLength(1);
    expect(within(view).queryByText("Settings")).toBeNull();
  });

  it("lists the settings only when the history is incomplete, with blanks in words", async () => {
    const settings = [{ name: "Comments", setting: "Comments", value: "" }];
    for (const complete of [true, false]) {
      const history = { ...ADMIN_VIEW.history!, complete };
      vi.spyOn(api, "adminChange").mockResolvedValue({ ...ADMIN_VIEW, history, settings } as never);
      const { unmount } = wrap(<AdminChangeView eventId={ADMIN_ID} at={AT} />);
      const view = await screen.findByRole("region", { name: "Admin change" });
      const part = within(view).queryByText("Settings");
      if (complete) expect(part).toBeNull();
      else expect(within(view).getByText("(blank)")).toBeVisible();
      unmount();
      vi.restoreAllMocks();
    }
  });

  it("shows an error other than 404 and keeps the raw event open", async () => {
    mockApi();
    vi.spyOn(api, "adminChange").mockRejectedValue(new Error("Server error"));
    wrap(<EventDetail columns={["event_id"]} row={[ADMIN_ID]} />);
    expect(await screen.findByText(ADMIN_RAW, { selector: "pre" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Raw event" })).toBeNull();
    expect(screen.getByRole("button", { name: /retry/i })).toBeVisible();
  });
});

describe("Microsoft 365 > Admin: a change's details panel", () => {
  it("shows the change in words, asking with the row's event ids and time", async () => {
    const spy = mockApi();
    const result = {
      columns: ["time", "actor", "operation", "events", "event_ids", "rank", "area"],
      rows: [[AT, "admin@example.com", "Set-TransportRule", 2, [ADMIN_ID, "g-2"], 3, "Policies"]],
      row_count: 1,
      truncated: false,
      elapsed_ms: 1,
      executed_sql: "",
    } as unknown as QueryResult;
    vi.spyOn(api, "m365List").mockResolvedValue(result);
    const m = {
      start: "2026-11-12T00:00:00+00:00",
      end: "2026-11-19T00:00:00+00:00",
      lists: { admin: "SELECT 1" },
    } as unknown as M365Overview;
    wrap(<AdminChanges m={m} timeZone="UTC" />);
    await userEvent.click(await screen.findByRole("button", { name: "Show details" }));
    const view = await screen.findByRole("region", { name: "Admin change" });
    expect(within(view).getByText("Lets mail through by its From address")).toBeVisible();
    await waitFor(() => {
      const asked = spy.mock.calls.map(([u]) => String(u)).find((u) => u.includes("admin-change"));
      expect(asked).toBe(
        `/api/events/${ADMIN_ID}/admin-change?at=${encodeURIComponent(AT)}&ids=g-2`,
      );
    });
  });
});
