import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MonthlyRun, ReportList, ReportOff } from "@/lib/api";
import { ReportsPage } from "@/features/reports/ReportsPage";
import { pageFromPath, pathFor } from "@/lib/route";

// A fixed December 2026 day: the list's months and times are synthetic (CLAUDE.md 6).
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-03T12:00:00Z"));
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
  window.history.replaceState(null, "", "/");
});

const row = (id: string, month: string, at: string, author: string | null = "alice") => ({
  report_id: id,
  month,
  timezone: "UTC",
  author,
  generated_at: at,
  sources: ["pa_fw", "proxy"],
  template_version: 1,
});

/** GET /api/reports as the server answers it (synthetic): November twice, October once. */
function list(over: Partial<ReportList> = {}, off: ReportOff | null = null): ReportList {
  return {
    reports: [
      row("r-nov-2", "2026-11", "2026-12-02T18:00:00+00:00", "bob"),
      row("r-nov-1", "2026-11", "2026-12-02T16:00:00+00:00"),
      row("r-oct", "2026-10", "2026-11-02T16:00:00+00:00", null),
    ],
    restricted: false,
    keeps_fewer: [],
    sources: ["dns_logs", "pa_fw", "proxy"],
    generate: { month: "2026-11", allowed: true, off },
    monthly_run: null,
    ...over,
  };
}

const off = (reason: ReportOff["reason"], detail: string): ReportOff => ({
  reason,
  detail,
  opens_at: null,
  not_whole: [],
});

type Answer = { status: number; body: unknown };

/** Renders the page with GET /api/reports answering `body`; POSTs answer `posted`. */
function show(
  body: ReportList,
  posted: Answer = { status: 201, body: row("r-new", "2026-11", "2026-12-03T12:00:00+00:00") },
) {
  window.history.replaceState(null, "", "/reports");
  const spy = vi.spyOn(globalThis, "fetch").mockImplementation((_url, init) => {
    const a = init?.method && init.method !== "GET" ? posted : { status: 200, body };
    return Promise.resolve(
      new Response(JSON.stringify(a.body), {
        status: a.status,
        headers: { "Content-Type": "application/json" },
      }),
    );
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ReportsPage />
    </QueryClientProvider>,
  );
  return spy;
}

const generate = () => screen.queryByRole("button", { name: "Generate report" });

describe("Reports (ADR-0058 rows 12, 17)", () => {
  it("has its own address, apart from a stored report's", () => {
    expect(pageFromPath("/reports")).toBe("reports");
    expect(pathFor("reports")).toBe("/reports");
    expect(pageFromPath("/reports/r-oct")).toBe("report");
  });

  it("lists each stored report under its month, newest first, each opening its document", async () => {
    show(list());
    const table = await screen.findByRole("table", { name: "Reports" });
    const groups = within(table).getAllByRole("rowgroup").slice(1); // after the head
    expect(groups.map((g) => g.getAttribute("aria-label"))).toEqual([
      "November 2026",
      "October 2026",
    ]);
    // November's two reports are listed under it, each by its author and sources.
    const november = within(groups[0] as HTMLElement)
      .getAllByRole("row")
      .slice(1);
    expect(november).toHaveLength(2);
    expect(within(november[0] as HTMLElement).getByText("bob")).toBeTruthy();
    expect(within(november[1] as HTMLElement).getByText("alice")).toBeTruthy();
    expect(within(november[0] as HTMLElement).getByText("pa_fw, proxy")).toBeTruthy();
    // An author no longer known reads as on the document.
    expect(within(groups[1] as HTMLElement).getByText("Unknown")).toBeTruthy();
    const links = within(table).getAllByRole("link");
    expect(links.map((a) => a.getAttribute("href"))).toEqual([
      "/reports/r-nov-2",
      "/reports/r-nov-1",
      "/reports/r-oct",
    ]);
    fireEvent.click(links[2] as HTMLElement);
    expect(window.location.pathname).toBe("/reports/r-oct");
  });

  it("generates last month's report and opens it", async () => {
    const spy = show(list());
    const button = await waitFor(() => {
      const b = generate();
      expect(b).toBeEnabled();
      return b as HTMLElement;
    });
    expect(button).toHaveAttribute("title", "Generate the report for November 2026");
    fireEvent.click(button);
    await waitFor(() => expect(window.location.pathname).toBe("/reports/r-new"));
    const post = spy.mock.calls.find(([, init]) => init?.method === "POST");
    expect(String(post?.[0])).toBe("/api/reports");
    // The request names the month only: never a source list (rule 13).
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ month: "2026-11" });
  });

  it.each([
    ["not_open", "The report for November 2026 can be generated from December 2 at 16:00"],
    ["busy", "A report is being generated"],
    ["zone", "Monthly reports need a time zone on the hour"],
    [
      "recalculating",
      "The AI usage numbers are being recalculated; generate the report when that ends",
    ],
    ["no_source", "No source you can read was set up before the end of November 2026"],
  ] as const)("is off with the server's own reason under it: %s", async (reason, detail) => {
    show(list({}, off(reason, detail)));
    // Read as the button's reason: no capital after the colon.
    const said = `Generate report is off: ${detail.charAt(0).toLowerCase()}${detail.slice(1)}.`;
    const why = await screen.findByText(said);
    // Plain text, not a state notice, read as the button's description and its title.
    expect(why.closest("[role='note']")).toBeNull();
    expect(generate()).toBeDisabled();
    expect(generate()).toHaveAccessibleDescription(said);
    expect(generate()).toHaveAttribute("title", said);
  });

  it("shows a long reason in full, never cut, left-aligned with the header", async () => {
    const detail = "No source you can read was set up before the end of November 2026";
    show(list({}, off("no_source", detail)));
    const why = await screen.findByText(/no source you can read/);
    expect(why.textContent).toBe(
      "Generate report is off: no source you can read was set up before the end of November 2026.",
    );
    expect(why.className).not.toMatch(/truncate|line-clamp|text-right/);
    expect(why.id).toBe(generate()?.getAttribute("aria-describedby"));
  });

  const twelve = Array.from(
    { length: 12 },
    (_, i) => `source_${String(i + 1).padStart(2, "0")}_example`,
  );

  /** November no longer whole for `lost` of the twelve; `fewer` keep under 38 days. */
  function notWhole(lost: string[], fewer: string[]) {
    const whyOff: ReportOff = {
      ...off("not_whole", `These sources no longer keep all of November 2026: ${lost.join(", ")}`),
      not_whole: lost.map((source_id) => ({
        source_id,
        reason: "not_kept",
        days: 90,
        kept_from: "2026-11-10",
        raised_on: null,
      })),
    };
    const failure = {
      job: "reports.monthly_run",
      since: "2026-12-02T16:00:00+00:00",
      last_at: "2026-12-02T16:00:00+00:00",
      count: 1,
      detail: `ReportNotWholeError: ${whyOff.detail}`,
      message: whyOff.detail,
      extra: { month: "2026-11", reason: "not_whole", stopped: "true", sources: "99", of: "99" },
    };
    show(
      list(
        { sources: twelve, keeps_fewer: fewer, monthly_run: run({ state: "failing", failure }) },
        whyOff,
      ),
    );
  }

  it("says the sources no longer kept once, in the 38-day notice, by the reason code", async () => {
    notWhole(twelve, []);
    // The count from the list's own fields (never the run record's), and "see below" since
    // the notice names them.
    const line = "all 12 sources no longer keep all of November 2026 (see below)";
    const why = await screen.findByText(`Generate report is off: ${line}.`);
    expect(generate()).toHaveAccessibleDescription(why.textContent ?? "");
    const page = document.body.textContent ?? "";
    expect(page.split("source_12_example").length - 1).toBe(1);
    const notice = screen.getByText(/38 days of events/).closest("[role='note']");
    expect(notice?.textContent).toContain(
      `These no longer keep all of November 2026: ${twelve.join(", ")}.`,
    );
    const box = screen.getByText(/could not be made/).closest("[role='note']");
    expect(box?.textContent).toContain(`and stopped: ${line}.`);
  });

  it("says no 'see below' when the notice names none of them", async () => {
    notWhole(twelve, twelve);
    const notice = (await screen.findByText(/38 days of events/)).closest("[role='note']");
    expect(notice?.textContent).toContain("None of your 12 sources keeps that long.");
    const line = "all 12 sources no longer keep all of November 2026";
    expect(screen.getByText(`Generate report is off: ${line}.`)).toBeTruthy();
    const box = screen.getByText(/could not be made/).closest("[role='note']");
    expect(box?.textContent).toContain(`and stopped: ${line}.`);
    expect(document.body.textContent).not.toContain("see below");
  });

  it("counts only the sources no longer kept when some are", async () => {
    notWhole(twelve.slice(0, 3), []);
    expect(
      await screen.findByText(
        "Generate report is off: 3 sources no longer keep all of November 2026 (see below).",
      ),
    ).toBeTruthy();
  });

  it("shows the server's refusal when generating fails", async () => {
    show(list(), {
      status: 409,
      body: { detail: "A report is being generated", code: "report_busy" },
    });
    const button = await waitFor(() => {
      const b = generate();
      expect(b).toBeEnabled();
      return b as HTMLElement;
    });
    fireEvent.click(button);
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("A report is being generated");
    expect(window.location.pathname).toBe("/reports");
  });

  it("gives an Auditor no Generate and no notice about it", async () => {
    show(
      list(
        { keeps_fewer: ["proxy"], generate: { month: "2026-11", allowed: false, off: null } },
        null,
      ),
    );
    await screen.findByRole("table", { name: "Reports" });
    expect(generate()).toBeNull();
    expect(screen.queryByText(/38 days of events/)).toBeNull();
  });

  it("names the sources that keep fewer than 38 days, with a link to Sources", async () => {
    show(list({ keeps_fewer: ["dns_logs", "proxy"] }));
    const notice = (await screen.findByText(/38 days of events/)).closest("[role='note']");
    expect(notice?.textContent).toBe(
      "Monthly reports need 38 days of events from every source. These keep fewer days: dns_logs, proxy. Change it in Sources",
    );
    const link = within(notice as HTMLElement).getByRole("link");
    expect(link).toHaveAttribute("href", "/sources");
  });

  it("says none keeps that long when every source falls short, by the server's count", async () => {
    show(list({ keeps_fewer: ["dns_logs", "pa_fw", "proxy"] }));
    const notice = (await screen.findByText(/38 days of events/)).closest("[role='note']");
    expect(notice?.textContent).toBe(
      "Monthly reports need 38 days of events from every source. None of your 3 sources keeps that long. Change it in Sources",
    );
    // A separate state notice from Generate's own reason.
    expect(notice?.closest("[data-header-actions]")).toBeNull();
  });

  it("says All N sources for a report that read every source the reader can read", async () => {
    const all = { ...row("r-all", "2026-11", "2026-12-02T20:00:00+00:00"), sources: ["proxy", "pa_fw", "dns_logs"] }; // prettier-ignore
    show(list({ reports: [all, row("r-two", "2026-11", "2026-12-02T16:00:00+00:00")] }));
    const cell = await screen.findByText("All 3 sources");
    expect(cell).toHaveAttribute("title", "proxy, pa_fw, dns_logs");
    // A report of only some of them lists them as before.
    expect(screen.getByText("pa_fw, proxy")).toBeTruthy();
  });

  it("says once that other reports exist, never how many (D243)", async () => {
    show(list({ reports: [], restricted: true }));
    const notice = await screen.findByText(
      "Some reports read sources you can't read. Ask an admin for access.",
    );
    expect(notice.closest("[role='note']")).toBeTruthy();
    // Nothing listed is not "no reports" when some are hidden: the note alone, no empty box.
    expect(screen.queryByText("No reports yet.")).toBeNull();
    expect(document.querySelector("section.rounded-card")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("says when there is no report yet", async () => {
    show(list({ reports: [] }));
    expect(await screen.findByText("No reports yet.")).toBeTruthy();
    expect(screen.queryByText(/can't read/)).toBeNull();
  });
});

/** The monthly run as an Admin's list gives it (synthetic). */
const run = (over: Partial<MonthlyRun> = {}): MonthlyRun => ({
  owner: "alice",
  month: "2026-11",
  state: "waiting",
  detail: null,
  report_id: null,
  failure: null,
  opens_at: "2026-12-02T16:00:00+00:00",
  timezone: "UTC",
  ...over,
});

const runSwitch = () => screen.findByRole("switch", { name: "Make the report each month" });

describe("The monthly run (ADR-0058 row 19)", () => {
  it("is off until an Admin switches it on, which asks the server as that Admin", async () => {
    const spy = show(list({ monthly_run: run({ owner: null, state: "off" }) }), {
      status: 200,
      body: run(),
    });
    const sw = await runSwitch();
    expect(sw).not.toBeChecked();
    expect(screen.getByLabelText("Monthly run").textContent).toContain(
      "Off. When on, last month's report is made on the 2nd at 4:00 PM UTC, using your access.",
    );
    fireEvent.click(sw);
    await waitFor(() => {
      const put = spy.mock.calls.find(([, init]) => init?.method === "PUT");
      expect(String(put?.[0])).toBe("/api/reports/monthly-run");
      expect(JSON.parse(String(put?.[1]?.body))).toEqual({ on: true });
    });
  });

  it("says who it runs as and why it waits, in the server's words", async () => {
    const detail = "The report for November 2026 can be generated from December 2 at 16:00";
    show(list({ monthly_run: run({ detail }) }));
    expect(await runSwitch()).toBeChecked();
    const line = screen.getByLabelText("Monthly run");
    expect(line.textContent).toContain("Runs as alice.");
    expect(line.textContent).toContain(detail);
  });

  it("links the report it made", async () => {
    show(list({ monthly_run: run({ state: "made", report_id: "r-nov-1" }) }));
    await runSwitch();
    const link = within(screen.getByLabelText("Monthly run")).getByRole("link");
    expect(link).toHaveAttribute("href", "/reports/r-nov-1");
    expect(screen.getByLabelText("Monthly run").textContent).toContain(
      "The November 2026 report was made.",
    );
  });

  it("says a failed run as a state notice, with the reason Health shows and the next try", async () => {
    const failure = {
      job: "reports.monthly_run",
      since: "2026-12-02T16:00:00+00:00",
      last_at: "2026-12-03T11:00:00+00:00",
      count: 20,
      detail: "ForbiddenError: The monthly run's owner, alice, is disabled",
      message: "The monthly run's owner, alice, is disabled",
      extra: { month: "2026-11", reason: "owner", stopped: "false" },
    };
    show(list({ monthly_run: run({ state: "failing", failure }) }));
    await runSwitch();
    const notice = screen.getByText(/could not be made/).closest("[role='note']");
    // No capital after a colon, no error class, the app's time with UTC on hover.
    expect(notice?.textContent).toMatch(
      /^The November 2026 report could not be made: the monthly run's owner, alice, is disabled\. Failing since .+, tried 20 times; trying again each hour\.$/,
    );
    expect(notice?.textContent).not.toContain("ForbiddenError");
    expect(notice?.querySelector("time")).toHaveAttribute("title", "2026-12-02 16:00 UTC");
  });

  it("says it stopped trying once the month is no longer whole", async () => {
    const failure = {
      job: "reports.monthly_run",
      since: "2026-12-02T16:00:00+00:00",
      last_at: "2026-12-02T16:00:00+00:00",
      count: 1,
      detail: "ReportZoneError: Monthly reports need a time zone on the hour",
      message: "Monthly reports need a time zone on the hour",
      extra: { month: "2026-11", reason: "zone", stopped: "true" },
    };
    show(list({ monthly_run: run({ state: "failing", failure }) }));
    await runSwitch();
    const notice = screen.getByText(/could not be made/).closest("[role='note']");
    expect(notice?.textContent).toMatch(
      /^The November 2026 report could not be made\. Tried once on .+ and stopped: monthly reports need a time zone on the hour\.$/,
    );
    expect(notice?.textContent).not.toContain("each hour");
  });

  it("is not shown to anyone but an Admin", async () => {
    show(list());
    await screen.findByRole("table", { name: "Reports" });
    expect(screen.queryByRole("switch")).toBeNull();
  });
});
