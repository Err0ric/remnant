import { QueryClient } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi } from "./mockApi";
import { intuneScript, registryText } from "@/features/settings/browserPolicy";

afterEach(() => vi.restoreAllMocks());

const ID = "abcdefghijklmnopabcdefghijklmnop";
const KEY = `HKLM\\SOFTWARE\\Policies\\Google\\Chrome\\3rdparty\\extensions\\${ID}\\policy`;
const SECRET = "rmt_placeholder-token-for-tests";

function token(over: Record<string, unknown> = {}) {
  return {
    token_id: "b1",
    source_id: "web",
    name: "ws-0042",
    prefix: "rmt_ab12",
    created_at: "2026-11-20T10:00:00Z",
    created_by: "u1",
    revoked_at: null,
    last_used_at: "2026-11-23T09:00:00Z",
    devices: 1,
    hosts: ["ws-0042"],
    downloadable: true,
    machines: [{ host: "ws-0042-lab", last_seen: "2026-11-23T09:00:00Z" }],
    last_error: null,
    last_error_at: null,
    ...over,
  };
}

function info(tokens: Record<string, unknown>[]) {
  return {
    extension_id: ID,
    version: "1.0.326.30600",
    update_url: "https://siem.example.com:8443/browser/extension/update.xml",
    crx_sha256: "ab".repeat(32),
    server_url: "https://siem.example.com:8443",
    policies: [
      {
        browser: "Chrome",
        forcelist_key: "HKLM\\SOFTWARE\\Policies\\Google\\Chrome\\ExtensionInstallForcelist",
        forcelist_value: `${ID};https://siem.example.com:8443/browser/extension/update.xml`,
        settings_key: KEY,
        private_mode_value: "IncognitoModeAvailability = 1",
      },
    ],
    sources: ["web"],
    tokens,
  };
}

async function open(role: "admin" | "analyst" | "auditor" = "admin", failRevoke = false) {
  window.history.replaceState(null, "", "/browser-extension");
  const spy = mockApi("Codename", { mode: "login", signedIn: true, role });
  const real = spy.getMockImplementation() as typeof fetch;
  const tokens = [token()];
  const answer = (body: unknown) =>
    new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });
  spy.mockImplementation(async (input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (url.endsWith("/api/browser-extension")) return answer(info(tokens));
    if (url.endsWith("/api/sources/web/otlp-tokens") && method === "POST") {
      const name = (JSON.parse(String(init?.body)) as { name: string }).name;
      const t = token({ token_id: "b2", name, last_used_at: null, machines: [] });
      tokens.unshift(t);
      return answer({ ...t, token: SECRET });
    }
    if (url.endsWith("/api/sources/web/otlp-tokens/b1") && method === "DELETE" && failRevoke) {
      return new Response(
        JSON.stringify({ detail: "Your session has ended", code: "unauthorized" }),
        {
          status: 401,
          headers: { "content-type": "application/json" },
        },
      );
    }
    if (url.endsWith("/api/sources/web/otlp-tokens/b1") && method === "DELETE") {
      tokens[tokens.length - 1] = token({ revoked_at: "2026-11-23T10:00:00Z" });
      return answer(tokens[tokens.length - 1]);
    }
    return real(input, init);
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

describe("Settings > Browser extension (ADR-0056 row 2)", () => {
  it("shows the policy values and each device's last seen", async () => {
    await open();
    const policies = await screen.findByRole("region", { name: "Policy values" });
    expect(within(policies).getByText(ID)).toBeVisible();
    expect(within(policies).getByText("IncognitoModeAvailability = 1")).toBeVisible();
    const devices = screen.getByRole("region", { name: "Device tokens" });
    const row = within(devices).getByText("ws-0042", { selector: "td" }).closest("tr")!;
    expect(row).toHaveTextContent("rmt_ab12…");
    // "from <host>" only where the reporting device differs from the token's own name.
    expect(within(row).getByText("ws-0042-lab", { selector: "span" })).toBeVisible();
    const settings = screen.getByRole("region", { name: "Managed settings" });
    expect(settings).toHaveTextContent("<this device's token>");
  });

  it("shows a new token once, with that device's managed settings to copy", async () => {
    const spy = await open();
    const writes: string[] = [];
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: (s: string) => (writes.push(s), Promise.resolve()) },
    });
    await screen.findByRole("region", { name: "Policy values" });
    await userEvent.type(screen.getByRole("textbox", { name: "Device name" }), "ws-0043");
    await userEvent.click(screen.getByRole("button", { name: "Create device token" }));
    const settings = await screen.findByRole("region", { name: "Managed settings for ws-0043" });
    expect(within(settings).getByRole("status")).toHaveTextContent("shown only this once");
    const json = within(settings).getByRole("heading", { name: "JSON" }).parentElement!;
    await userEvent.click(within(json).getByRole("button", { name: "Copy" }));
    expect(JSON.parse(writes[0]!)).toEqual({
      server_url: "https://siem.example.com:8443",
      token: SECRET,
      device: "ws-0043",
    });
    expect(settings).toHaveTextContent(`token REG_SZ ${SECRET}`); // whitespace collapsed
    // No person given: `user` is left out everywhere (a shared device), never a placeholder.
    expect(settings).not.toHaveTextContent("user");
    const body = spy.mock.calls.find(([u, i]) => String(u).endsWith("/otlp-tokens") && i?.body);
    expect(JSON.parse(String(body?.[1]?.body))).toEqual({ name: "ws-0043" });
    // Done: the token is gone from the page, and the list shows only its prefix.
    await userEvent.click(within(settings).getByRole("button", { name: "Done" }));
    expect(screen.queryByText(new RegExp(SECRET))).toBeNull();
    expect(screen.getByRole("region", { name: "Managed settings" })).toHaveTextContent(
      "<this device's token>",
    );
  });

  it("fills in the person given with a new token", async () => {
    await open();
    await screen.findByRole("region", { name: "Policy values" });
    await userEvent.type(screen.getByRole("textbox", { name: "Device name" }), "ws-0044");
    await userEvent.type(
      screen.getByRole("textbox", { name: "Person (optional)" }),
      "judy@example.com",
    );
    await userEvent.click(screen.getByRole("button", { name: "Create device token" }));
    const settings = await screen.findByRole("region", { name: "Managed settings for ws-0044" });
    expect(settings).toHaveTextContent('"user": "judy@example.com"');
    expect(settings).toHaveTextContent("user REG_SZ judy@example.com");
    expect(settings).not.toHaveTextContent("work account");
  });

  it("says so when a revoke fails and keeps the device listed", async () => {
    await open("admin", true);
    const devices = await screen.findByRole("region", { name: "Device tokens" });
    await userEvent.click(within(devices).getByRole("button", { name: "Revoke ws-0042" }));
    await userEvent.click(within(devices).getByRole("button", { name: "Revoke" }));
    expect(await within(devices).findByRole("alert")).toHaveTextContent("Not revoked");
    expect(within(devices).queryByText(/^Revoked/)).toBeNull();
  });

  it("revokes a device only after a confirmation", async () => {
    const spy = await open();
    const devices = await screen.findByRole("region", { name: "Device tokens" });
    await userEvent.click(within(devices).getByRole("button", { name: "Revoke ws-0042" }));
    expect(within(devices).getByText("ws-0042 stops sending.")).toBeVisible();
    const deletes = () => spy.mock.calls.filter(([, i]) => i?.method === "DELETE");
    expect(deletes()).toHaveLength(0);
    await userEvent.click(within(devices).getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(deletes()).toHaveLength(1));
    expect(String(deletes()[0]![0])).toMatch(/\/api\/sources\/web\/otlp-tokens\/b1$/);
    expect(await within(devices).findByText(/^Revoked/)).toBeVisible();
  });

  it.each(["analyst", "auditor"] as const)("shows a %s nothing and asks for nothing", async (r) => {
    const spy = await open(r);
    await waitFor(() => expect(screen.queryByText("Loading")).toBeNull());
    expect(screen.queryAllByText("Browser extension")).toHaveLength(0); // no page, no nav entry
    expect(spy.mock.calls.some(([u]) => String(u).endsWith("/api/browser-extension"))).toBe(false);
  });

  it("quotes values in the Intune script so a device name never runs", () => {
    const v = {
      server_url: "https://siem.example.com",
      token: "rmt_x",
      user: "",
      device: "ws-0044'; calc",
    };
    const script = intuneScript(v, [KEY]);
    expect(script).toContain("device = 'ws-0044''; calc'");
    expect(script).toContain(`'HKLM:\\SOFTWARE\\Policies\\Google`);
    expect(registryText({ ...v, device: "" }, [KEY])).not.toContain("device");
    // PowerShell also closes a single-quoted string on curly quotes (U+2018 to U+201B).
    const curly = intuneScript({ ...v, device: "x\u2019+$(calc)+\u2019" }, [KEY]);
    expect(curly).toContain("device = 'x\u2019\u2019+$(calc)+\u2019\u2019'");
  });
});
