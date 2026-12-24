import { describe, expect, it } from "vitest";
import { AREAS, areaOf } from "@/lib/nav";

describe("Pages (ADR-0052 section 3.2)", () => {
  it("is one page per rail entry, with a page's tabs in its header", () => {
    expect(AREAS.map((a) => a.label)).toEqual([
      "Dashboard",
      "Alerts",
      "Live",
      "Logs",
      "Ask AI",
      "People & devices",
      "Microsoft 365",
      "AI usage",
      "Health",
      "Reports",
    ]);
    const tabs = AREAS.flatMap((a) => a.tabs.map((t) => t.label));
    expect(tabs).toContain("Collectors"); // log collectors, apart from the AI agents
    expect(tabs).not.toContain("Endpoint agents");
    // Saved searches is a tab of Logs, not a page of the rail.
    expect(areaOf("saved", "")?.area.id).toBe("logs");
    expect(areaOf("logs", "")?.tab.label).toBe("Search");
    // Microsoft 365 is its own area again (owner, 2026-11-18).
    expect(areaOf("m365", "mail")?.area.id).toBe("m365");
    expect(areaOf("m365", "mail")?.tab.label).toBe("Mail");
    expect(areaOf("investigate", "")?.area.label).toBe("People & devices");
    // Detect folds into Alerts.
    expect(areaOf("rules", "")?.area.id).toBe("alerts");
    expect(areaOf("schedules", "")?.area.id).toBe("alerts");
    // Agents is merged into AI usage (ADR-0054): two tabs, Activity and Inventory.
    // A stored report is a page of Reports (ADR-0058 row 17).
    expect(areaOf("report", "r-oct")?.area.id).toBe("reports");
    expect(areaOf("reports", "")?.area.id).toBe("reports");
    expect(AREAS.find((a) => a.id === "ai")?.tabs.map((t) => t.label)).toEqual([
      "Activity",
      "Inventory",
    ]);
  });
});

describe("/ai/watch (owner, 2026-10-31)", () => {
  it("opens Settings > AI watch and catalog, where AI Watch is set up", async () => {
    const { canonical, pageFromPath } = await import("@/lib/route");
    expect(pageFromPath("/ai/watch")).toBe("aisettings");
    window.history.replaceState(null, "", "/ai/watch");
    expect(canonical()).toBe("/ai-settings");
    window.history.replaceState(null, "", "/");
  });
});
