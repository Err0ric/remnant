import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NAMES_HIDDEN, NEEDS_VIEW_PEOPLE } from "@/features/alerts/kinds";
import { AddressHolders } from "@/features/search/AddressHolders";

afterEach(() => vi.restoreAllMocks());

function renderWith(body: unknown) {
  const spy = vi
    .spyOn(globalThis, "fetch")
    .mockResolvedValue(
      new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } }),
    );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <AddressHolders ip="10.20.1.6" at="2026-10-10T11:00:00Z" />
    </QueryClientProvider>,
  );
  return { spy, view };
}

describe("AddressHolders (ADR-0029)", () => {
  it("says who had the address and how each was matched, assumed ends labelled", async () => {
    const { spy } = renderWith({
      ip: "10.20.1.6",
      at: "2026-10-10T11:00:00Z",
      max_age_hours: 24,
      holders: [],
      masked: false,
      spans: [
        {
          kind: "dhcp",
          start: "2026-10-10T08:55:00Z",
          end: "2026-10-11T08:55:00Z",
          capped: true,
          person: null,
          machine: "WS-0042",
          mac: "00:00:5e:00:53:0a",
          source: "fw",
        },
        {
          kind: "signin",
          start: "2026-10-10T09:02:00Z",
          end: null,
          capped: false,
          person: "bob@example.com",
          machine: "WS-0042",
          mac: null,
          source: "m365",
        },
        {
          kind: "logon",
          start: "2026-10-10T08:40:00Z",
          end: "2026-10-10T20:40:00Z",
          capped: true,
          person: "alice",
          machine: "WS-0043",
          mac: null,
          source: "dc",
        },
        {
          kind: "vpn",
          start: "2026-10-10T08:30:00Z",
          end: "2026-10-11T08:30:00Z",
          capped: true,
          person: "carol",
          machine: "LAPTOP-C",
          mac: null,
          source: "gp",
        },
      ],
    });
    // A lease's end is its end; a person's hold ends at a sign-out (logon, VPN, User-ID).
    expect(
      await screen.findByText(
        /^DHCP lease .*: WS-0042 \(MAC 00:00:5e:00:53:0a\) \(no end seen, assumed until/,
      ),
    ).toBeVisible();
    expect(
      screen.getByText(/^Logon .*: alice on WS-0043 \(no sign-out seen, assumed until/),
    ).toBeVisible();
    expect(
      screen.getByText(
        /^GlobalProtect login .*: carol on LAPTOP-C \(no sign-out seen, assumed until/,
      ),
    ).toBeVisible();
    expect(screen.getByText(/^Company sign-in .*: bob@example.com on WS-0042$/)).toBeVisible();
    expect(screen.queryByText("Hidden")).toBeNull();
    expect(screen.queryByText(NAMES_HIDDEN)).toBeNull();
    expect(String(spy.mock.calls[0]?.[0])).toContain(
      "/api/addresses/10.20.1.6?at=2026-10-10T11%3A00%3A00Z",
    );
  });

  it("says Hidden where a masked span names no one, with the notice (G6)", async () => {
    const span = { end: null, capped: false, person: null, mac: null, source: "dc" };
    const { view } = renderWith({
      ip: "10.20.1.6",
      at: "2026-10-10T11:00:00Z",
      max_age_hours: 24,
      holders: [{ kind: "host", name: "WS-0042", last_seen: "2026-10-10T10:45:00Z", events: 1 }],
      spans: [
        { ...span, kind: "logon", start: "2026-10-10T10:45:00Z", machine: "WS-0042" },
        { ...span, kind: "userid", start: "2026-10-10T10:30:00Z", machine: null },
      ],
      masked: true,
    });
    expect(await screen.findByText(/^Logon .*: WS-0042$/)).toBeVisible();
    expect(screen.getByText(/^User-ID /).textContent).toMatch(/^User-ID .*: Hidden$/);
    expect(screen.getByText("Hidden")).toHaveAttribute("title", NEEDS_VIEW_PEOPLE);
    expect(screen.getByText(NAMES_HIDDEN)).toBeVisible();
    expect(view.container.textContent).not.toMatch(/null|undefined/);
  });

  it("shows nothing when nobody is known", async () => {
    const { view, spy } = renderWith({
      ip: "10.20.1.6",
      at: "x",
      max_age_hours: 24,
      holders: [],
      spans: [],
    });
    await vi.waitFor(() => expect(spy).toHaveBeenCalled());
    expect(view.container.textContent).toBe("");
  });
});

describe("Who had this address at a time, on the address page (ADR-0048 B8)", () => {
  async function card(body: Record<string, unknown>, since: string | null) {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({ ip: "10.20.1.6", at: "x", max_age_hours: 24, holders: [], ...body }),
        { headers: { "Content-Type": "application/json" } },
      ),
    );
    const { AddressAt } = await import("@/features/investigate/AddressAt");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <AddressAt ip="10.20.1.6" at="2026-10-10T11:00:00+00:00" since={since} />
      </QueryClientProvider>,
    );
  }

  it("is a card titled with the time, UTC in its (i), that says when nothing is known", async () => {
    await card({ spans: [] }, null);
    const region = screen.getByRole("region", { name: "Who had this address at Oct 10, 11:00 AM" });
    expect(
      await screen.findByText(
        "Nothing in the sources you may read says who had this address at that time.",
      ),
    ).toBeVisible();
    expect(
      within(region).getByRole("img", { name: /^How this is counted: At 2026-10-10 11:00 UTC:/ }),
    ).toBeInTheDocument();
  });

  it("lists everyone who held it in the hour, one line each, in the label's words", async () => {
    const span = {
      kind: "userid",
      start: "2026-10-10T10:20:00+00:00",
      end: "2026-10-10T22:20:00+00:00",
      capped: true,
      person: "corp\\dave",
      machine: null,
      mac: null,
      source: "fw01_userid",
    };
    await card(
      {
        masked: false,
        spans: [
          span,
          { ...span, kind: "vpn", capped: false, person: "corp\\carol", machine: "LAPTOP-C" },
        ],
      },
      "2026-10-10T10:10:00+00:00",
    );
    const region = screen.getByRole("region", {
      name: "Who had this address at Oct 10, 10:10 AM to 11:00 AM",
    });
    expect(
      within(region).getByRole("img", {
        name: /^How this is counted: At 2026-10-10 10:10 to 11:00 UTC:/,
      }),
    ).toBeInTheDocument();
    await within(region).findByRole("link", { name: "corp\\dave" });
    expect([...region.querySelectorAll("p")].map((p) => p.textContent)).toEqual([
      "corp\\dave, by User-ID at Oct 10, 10:20 AM (fw01_userid), no sign-out seen, assumed " +
        "until Oct 10, 10:20 PM",
      "corp\\carol on LAPTOP-C, by GlobalProtect login at Oct 10, 10:20 AM (fw01_userid)",
    ]);
    for (const name of ["corp\\carol", "LAPTOP-C"])
      expect(within(region).getByRole("link", { name })).toHaveClass("font-mono");
  });

  it("hides names without View people in AI usage, and says why", async () => {
    await card(
      {
        masked: true,
        spans: [
          {
            kind: "userid",
            start: "2026-10-10T10:20:00+00:00",
            end: null,
            capped: false,
            person: null,
            machine: null,
            mac: null,
            source: "fw01_userid",
          },
        ],
      },
      null,
    );
    const hidden = await screen.findByText("Hidden");
    expect(hidden).toHaveAttribute("title", NEEDS_VIEW_PEOPLE);
    expect(screen.getByText(NAMES_HIDDEN)).toBeVisible();
  });
});
