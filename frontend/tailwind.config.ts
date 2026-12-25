import type { Config } from "tailwindcss";
import plugin from "tailwindcss/plugin";

// Every color resolves to a CSS variable from src/styles/tokens.css (docs/DESIGN.md section 11).
// Components use these Tailwind names only, never raw hex.
const v = (name: string) => `var(--${name})`;

export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  darkMode: ["selector", '[data-theme="dark"]'],
  theme: {
    colors: {
      transparent: "transparent",
      current: "currentColor",
      white: "#ffffff",
      bg: v("bg"),
      top: v("top"),
      nav: v("nav"),
      surface: v("surface"),
      "surface-head": v("surface-head"),
      "surface-expand": v("surface-expand"),
      inset: v("inset"),
      "empty-fill": v("empty-fill"),
      border: v("border"),
      "border-strong": v("border-strong"),
      "border-control": v("border-control"),
      text: v("text"),
      "text-secondary": v("text-secondary"),
      "text-muted": v("text-muted"),
      "series-neutral": v("series-neutral"),
      "series-ice": v("series-ice"),
      "series-graphite": v("series-graphite"),
      accent: v("accent"),
      "on-accent": v("on-accent"),
      "accent-text": v("accent-text"),
      "accent-subtle": v("accent-subtle"),
      "row-selected": v("row-selected"),
      "warn-tint": v("warn-tint"),
      "focus-ring": v("focus-ring"),
      "focus-ring-top": v("focus-ring-top"),
      "section-bg": v("section-bg"),
      "section-text": v("section-text"),
      "panel-title": v("panel-title"),
      ok: v("ok"),
      warn: v("warn"),
      danger: v("danger"),
      "info-bg": v("info-bg"),
      "info-tx": v("info-tx"),
      "sev-c-solid": v("sev-c-solid"),
      "sev-c-on": v("sev-c-on"),
      "sev-h-solid": v("sev-h-solid"),
      "sev-h-on": v("sev-h-on"),
      "sev-m-dot": v("sev-m-dot"),
      "local-bg": v("local-bg"),
      "local-tx": v("local-tx"),
      "cloud-bg": v("cloud-bg"),
      "cloud-tx": v("cloud-tx"),
    },
    fontFamily: {
      sans: ["Geist", "system-ui", "-apple-system", "Segoe UI", "sans-serif"],
      mono: ['"Geist Mono"', "ui-monospace", "SF Mono", "Menlo", "Consolas", "monospace"],
    },
    // DESIGN.md section 3. Sizes that change with density are variables in tokens.css.
    fontSize: {
      xs: ["12px", { lineHeight: "16px", fontWeight: "500" }],
      data: ["var(--fs-data)", { lineHeight: "18px" }],
      // Same as `data`: the name older components use for small text.
      sm: ["var(--fs-data)", { lineHeight: "18px" }],
      base: ["var(--fs-base)", { lineHeight: "var(--lh-base)" }],
      md: ["var(--fs-md)", { lineHeight: "var(--lh-md)", fontWeight: "600" }],
      lg: ["20px", { lineHeight: "26px", fontWeight: "600" }],
      xl: ["22px", { lineHeight: "28px", fontWeight: "600" }],
      kpi: ["var(--fs-kpi)", { lineHeight: "var(--lh-kpi)", fontWeight: "600" }],
      // Dashboard KPI numbers from 1500px wide.
      "kpi-lg": ["var(--fs-kpi-lg)", { lineHeight: "var(--lh-kpi-lg)", fontWeight: "600" }],
    },
    spacing: {
      0: "0",
      px: "1px",
      0.5: "2px",
      1: "4px",
      1.5: "6px",
      2: "8px",
      2.5: "10px",
      3: "12px",
      3.5: "14px",
      4: "16px",
      5: "20px",
      6: "24px",
      7: "28px",
      8: "32px",
      9: "36px",
      11: "44px",
      10: "40px",
      12: "48px",
      // Larger steps, standard Tailwind values; used for widths and scroll caps.
      24: "96px",
      28: "112px",
      32: "128px",
      36: "144px",
      40: "160px",
      14: "56px",
      48: "192px",
      50: "200px",
      52: "208px", // the rail (DESIGN.md 5)
      55: "220px",
      56: "224px",
      60: "240px",
      64: "256px",
      80: "320px",
      96: "384px",
    },
    borderRadius: {
      none: "0",
      badge: "var(--radius-badge)",
      DEFAULT: "var(--radius)",
      card: "var(--radius-card)",
      chip: "12px",
      full: "9999px",
    },
    extend: {
      height: {
        row: "var(--row-h)",
        "row-rail": "var(--rail-row-h)",
        "row-rail-tab": "var(--rail-tab-h)",
      },
      transitionDuration: { DEFAULT: "120ms" },
      transitionTimingFunction: { DEFAULT: "ease-out" },
    },
  },
  plugins: [
    // The rail's states (DESIGN.md 5, D305). `data-rail="icons"` is the viewer's choice to
    // collapse it (lib/rail.ts), which only counts from 1100px up.
    plugin(({ addVariant }) => {
      const wide = "@media (min-width: 1100px)";
      const chosen = `${wide} { :root[data-rail="icons"] & }`;
      addVariant("rail-open", `${wide} { :root:not([data-rail="icons"]) & }`);
      addVariant("rail-collapsed", chosen);
      addVariant("rail-icons", ["@media (min-width: 768px) and (max-width: 1099.98px)", chosen]);
    }),
  ],
} satisfies Config;
