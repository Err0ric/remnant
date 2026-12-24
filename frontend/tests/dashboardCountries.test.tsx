import { QueryClient } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { loadedRegion, mockApi, withM365 } from "./mockApi";

/** Whether approved countries are set is read twice on the Dashboard: by the Overview (every
 * minute, so the strip can say Not set from the first paint) and by the sections answer
 * (every five minutes). Once the sections answer is in, the strip's tile and the Identity
 * card read that one answer, so a change on Enrichment never shows one way in the strip and
 * the other in the card (review of #859). */

const OUTSIDE = "Sign-ins outside approved countries";

async function open(
  overviewSet: boolean,
  sectionsSet: boolean,
  role: "admin" | "analyst" = "admin",
) {
  window.history.replaceState(null, "", "/dashboard");
  const spy = withM365(mockApi("Codename", { mode: "login", signedIn: true, role }));
  const base = spy.getMockImplementation()!;
  spy.mockImplementation(async (input, init) => {
    const url = String(input);
    const res = await base(input, init);
    if (!url.includes("/api/overview") && !url.includes("/api/dashboard/sections")) return res;
    const body = (await res.json()) as Record<string, unknown>;
    if (url.includes("/api/overview")) body.approved_set = overviewSet;
    else {
      body.approved_set = sectionsSet;
      const identity = body.identity as Record<string, unknown> | null;
      if (identity && sectionsSet)
        identity.outside = { value: 2, before: 1, extra: null, drill: null, extra_drill: null };
    }
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  });
  vi.resetModules();
  const { loadBranding } = await import("@/lib/branding");
  await loadBranding();
  const { App } = await import("@/app/App");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<App initialTheme="dark" queryClient={client} />);
}

afterEach(() => vi.restoreAllMocks());

describe("the strip and the Identity card agree on approved countries", () => {
  it.each([
    [false, true],
    [true, false],
  ])("Overview says set=%s, sections answer says set=%s", async (overviewSet, sectionsSet) => {
    await open(overviewSet, sectionsSet);
    const card = (await loadedRegion("Identity")).querySelector(
      `[data-kpi="${OUTSIDE}"]`,
    ) as HTMLElement;
    const tile = screen
      .getByRole("region", { name: "Key numbers" })
      .querySelector(`[data-kpi="${OUTSIDE}"]`) as HTMLElement;
    await vi.waitFor(() => expect(tile.querySelector('[aria-busy="true"]')).toBeNull());
    if (sectionsSet) {
      expect(card).toHaveTextContent(/^Sign-ins outside approved countries.*2/);
      expect(tile).not.toHaveTextContent("Not set");
      expect(tile).toHaveTextContent("2");
    } else {
      // One presentation (owner, 2026-12-06): the same element in both places.
      expect(card.querySelector("[data-kpi-empty]")).toHaveTextContent(/^Set approved countries$/);
      expect(tile.querySelector("[data-kpi-empty]")?.outerHTML).toBe(
        card.querySelector("[data-kpi-empty]")?.outerHTML,
      );
    }
  });

  it("shows an analyst the same plain words on both, with no link or button", async () => {
    await open(false, false, "analyst");
    const card = (await loadedRegion("Identity")).querySelector(
      `[data-kpi="${OUTSIDE}"]`,
    ) as HTMLElement;
    const tile = screen
      .getByRole("region", { name: "Key numbers" })
      .querySelector(`[data-kpi="${OUTSIDE}"]`) as HTMLElement;
    for (const place of [card, tile]) {
      expect(place.querySelector("[data-kpi-empty]")).toHaveTextContent(
        /^Approved countries not set$/,
      );
      expect(within(place).queryByRole("link")).toBeNull();
      expect(within(place).queryByRole("button")).toBeNull();
    }
    expect(tile.querySelector("[data-kpi-empty]")?.outerHTML).toBe(
      card.querySelector("[data-kpi-empty]")?.outerHTML,
    );
  });
});
