import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { describe, expect, it } from "vitest";
import { ResultsCard } from "@/features/search/ResultsCard";

const base = {
  columns: ["time", "message", "device_hostname"],
  truncated: false,
  elapsed_ms: 1,
  executed_sql: "SELECT time, message, device_hostname FROM events",
  sources: ["linux_auth"],
};
const withRows = {
  ...base,
  rows: [["2026-11-19T10:00:00+00:00", "sshd failed", "bastion"]],
  row_count: 1,
};
const noRows = { ...base, rows: [], row_count: 0 };

function wrap(node: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>;
}

describe("Results card controls (review of 698)", () => {
  it("closes the column chooser when the next result has no rows", async () => {
    const view = render(wrap(<ResultsCard result={withRows} pending={false} runKey="a" />));
    await userEvent.click(screen.getByRole("button", { name: "Columns" }));
    expect(screen.getByRole("group", { name: "Columns" })).toBeVisible();
    view.rerender(wrap(<ResultsCard result={noRows} pending={false} runKey="b" />));
    expect(screen.queryByRole("group", { name: "Columns" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Columns" })).toBeNull();
  });
});
