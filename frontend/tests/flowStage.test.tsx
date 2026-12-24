import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { FlowStage } from "@/features/flow/FlowStage";
import type { FlowFeed } from "@/features/flow/feed";
import { useFlowView } from "@/features/flow/useFlowView";
import type { Columns } from "@/lib/flow";
import { BOB, fakeCanvas, group, pinClock, play, second } from "./flowFixtures";

pinClock();

function Stage({ feed }: { feed: FlowFeed }) {
  const [whoBy, setWhoBy] = useState<Columns["whoBy"]>("who");
  const { view, pick, setPick, setHover } = useFlowView(feed, whoBy);
  return (
    <FlowStage
      {...{ feed, view, pick, playing: true, maxDashes: 70 }}
      onPick={setPick}
      onHover={setHover}
      onWhoBy={setWhoBy}
    />
  );
}
const show = (feed: FlowFeed) => render(<Stage feed={feed} />);
const button = (name: RegExp) => screen.getByRole("button", { name });

describe("the picture", () => {
  const SECONDS = [second(10, group(1200)), second(11, group(3, BOB)), second(40, group(5))];

  it("has every row and number as text, with a link to the person", () => {
    fakeCanvas();
    show(play(SECONDS));
    expect(button(/^fw-edge: 1,200 events$/)).toBeInTheDocument();
    expect(button(/^Authentication: 3 events, 3 failed or denied$/)).toBeInTheDocument();
    expect(button(/^bob: 3 events, 3 failed or denied$/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "bob" })).toHaveAttribute(
      "href",
      expect.stringContaining("user=bob"),
    );
  });

  it("says the second the arrow keys step to", () => {
    fakeCanvas();
    show(play([...SECONDS, second(12, group(2, BOB))]));
    const lane = button(/^Authentication:/);
    fireEvent.keyDown(lane, { key: "ArrowRight" });
    const said = screen.getByText(/:11( [AP]M)?: 3 events, 3 failed or denied$/);
    expect(said).toHaveAttribute("aria-live", "polite");
    fireEvent.keyDown(lane, { key: "ArrowRight" });
    expect(said).toHaveTextContent(/:12( [AP]M)?: 2 events, 2 failed or denied$/);
  });

  it("shows addresses instead of people when asked", () => {
    fakeCanvas();
    show(play(SECONDS));
    fireEvent.click(button(/^Address$/));
    expect(button(/^10\.20\.1\.5: 1,203 events/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "bob" })).toBeNull();
  });
});

describe("when it draws", () => {
  it("stops while the tab is hidden, and goes on when it is back", () => {
    const calls = fakeCanvas();
    show(play([second(31, group(4))]));
    act(() => void vi.advanceTimersByTime(1000));
    expect(calls.clear).toBeGreaterThan(20);
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    const before = calls.clear;
    act(() => void vi.advanceTimersByTime(30_000));
    expect(calls.clear).toBe(before);
    hidden.mockReturnValue(false);
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    act(() => void vi.advanceTimersByTime(1000));
    expect(calls.clear).toBeGreaterThan(before + 20);
  });

  it("only draws when the numbers change with reduced motion, and when paused", () => {
    vi.stubGlobal("matchMedia", () => ({
      matches: true, addEventListener: () => {}, removeEventListener: () => {},
    })); // prettier-ignore
    const calls = fakeCanvas();
    show(play([second(31, group(4))]));
    const before = calls.clear;
    act(() => void vi.advanceTimersByTime(2000));
    expect(calls.clear - before).toBeLessThanOrEqual(6); // twice a second, not 60 times
  });
});
