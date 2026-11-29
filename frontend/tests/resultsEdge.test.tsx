import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ResultsTable } from "@/features/search/ResultsTable";

const RESULT = {
  columns: ["time", "message", "src_endpoint_ip"],
  rows: [["2026-11-14T09:03:13+00:00", "failed", "198.51.100.9"]],
  row_count: 1,
  truncated: false,
  elapsed_ms: 1,
  executed_sql: "SELECT time, message, src_endpoint_ip FROM events",
  sources: ["m365_signin"],
};

/** jsdom has no layout: give the scroller a width and its content a wider one. */
function size(scrollWidth: number, clientWidth: number) {
  vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    return this.dataset.scrollX ? scrollWidth : 0;
  });
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    return this.dataset.scrollX ? clientWidth : 0;
  });
}

describe("A results table wider than its box (owner, 2026-11-19)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("marks the right edge while columns are past it, and not once scrolled to them", () => {
    size(1456, 1190);
    const { container } = render(<ResultsTable result={RESULT} view="parsed" />);
    const scroller = container.querySelector<HTMLElement>("[data-scroll-x]")!;
    expect(container.querySelector("[data-more-columns]")).not.toBeNull();
    // A control in the header scrolls on (UI gate of 694).
    const scrollBy = vi.fn();
    scroller.scrollBy = scrollBy as never;
    fireEvent.click(screen.getByRole("button", { name: "Show more columns" }));
    expect(scrollBy).toHaveBeenCalledWith({ left: 952, behavior: "smooth" });
    scroller.scrollLeft = 266;
    fireEvent.scroll(scroller);
    expect(container.querySelector("[data-more-columns]")).toBeNull();
    expect(screen.queryByRole("button", { name: "Show more columns" })).toBeNull();
  });

  it("follows its box and its rows as they change size (review of 694)", () => {
    let widths = [1000, 1190];
    vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this.dataset.scrollX ? widths[0]! : 0;
    });
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this.dataset.scrollX ? widths[1]! : 0;
    });
    const seen: Element[] = [];
    let changed = () => {};
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(cb: () => void) {
          changed = cb;
        }
        observe(el: Element) {
          seen.push(el);
        }
        disconnect() {}
      },
    );
    const { container } = render(<ResultsTable result={RESULT} view="parsed" />);
    const scroller = container.querySelector<HTMLElement>("[data-scroll-x]")!;
    // The box, and the rows inside it (new rows widen the content, not the box).
    expect(seen).toEqual(
      expect.arrayContaining([scroller, scroller.querySelector("[role=treegrid]")]),
    );
    expect(container.querySelector("[data-more-columns]")).toBeNull();
    widths = [1456, 1190];
    act(() => changed());
    expect(container.querySelector("[data-more-columns]")).not.toBeNull();
    vi.unstubAllGlobals();
  });

  it("shows no mark when every column fits", () => {
    size(1000, 1190);
    const { container } = render(<ResultsTable result={RESULT} view="parsed" />);
    expect(container.querySelector("[data-more-columns]")).toBeNull();
  });
});
