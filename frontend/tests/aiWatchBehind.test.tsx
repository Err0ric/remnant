import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { AiWatchBehind } from "@/features/health/AiWatchBehind";

const now = "2026-12-01T12:00:00Z";

it("says how far AI Watch has read, and that it is catching up", () => {
  render(
    <AiWatchBehind
      now={now}
      info={{ behind: true, checked_to: "2026-11-01T12:00:00Z", skipped: [] }}
    />,
  );
  expect(screen.getByText("AI Watch is 30 days behind.")).toBeVisible();
  expect(screen.queryByText(/left out/)).toBeNull();
});

it("says what it left out, also once it has caught up", () => {
  const skipped = [
    { start: "2026-11-30T08:00:00Z", end: "2026-11-30T08:01:00Z" },
    { start: "2026-11-30T09:00:00Z", end: "2026-11-30T09:01:00Z" },
  ];
  render(<AiWatchBehind now={now} info={{ behind: false, checked_to: now, skipped }} />);
  expect(screen.getByText(/AI Watch left out 2 min of events/)).toBeVisible();
  expect(screen.queryByText(/behind/)).toBeNull();
});
