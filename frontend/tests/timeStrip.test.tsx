import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { TimeStrip } from "@/features/live/TimeStrip";
import type { LiveSummary } from "@/lib/api";
import { at } from "./flowFixtures";

/** The strip read `s` seconds after the first time; the spike is one moment in both. */
const read = (s: number): LiveSummary => ({
  start: at(s - 1800),
  end: at(s),
  bar_s: 10,
  bars: Array.from({ length: 180 }, (_, i) => (i === 60 - s / 10 ? [900, 40] : [10, 0])),
  active: 0,
  names_hidden: false,
  standing_out: [],
  keep_failing: { more: false, rows: [] },
});

it("keeps the chosen moment when the strip is read again, and plays it from its start", () => {
  const onPlay = vi.fn();
  const strip = (s: number) => (
    <TimeStrip
      summary={read(s)}
      badOnly={false}
      playhead={Date.parse(at(s))}
      alerts={[]}
      onPlay={onPlay}
    />
  );
  const { rerender } = render(strip(0));
  const slider = screen.getByRole("slider");
  fireEvent.keyDown(slider, { key: "Home" });
  for (let i = 0; i < 60; i++) fireEvent.keyDown(slider, { key: "ArrowRight" });
  expect(slider).toHaveAttribute("aria-valuetext", expect.stringContaining("900 events"));
  rerender(strip(20));
  expect(slider).toHaveAttribute("aria-valuetext", expect.stringContaining("900 events"));
  fireEvent.keyDown(slider, { key: "Enter" });
  expect(onPlay).toHaveBeenCalledWith(Date.parse(at(-1200)));
});
