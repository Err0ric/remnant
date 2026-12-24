import { describe, expect, it } from "vitest";
import { finding, listNote } from "@/features/investigate/EntitySummary";
import type { EntitySummary } from "@/lib/api";

const s = {
  kind: "ip",
  events: 293,
  sign_ins: 293,
  failed: 293,
  succeeded: 0,
  users: 12,
  hosts: 11,
  sources: ["a"],
  targets: [],
} as unknown as EntitySummary;

describe("Users and Hosts cards on host and address pages", () => {
  it("say the card's number from the server, and how many the list shows when it stops", () => {
    expect(listNote(s, "user", 10)).toBe("top 10 of 12");
    expect(listNote(s, "host", 10)).toBe("top 10 of 11");
    expect(listNote({ ...s, users: 9 }, "user", 9)).toBe("9");
  });

  it("counts hosts in the sentence from the same number, not the list", () => {
    expect(finding(s, "the last 7 days")).toContain("against 11 hosts");
  });

  it("says where Succeeded's User-ID logins are, so it adds up with the lane", () => {
    const host = { ...s, kind: "host", succeeded: 3, succeeded_by_line: 2 } as EntitySummary;
    expect(finding(host, "the last 7 days")).toContain(
      "3 succeeded (2 of them on cards named by their own line, such as User-ID login).",
    );
    expect(finding({ ...host, succeeded_by_line: 0 }, "the last 7 days")).toContain("3 succeeded.");
  });

  it("names no line-named card where How it connects names none (no View people)", () => {
    const host = {
      ...s,
      kind: "host",
      succeeded: 3,
      succeeded_by_line: 1,
      lines_named: false,
    } as EntitySummary;
    const said = finding(host, "the last 7 days");
    expect(said).toContain("3 succeeded (1 of them on cards named by their template).");
    expect(said).not.toContain("own line");
  });
});
