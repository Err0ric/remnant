import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { LiveList } from "@/features/live/LiveList";
import { foldRepeats } from "@/features/live/repeats";
import type { ListedEvent } from "@/features/live/useLiveList";
import { api, type LiveRows } from "@/lib/api";
import { T0, at, pinClock, play } from "./flowFixtures";

const COLUMNS = [
  "time", "severity_id", "source_id", "device_hostname", "actor_user_name", "src_endpoint_ip",
  "message", "event_id",
]; // prettier-ignore
const NONE: ReadonlySet<string> = new Set();
let id = 0;
interface Line {
  kind?: string;
  outcome?: string | null;
  severity?: number;
  host?: string;
  user?: string | null;
  ip?: string | null;
}
function line(s: number, message: string, more: Line = {}): ListedEvent {
  const { kind = "Process activity", outcome = null, severity = 1, host = "db-01" } = more;
  const { user = "root", ip = null } = more;
  const key = `e${id++}`;
  const row = [at(s), severity, "linux", host, user, ip, message, key];
  return { id: key, t: T0 + s * 1000, of: 1, kind, outcome, row };
}
const sudo = (cmd: string) => `root : PWD=/ ; USER=root ; COMMAND=/usr/sbin/${cmd}`;
const often = (message: string, n: number, more: Line = {}, from = 30) =>
  Array.from({ length: n }, (_, i) => line(from - i * 5, message.replace("%", String(i)), more));
const newest = (events: ListedEvent[]) => [...events].sort((a, b) => b.t - a.t);
const fold = (events: ListedEvent[], was = NONE) => foldRepeats(COLUMNS, newest(events), was);

describe("what repeats on Live", () => {
  it("is told by host, with every line and its count", () => {
    const other = line(29, sudo("passwd svc-backup"));
    const { repeats, rows } = fold([
      ...often(sudo("pcs status"), 7),
      ...often(sudo("crm_node --id %"), 5), // the same but for its number
      other,
    ]);
    expect(rows).toEqual([other]); // a rare command keeps its row
    expect(repeats).toHaveLength(1);
    expect(repeats[0]).toMatchObject({ host: "db-01", users: ["root"], n: 12 });
    expect(repeats[0]!.lines.map((l) => [l.label, l.n])).toEqual([["pcs", 7], ["crm_node", 5]]); // prettier-ignore
  });

  it.each([
    ["a failure", { outcome: "failed" }],
    ["a denied connection", { kind: "Network activity", outcome: "denied" }],
    ["anything above Info", { severity: 2 }],
    ["a High event", { severity: 4 }],
    ["a sign-in, also one that worked", { kind: "Authentication", outcome: "succeeded" }],
    ["a line no template tells apart", { kind: "Other" }],
  ])("is never %s", (_, more) => {
    const events = often("the same line", 12, more);
    expect(fold(events)).toMatchObject({ repeats: [], rows: { length: 12 } });
  });

  it("is told apart by host, by user, and by who asked", () => {
    const events = [
      ...often("x", 3), ...often("x", 3, { host: "db-02" }), ...often("x", 3, { user: "ana" }),
      ...often("www.example.org", 3, { kind: "DNS activity", user: null, ip: "10.0.0.1" }),
      ...often("www.example.org", 3, { kind: "DNS activity", user: null, ip: "10.0.0.2" }),
    ]; // prettier-ignore
    expect(fold(events).repeats).toEqual([]);
  });

  it("stays folded while it comes less often, and has its rows again once it stopped", () => {
    const first = fold(often("x", 5));
    const slower = [line(80, "x"), line(80, "newer")];
    expect(fold(slower).repeats).toEqual([]);
    expect(fold(slower, first.shapes).repeats[0]).toMatchObject({ n: 1 });
    const stopped = [...often("x", 5), line(200, "newer")];
    expect(fold(stopped, first.shapes)).toMatchObject({ repeats: [], rows: { length: 6 } });
  });

  it("counts the last minute, and leaves out every older row of the same", () => {
    const { repeats, rows } = fold([...often("x", 6), ...often("x", 6, {}, -40)]);
    expect([repeats[0]!.n, rows.length]).toEqual([6, 0]);
  });
});

describe("the repeats above the list", () => {
  pinClock();
  const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  const events = newest([...often(sudo("pcs status"), 9), line(28, "one of a kind")]);

  async function list(change: Partial<Parameters<typeof LiveList>[0]> = {}, listed = events) {
    vi.spyOn(api, "query").mockReturnValue(new Promise(() => {}));
    vi.spyOn(api, "liveRows").mockResolvedValue({
      columns: COLUMNS, rows: listed.map((e) => e.row), row_count: listed.length, sources: ["linux"],
      placed: listed.map((e) => ({ t: new Date(e.t).toISOString(), of: 1, kind: e.kind, outcome: e.outcome })),
      truncated: false, elapsed_ms: 1, executed_sql: "", drill: "SELECT 1",
    } as LiveRows); // prettier-ignore
    render(
      <QueryClientProvider client={new QueryClient()}>
        <LiveList
          {...{ feed: play([], 30), page: "p1", name: null, moment: 0, onClear: () => {} }}
          filter={{ bad: false, source: null, pick: null }}
          {...change}
        />
      </QueryClientProvider>,
    );
    await wait(300);
  }
  const commands = () => screen.queryAllByText(/COMMAND=/).length;

  it("open to their lines, hold the list still, and give every row back", async () => {
    await list();
    const row = screen.getByText("9 repeats").closest<HTMLElement>("[role=row]")!;
    expect(commands()).toBe(0);
    expect(screen.getByText("one of a kind")).toBeVisible();
    fireEvent.keyDown(row, { key: "Enter" });
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(commands()).toBe(1);
    // A token with nowhere to break must wrap, not widen the list (seen in a browser).
    expect(screen.getByText(/COMMAND=/)).toHaveClass("[overflow-wrap:anywhere]");
    expect(screen.getByText(/COMMAND=/).closest("[role=row]")).toHaveClass("sticky");
    fireEvent.click(row);
    expect(commands()).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "9 routine rows folded. Show" }));
    expect(commands()).toBe(9);
    fireEvent.click(screen.getByRole("button", { name: "Fold routine rows" }));
    expect(commands()).toBe(0);
  });

  it("are one row for every host and kind, with each host's lines in it", async () => {
    const dns = { kind: "DNS activity", host: "ns1", user: null, ip: "10.0.0.1" };
    const all = [
      ...often(sudo("pcs status"), 9), ...often("www.example.org", 6, dns),
      ...often(sudo("crm_node"), 5, { host: "db-02" }), ...often("10.0.0.9 to 10.0.0.8", 5, { ...dns, kind: "Network activity", host: "db-02" }),
      line(28, "one of a kind"),
    ]; // prettier-ignore
    await list({}, newest(all));
    const rows = document.querySelectorAll<HTMLElement>("[data-repeats]");
    expect(rows).toHaveLength(1);
    // Hosts by name, not by count: the row must not change places in itself every second.
    expect(rows[0]).toHaveTextContent("25 repeats: db-01 9, db-02 10, ns1 6");
    for (const said of ["3 kinds", "3 hosts"])
      expect(within(rows[0]!).getByText(said)).toBeVisible();
    expect(rows[0]!.nextElementSibling).toHaveTextContent("one of a kind");
    fireEvent.click(rows[0]!);
    const lists = screen.getAllByRole("list", { name: /^What repeats on/ });
    expect(lists.map((l) => l.getAttribute("aria-label")!.slice(16))).toEqual([
      "db-01, Process activity",
      "db-02, Network activity",
      "db-02, Process activity",
      "ns1, DNS activity",
    ]);
  });

  it("are not folded in a list of what was clicked", async () => {
    const pick = { column: "who" as const, values: ["device db-01"], rest: false };
    await list({ filter: { bad: false, source: null, pick }, name: "db-01" });
    expect(commands()).toBe(9);
  });
});
