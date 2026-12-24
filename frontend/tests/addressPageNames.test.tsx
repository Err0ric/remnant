import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NAMES_HIDDEN, NEEDS_VIEW_PEOPLE } from "@/features/alerts/kinds";
import { AddressSections } from "@/features/investigate/AddressSections";
import { EntitySummary } from "@/features/investigate/EntitySummary";

afterEach(() => vi.restoreAllMocks());

const ACTIVITY = {
  outcome: "succeeded",
  kind: "Authentication",
  user: null,
  target: "dc01",
  events: 3,
  first: "2026-10-10T10:45:00Z",
  last: "2026-10-10T10:46:00Z",
  example: "An account was successfully logged on.",
  search_sql: "SELECT 1",
};

function summary(hidden: boolean, kind = "ip") {
  return {
    kind,
    value: kind === "ip" ? "10.20.1.6" : "web-01",
    events: 3,
    sign_ins: 3,
    succeeded: 3,
    failed: 0,
    users: 2,
    hosts: 1,
    addresses: 1,
    first_seen: "2026-10-10T10:45:00Z",
    last_seen: "2026-10-10T10:46:00Z",
    sources: ["dc_logons"],
    activities: [hidden ? ACTIVITY : { ...ACTIVITY, user: "bob" }],
    targets: [
      { kind: "host", value: "dc01", events: 3 },
      ...(hidden ? [] : [{ kind: "user", value: "bob", events: 3 }]),
    ],
    search_sql: "SELECT 1",
    geo: null,
    names_hidden: hidden,
  };
}

function dhcp(hidden: boolean) {
  return {
    section: "dhcp",
    title: "DHCP and VPN history",
    library: "paloalto/who_had_ip@1.0.0",
    query: "who_had_ip",
    state: "ok",
    count: 1,
    count_words: "1 lease or tunnel",
    columns: ["kind", "device", "mac", "interface", "person", "first_seen", "last_seen"],
    rows: [
      [
        "VPN tunnel",
        "LAPTOP-D",
        null,
        null,
        hidden ? "Hidden" : "dave",
        "2026-10-10T10:30:00Z",
        "2026-10-10T10:30:00Z",
      ],
    ],
    links: [],
    read: ["gp"],
    needs: [],
    restricted: true,
    found: [{ source_id: "gp", kind: "other" }],
    masked: hidden,
  };
}

/** Answers each request the page makes by its path. */
function mockApi(hidden: boolean, kind = "ip") {
  vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input instanceof Request ? input.url : input);
    const body = url.includes("/api/entities/summary")
      ? summary(hidden, kind)
      : url.includes("/sections/dhcp")
        ? dhcp(hidden)
        : url.includes("/sections/")
          ? { ...dhcp(false), rows: [], count: 0, masked: false }
          : url.includes("/api/inventory/matches")
            ? { matches: {} }
            : {};
    return Promise.resolve(
      new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } }),
    );
  });
}

function wrap(children: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{children}</QueryClientProvider>);
}

const PROPS = {
  start: "2026-10-09T00:00:00Z",
  range: "7d",
  rangeWords: "the last 7 days",
  onSearch: () => {},
};

describe("The address page without View people in AI usage (owner, 2026-12-06)", () => {
  it("shows no user in What it did and Users tried, with the hidden wording", async () => {
    mockApi(true);
    wrap(<EntitySummary kind="ip" value="10.20.1.6" {...PROPS} />);
    const did = await screen.findByRole("list", { name: "Activities" });
    expect(within(did).queryByText(/\bby\b/)).toBeNull();
    expect(screen.queryByText("bob")).toBeNull();
    expect(screen.getByText(NAMES_HIDDEN)).toBeVisible();
    // Users tried keeps its number; the names read "Hidden" with the reason on hover.
    const hidden = screen.getByText("Hidden");
    expect(hidden).toHaveAttribute("title", NEEDS_VIEW_PEOPLE);
    expect(screen.getAllByText("Users tried").length).toBeGreaterThan(1);
  });

  it("names the users as before with the permission", async () => {
    mockApi(false);
    wrap(<EntitySummary kind="ip" value="10.20.1.6" {...PROPS} />);
    await screen.findByRole("list", { name: "Activities" });
    expect(screen.getAllByText("bob").length).toBe(2); // by bob, and in Users tried
    expect(screen.queryByText(NAMES_HIDDEN)).toBeNull();
    expect(screen.queryByText("Hidden")).toBeNull();
  });

  it("shows a VPN tunnel's person as Hidden in the DHCP and VPN history", async () => {
    mockApi(true);
    wrap(<AddressSections ip="10.20.1.6" {...PROPS} />);
    const table = await screen.findByRole("table", { name: "DHCP and VPN history" });
    const cell = within(table).getByText("Hidden");
    expect(cell).toHaveAttribute("title", NEEDS_VIEW_PEOPLE);
    expect(within(table).queryByRole("link", { name: "Hidden" })).toBeNull();
    expect(screen.getByText(NAMES_HIDDEN)).toBeVisible();
  });

  it("links the person in the DHCP and VPN history with the permission", async () => {
    mockApi(false);
    wrap(<AddressSections ip="10.20.1.6" {...PROPS} />);
    const table = await screen.findByRole("table", { name: "DHCP and VPN history" });
    expect(within(table).getByText("dave")).toBeVisible();
    expect(screen.queryByText(NAMES_HIDDEN)).toBeNull();
  });
});

describe("The host page without View people in AI usage (owner, 2026-12-06)", () => {
  it("shows no user in What it did and Users, with the hidden wording", async () => {
    mockApi(true, "host");
    wrap(<EntitySummary kind="host" value="web-01" {...PROPS} />);
    const did = await screen.findByRole("list", { name: "Activities" });
    expect(within(did).queryByText(/\bby\b/)).toBeNull();
    expect(screen.queryByText("bob")).toBeNull();
    expect(screen.getByText(NAMES_HIDDEN)).toBeVisible();
    // Users keeps its number; the names read "Hidden" with the reason on hover.
    expect(screen.getByText("Hidden")).toHaveAttribute("title", NEEDS_VIEW_PEOPLE);
    expect(screen.getAllByText("Users").length).toBeGreaterThan(1);
  });

  it("names the users as before with the permission", async () => {
    mockApi(false, "host");
    wrap(<EntitySummary kind="host" value="web-01" {...PROPS} />);
    await screen.findByRole("list", { name: "Activities" });
    expect(screen.getAllByText("bob").length).toBe(2); // by bob, and in Users
    expect(screen.queryByText(NAMES_HIDDEN)).toBeNull();
    expect(screen.queryByText("Hidden")).toBeNull();
  });
});
