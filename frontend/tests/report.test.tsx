import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ReportPage } from "@/features/reports/ReportPage";
import { keptUntil } from "@/features/reports/links";
import { pageFromPath, pathFor } from "@/lib/route";
import { ID, days, report, zeros } from "./reportFixture";

// Fixed November 2026 dates: the clock is pinned to a day both are still kept (CLAUDE.md 6).
const PINNED = process.env.REPORT_TEST_NOW ?? "2026-12-03T12:00:00Z";
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(PINNED));
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  window.history.replaceState(null, "", "/");
});

function show(body: unknown, status = 200) {
  window.history.replaceState(null, "", `/reports/${ID}`);
  const spy = vi.spyOn(globalThis, "fetch").mockImplementation(() =>
    Promise.resolve(
      new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      }),
    ),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ReportPage id={ID} />
    </QueryClientProvider>,
  );
  return spy;
}

const card = (name: string) => screen.getByRole("region", { name });

describe("the report document (ADR-0058 PR 12)", () => {
  it("has its own address", () => {
    expect(pageFromPath(`/reports/${ID}`)).toBe("report");
    expect(pathFor("report", ID)).toBe(`/reports/${ID}`);
    expect(pageFromPath("/reports/")).toBe("reports"); // the list (ADR-0058 PR 13)
  });

  it("renders from the stored row with no other request", async () => {
    const spy = show(report());
    await screen.findByText("In November the system stored 13,000 events from 2 sources.");
    expect(spy.mock.calls.map(([u]) => String(u))).toEqual([`/api/reports/${ID}`]);
    expect(screen.getByText("November 2026")).toBeTruthy();
    expect(screen.getByText("Dec 2, 4:00 PM")).toBeTruthy();
    expect(
      [...document.querySelectorAll("[data-card='section']")].map((c) =>
        c.getAttribute("aria-label"),
      ),
    ).toEqual([
      "From events to open alerts",
      "Detections by severity",
      "AI usage",
      "Top risks",
      "Sources",
    ]);
  });

  it("draws the four numbers with arrows and each one's month before", async () => {
    show(report());
    await screen.findByText("Up from 9,000 in October.");
    const funnel = card("From events to open alerts");
    const numbers = within(funnel).getAllByRole("listitem");
    expect(numbers.map((n) => n.querySelector("[data-number]")?.textContent)).toEqual([
      "13,000",
      "1,284",
      "37",
      "4",
    ]);
    expect(funnel.querySelectorAll("[data-arrow]").length).toBe(3);
    expect(funnel.textContent).not.toContain("%");
    // Alerts open Alerts > Handling on the month; events open Logs on it.
    const alerts = within(funnel).getByRole("link", { name: /37/ });
    expect(alerts.getAttribute("href")).toBe(
      "/alerts/handling#time=custom&from=2026-11-01T00%3A00%3A00.000Z&to=2026-11-30T23%3A59%3A59.000Z",
    );
    const events = within(funnel).getByRole("link", { name: /13,000/ });
    expect(events.getAttribute("href")).toContain("range=custom");
    expect(events.getAttribute("title")).toBe("Events for November 1 are kept until December 9");
  });

  it("draws matched events by level as bars that add up", async () => {
    show(report());
    const severity = await screen.findByRole("region", { name: "Detections by severity" });
    const bars = [...severity.querySelectorAll<HTMLElement>("[data-level]")];
    expect(bars.map((b) => b.dataset.level)).toEqual([
      "critical",
      "high",
      "medium",
      "low",
      "informational",
    ]);
    const sum = bars.reduce((n, b) => n + Number(b.dataset.value), 0);
    expect(sum).toBe(1284);
    expect(within(severity).getByText("Many failed sign-ins from one address")).toBeTruthy();
  });

  it("lists the sessions with no name and opens AI usage Activity on the session's day", async () => {
    show(report());
    const ai = await screen.findByRole("region", { name: "AI usage" });
    const table = within(ai).getByRole("table", { name: "Highest-scoring sessions" });
    const [row] = within(table).getAllByRole("row").slice(1);
    const cells = within(row!)
      .getAllByRole("cell")
      .map((c) => c.textContent);
    expect(cells).toEqual([
      "DeepSeek",
      "Activity by hour",
      "Not approved (4), First seen (2), After hours (1)",
      "7",
      "Nov 14",
      "1",
    ]);
    expect(table.textContent).not.toMatch(/alice|bob|@example/);
    const day = within(row!).getByRole("link", { name: "Nov 14" });
    expect(day.getAttribute("href")).toBe(
      "/ai#time=custom&from=2026-11-14T00%3A00%3A00.000Z&to=2026-11-14T23%3A59%3A59.000Z",
    );
    fireEvent.click(day);
    expect(window.location.pathname).toBe("/ai");
  });

  it("says when a day is no longer kept, in place of the link", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-23T12:00:00Z"));
    show(report());
    const ai = await screen.findByRole("region", { name: "AI usage" });
    const table = within(ai).getByRole("table", { name: "Highest-scoring sessions" });
    expect(within(table).queryByRole("link")).toBeNull();
    expect(within(table).getByText("Nov 14").getAttribute("title")).toBe(
      "Events for November 14 were kept until December 22",
    );
    // The month's first day is gone too: no link to Logs, and the page says until when.
    const funnel = card("From events to open alerts");
    expect(within(funnel).queryByRole("link", { name: /13,000/ })).toBeNull();
    expect(
      within(funnel).getByText("Events for November 1 were kept until December 9"),
    ).toBeTruthy();
    // Alerts outlive retention: Handling stays a link.
    expect(within(funnel).getByRole("link", { name: /37/ })).toBeTruthy();
  });

  it("hides Open AI usage and says until when once the month's first day is gone (review round 3)", async () => {
    show(report());
    let ai = await screen.findByRole("region", { name: "AI usage" });
    expect(within(ai).getByRole("button", { name: "Open AI usage" })).toBeTruthy();
    cleanup();
    // November 1 (UTC) is kept until December 9: on December 10 it is gone.
    vi.setSystemTime(new Date("2026-12-10T00:30:00Z"));
    show(report());
    ai = await screen.findByRole("region", { name: "AI usage" });
    expect(within(ai).queryByRole("button", { name: "Open AI usage" })).toBeNull();
    expect(within(ai).getByText("Events for November 1 were kept until December 9")).toBeTruthy();
  });

  it('says "at least" where a count is a floor', async () => {
    const r = report();
    r.figures.detections.capped = ["Port scan"];
    r.figures.ai.panels_cut = true;
    show(r);
    const funnel = await screen.findByRole("region", { name: "From events to open alerts" });
    expect(within(funnel).getByText("at least 1,284")).toBeTruthy();
    expect(within(card("AI usage")).getByText("at least 86")).toBeTruthy();
  });

  it("shows only the sentences in every empty state", async () => {
    const r = report();
    r.figures.detections = { ...r.figures.detections, events: 0, by_top_level: zeros, busiest: [] };
    r.figures.ai = { ...r.figures.ai, people: 0, services: [], sessions: [] };
    for (const s of Object.values(r.figures.ai.approval)) s.services = 0;
    r.figures.health.months = r.figures.health.months.map((m) => ({ ...m, silences: [] }));
    r.text.sections[1]!.sentences = ["No detection rule matched an event in November."];
    r.text.sections[2]!.sentences = ["No AI use was seen in November."];
    r.text.sections[3]!.sentences = ["None of the checks on this list found anything in November."];
    r.text.sections[3]!.notes = ["Alerts open longer than allowed"];
    show(r);
    const severity = await screen.findByRole("region", { name: "Detections by severity" });
    expect(severity.querySelector("[data-level]")).toBeNull();
    expect(
      within(severity).getByText("No detection rule matched an event in November."),
    ).toBeTruthy();
    const ai = card("AI usage");
    expect(within(ai).queryByRole("table")).toBeNull();
    expect(within(ai).queryByRole("img", { name: /AI use per day/ })).toBeNull();
    expect(within(ai).getByText("No AI use was seen in November.")).toBeTruthy();
    const risks = card("Top risks");
    expect(within(risks).getByText("Alerts open longer than allowed")).toBeTruthy();
  });

  it("shows the header notices and nothing else when the author read no AI source", async () => {
    const r = report();
    r.figures.ai.sources = [];
    r.text.sections[2]!.sentences = ["Needs a source that shows AI use"];
    r.text.header = ["At least one source was removed during November and is not counted."];
    show(r);
    await screen.findByText("Needs a source that shows AI use");
    expect(within(card("AI usage")).queryByRole("link")).toBeNull();
    expect(screen.getByRole("note")).toHaveTextContent("At least one source was removed");
  });

  it("shows Page not found to a reader who may not read every source (404)", async () => {
    show({ detail: "Not found", code: "not_found" }, 404);
    await screen.findByRole("heading", { level: 1, name: "Page not found" });
    expect(screen.getByTitle(`/reports/${ID}`)).toBeTruthy();
  });

  it("keeps sentences as text, never markup", async () => {
    const r = report();
    r.text.sections[4]!.sentences = ["The <b>x</b> source sent nothing in November."];
    show(r);
    expect(await screen.findByText("The <b>x</b> source sent nothing in November.")).toBeTruthy();
    expect(document.querySelector("b")).toBeNull();
  });
});

describe("the report document after the UI gate (PR 879)", () => {
  it("lists identical sessions once, with how many there are", async () => {
    const r = report();
    const one = r.figures.ai.sessions[0]!;
    r.figures.ai.sessions = [one, { ...one }, { ...one }, { ...one, day: "2026-11-15" }];
    show(r);
    const ai = await screen.findByRole("region", { name: "AI usage" });
    const table = within(ai).getByRole("table", { name: "Highest-scoring sessions" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows.map((row) => within(row).getAllByRole("cell").at(-1)?.textContent)).toEqual([
      "3",
      "1",
    ]);
  });

  it("says a not-compared line once, not under every number", async () => {
    const r = report();
    const why = "No comparison yet: no report was made for October.";
    r.text.sections[0]!.sentences.push(why);
    r.text.sections[0]!.changes = { events: why, matched: why, alerts: why, still_open: why };
    show(r);
    const funnel = await screen.findByRole("region", { name: "From events to open alerts" });
    expect(within(funnel).getAllByText(why).length).toBe(1);
  });

  it("lists each top risk as one finding", async () => {
    const r = report();
    r.text.sections[3]!.sentences = ["A. B. C.", "1 AI service marked Not approved."];
    show(r);
    const risks = await screen.findByRole("region", { name: "Top risks" });
    expect(
      within(risks)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["A. B. C.", "1 AI service marked Not approved."]);
  });

  it("leaves sending normally to the server's small as-of note, never a headline of its own (owner, 2026-12-09)", async () => {
    show(report());
    const sources = await screen.findByRole("region", { name: "Sources" });
    expect(within(sources).queryByText(/Sending normally is as of/)).toBeNull();
  });

  it("says each source's silences, a source not judged, a silence that could not be judged (review round 2), and quiet normal for some days", async () => {
    const r = report();
    const plain = { sent_nothing: false, added_in_month: false, quiet_is_normal: false };
    r.figures.health.months.push(
      // Quiet is expected for this source: never judged for gaps (ADR-0058 numbers row 13).
      {
        ...plain,
        source_id: "dns",
        events: 50,
        silences: [],
        hours_with_events: null,
        quiet_is_normal: true,
      },
      // Too few hours around its silence to judge it: the plain fact.
      {
        ...plain,
        source_id: "mail",
        events: 12,
        silences: [
          { start: "2026-11-01T00:00:00Z", end: "2026-11-30T21:00:00Z", hours: 717, judged: false },
        ],
        hours_with_events: 3,
      },
      // Quiet is normal for up to 3 days (D260): shorter silences are not judged.
      {
        ...plain,
        source_id: "otel",
        events: 40,
        silences: [],
        hours_with_events: null,
        quiet_ok_days: 3,
      },
      {
        ...plain,
        source_id: "proxy",
        events: 600,
        silences: [
          { start: "2026-11-10T00:00:00Z", end: "2026-11-14T00:00:00Z", hours: 96, judged: true },
        ],
        hours_with_events: null,
        quiet_ok_days: 3,
      },
      // No event in the month and nothing to judge on: the ADR's "sent nothing".
      {
        ...plain,
        source_id: "vpn",
        events: 0,
        silences: [
          { start: "2026-11-01T00:00:00Z", end: "2026-12-01T00:00:00Z", hours: 720, judged: false },
        ],
        hours_with_events: 0,
        sent_nothing: true,
      },
      // Quiet is normal for 3 days and a longer silence that could not be judged: both said.
      {
        ...plain,
        source_id: "web",
        events: 5,
        silences: [
          { start: "2026-11-01T00:00:00Z", end: "2026-11-30T19:00:00Z", hours: 715, judged: false },
        ],
        hours_with_events: 5,
        quiet_ok_days: 3,
      },
    );
    show(r);
    const sources = await screen.findByRole("region", { name: "Sources" });
    const table = within(sources).getByRole("table", { name: "Sources in the month" });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((c) => c.textContent),
    ).toEqual(["Source", "Events in the month", "Silences"]);
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows.map((row) => within(row).getAllByRole("cell")[2]?.textContent)).toEqual([
      "26 hours",
      "None",
      "Not judged for gaps",
      "Sent events in only 3 hours of November",
      "Quiet up to 3 days is normal",
      "96 hours; quiet up to 3 days is normal",
      "Sent nothing in November",
      "Sent events in only 5 hours of November; quiet up to 3 days is normal",
    ]);
  });

  it("gives each busy service its devices beside its people", async () => {
    show(report());
    const ai = await screen.findByRole("region", { name: "AI usage" });
    const table = within(ai).getByRole("table", { name: "Busiest services" });
    const head = within(table)
      .getAllByRole("columnheader")
      .map((c) => c.textContent);
    expect(head).toEqual(["Service", "Status", "Events", "People matched", "Devices"]);
    expect(within(ai).getAllByRole("img")[0]?.getAttribute("aria-label")).toContain(
      "A device with no matched person still counts under Devices.",
    );
  });

  it("draws Flagged as dots on the days with flags, not as a line", async () => {
    show(report());
    const ai = await screen.findByRole("region", { name: "AI usage" });
    const chart = within(ai).getByRole("img", { name: /AI use per day/ });
    expect(chart.textContent).not.toContain("Flagged");
    // Inside the chart, on the points of the days with flags.
    const dots = [...chart.querySelectorAll<HTMLElement>("[data-mark='flagged']")];
    expect(dots.map((d) => days[Number(d.dataset.point)]?.day)).toEqual(
      days.filter((d) => d.flagged > 0).map((d) => d.day),
    );
  });
});

describe("until when a day is kept (ADR-0058 row 3, review round 1)", () => {
  const at = (zone: string, now: string, day = "2026-11-01") => {
    vi.setSystemTime(new Date(now));
    return keptUntil({ ...report(), timezone: zone, keep_days: 38 }, day);
  };

  it("counts from the UTC day that holds the local day's start, east of UTC", () => {
    // Berlin's November 1 starts on UTC October 31, which retention deletes first.
    expect(at("Europe/Berlin", "2026-12-08T23:30:00Z")).toEqual({
      until: "2026-12-08",
      gone: false,
    });
    // 00:30 UTC on December 9 (01:30 in Berlin): UTC October 31 is gone.
    expect(at("Europe/Berlin", "2026-12-09T00:30:00Z")).toEqual({
      until: "2026-12-08",
      gone: true,
    });
  });

  it("judges by today's UTC date, west of UTC", () => {
    // Los Angeles' November 1 starts on UTC November 1.
    expect(at("America/Los_Angeles", "2026-12-09T23:30:00Z")).toEqual({
      until: "2026-12-09",
      gone: false,
    });
    // 01:00 UTC on December 10 is still December 9 in Los Angeles, but the UTC day is gone.
    expect(at("America/Los_Angeles", "2026-12-10T01:00:00Z")).toEqual({
      until: "2026-12-09",
      gone: true,
    });
  });

  it('says "at least" in the busiest services table when the panels were cut', async () => {
    const r = report();
    r.figures.ai.panels_cut = true;
    show(r);
    const ai = await screen.findByRole("region", { name: "AI usage" });
    const table = within(ai).getByRole("table", { name: "Busiest services" });
    const [row] = within(table).getAllByRole("row").slice(1);
    const cells = within(row!)
      .getAllByRole("cell")
      .map((c) => c.textContent);
    expect(cells.slice(2)).toEqual(["at least 900", "at least 60", "at least 61"]);
  });
});
