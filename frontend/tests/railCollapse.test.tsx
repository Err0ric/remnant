import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import postcss from "postcss";
import tailwindcss from "tailwindcss";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import config from "../tailwind.config";
import { mockApi } from "./mockApi";

/** D305: the rail collapses to its icons from a button, on every page, remembered here. */
const root = document.documentElement;

async function rail(path: string) {
  window.history.replaceState(null, "", path);
  mockApi("Codename", { mode: "login", signedIn: true, role: "admin" });
  vi.resetModules();
  // As main.tsx does before the first paint.
  (await import("@/lib/rail")).applyStoredRail();
  await (await import("@/lib/branding")).loadBranding();
  const { App } = await import("@/app/App");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<App initialTheme="dark" queryClient={client} />);
  return screen.findByRole("navigation", { name: "Primary" });
}
const button = (name: string) => screen.getByRole("button", { name });

beforeEach(() => window.localStorage.clear());
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  delete root.dataset.rail;
  window.history.replaceState(null, "", "/");
});

describe("Rail: collapsed to its icons (D305)", () => {
  it("opens labeled, collapses, and opens again, saying which it is", async () => {
    await rail("/alerts");
    expect(root).not.toHaveAttribute("data-rail");
    expect(button("Collapse menu")).toHaveAttribute("aria-expanded", "true");
    expect(button("Collapse menu")).toHaveAttribute("aria-controls", "primary-nav");
    await userEvent.click(button("Collapse menu"));
    expect(root).toHaveAttribute("data-rail", "icons");
    expect(button("Expand menu")).toHaveAttribute("aria-expanded", "false");
    // The same button: keyboard focus stays on it.
    expect(button("Expand menu")).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(root).not.toHaveAttribute("data-rail");
    expect(button("Collapse menu")).toBeInTheDocument();
  });

  it("stays collapsed on the next page and after a reload, and every link keeps its name", async () => {
    let nav = await rail("/alerts");
    const names = within(nav)
      .getAllByRole("link")
      .map((a) => a.textContent);
    await userEvent.click(button("Collapse menu"));
    await userEvent.click(within(nav).getByRole("link", { name: "Live" }));
    expect(window.location.pathname).toBe("/live");
    expect(root).toHaveAttribute("data-rail", "icons");
    cleanup();
    delete root.dataset.rail;
    nav = await rail("/alerts");
    expect(root).toHaveAttribute("data-rail", "icons");
    expect(button("Expand menu")).toBeInTheDocument();
    expect(
      within(nav)
        .getAllByRole("link")
        .map((a) => a.textContent),
    ).toEqual(names);
    // Opened again, a reload finds it open.
    await userEvent.click(button("Expand menu"));
    cleanup();
    await rail("/alerts");
    expect(button("Collapse menu")).toBeInTheDocument();
  });

  it("is on every page of the menu and in Settings, and stays as chosen on each", async () => {
    await rail("/alerts");
    await userEvent.click(button("Collapse menu"));
    const { AREAS } = await import("@/lib/nav");
    const { navigate } = await import("@/lib/route");
    for (const page of [...AREAS.map((a) => a.tabs[0]!.page), "sources", "users"] as const) {
      act(() => navigate(page));
      expect(button("Expand menu"), page).toBeInTheDocument();
      expect(root, page).toHaveAttribute("data-rail", "icons");
    }
  });

  it("still collapses when the browser keeps nothing", async () => {
    await rail("/alerts");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    await userEvent.click(button("Collapse menu"));
    expect(root).toHaveAttribute("data-rail", "icons");
  });

  it("leaves with the rail in Live's full screen", async () => {
    await rail("/alerts");
    expect(button("Collapse menu").closest("[data-chrome]")).toHaveAttribute("id", "primary-nav");
  });
});

describe("Rail: the widths its states count at (D305)", () => {
  /** The media queries and selectors a class is written with. */
  async function css(name: string): Promise<string[]> {
    const out = await postcss([
      tailwindcss({ ...config, content: [{ raw: `<i class="${name}">`, extension: "html" }] }),
    ]).process("@tailwind utilities;", { from: undefined });
    const found: string[] = [];
    out.root.walkRules((r) => {
      const at = r.parent?.type === "atrule" ? (r.parent as postcss.AtRule).params : "";
      found.push(`${at} | ${r.selector.replaceAll("\\", "")}`);
    });
    return found;
  }

  it("counts the choice from 1100px only; from 768px the rail is icons whatever is stored", async () => {
    expect(await css("rail-open:w-52")).toEqual([
      '(min-width: 1100px) | :root:not([data-rail="icons"]) .rail-open:w-52',
    ]);
    expect(await css("rail-collapsed:pt-8")).toEqual([
      '(min-width: 1100px) | :root[data-rail="icons"] .rail-collapsed:pt-8',
    ]);
    expect(await css("rail-icons:hidden")).toEqual([
      "(min-width: 768px) and (max-width: 1099.98px) | .rail-icons:hidden",
      '(min-width: 1100px) | :root[data-rail="icons"] .rail-icons:hidden',
    ]);
  });

  it("shows the button only where the choice counts, and hides what the icon rail has no room for", async () => {
    const nav = await rail("/alerts");
    expect(button("Collapse menu")).toHaveClass("hidden", "min-[1100px]:flex");
    expect(within(nav).getByRole("list", { name: "Alerts tabs" })).toHaveClass("rail-icons:hidden");
    const label = within(nav).getByRole("link", { name: "Live" }).querySelector("span");
    expect(label).toHaveClass("rail-icons:sr-only");
  });
});
