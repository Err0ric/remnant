import type { Report } from "@/lib/api";

/** The synthetic stored report of November 2026 that the report tests open (ADR-0058). */
export const ID = "5e1f0000-0000-4000-8000-000000000001";
export const zeros = { critical: 0, high: 0, medium: 0, low: 0, informational: 0, none: 0 };
export const days = Array.from({ length: 30 }, (_, i) => ({
  day: `2026-11-${String(i + 1).padStart(2, "0")}`,
  events: 10 * i,
  people: i % 7,
  flagged: i % 3,
}));
export const section = (key: string, title: string, sentences: string[], notes: string[] = []) => ({
  key,
  title,
  sentences,
  notes,
  counted: `How ${title} is counted.`,
  changes: {} as Record<string, string>,
});

/** A stored report of November 2026 as GET /api/reports/{id} answers it (synthetic). */
export function report(): Report {
  return {
    report_id: ID,
    month: "2026-11",
    timezone: "UTC",
    author: "admin",
    generated_at: "2026-12-02T16:00:00+00:00",
    sources: ["pa_fw", "proxy"],
    template_version: 1,
    sha256: "ab".repeat(32),
    hash_prefix: "abababababab",
    keep_days: 38,
    flag_labels: {
      not_approved: "Not approved",
      first_seen: "First seen",
      after_hours: "After hours",
    },
    figures: {
      start: "2026-11-01T00:00:00Z",
      next: "2026-12-01T00:00:00Z",
      timezone: "UTC",
      generated_at: "2026-12-02T16:00:00Z",
      sources: ["pa_fw", "proxy"],
      restricted: false,
      detections: {
        events: 1284,
        matches: 1300,
        rules: 18,
        by_top_level: { critical: 12, high: 50, medium: 700, low: 500, informational: 22, none: 0 },
        busiest: [
          ["Many failed sign-ins from one address", 410],
          ["Port scan", 120],
        ],
        undated: 0,
        capped: [],
        kept_per_run: 1000,
        rules_on: 240,
        sources: ["pa_fw", "proxy"],
      },
      alerts: {
        opened: 37,
        opened_by_kind: { rule: 21, schedule: 2, ai_watch: 5, gap: 9 },
        opened_open: 4,
        closed: 20,
        open: 6,
        overdue: 1,
      },
      ai: {
        people: 86,
        devices: 90,
        services: [
          {
            service_id: "chatgpt",
            name: "ChatGPT",
            status: "approved",
            events: 900,
            people: 60,
            devices: 61,
          },
          {
            service_id: "deepseek",
            name: "DeepSeek",
            status: "not_approved",
            events: 40,
            people: 3,
            devices: 3,
          },
          { service_id: null, name: "Other", status: null, events: 12, people: 4, devices: 4 },
        ],
        approval: {
          approved: { services: 9, people: 80, devices: 81 },
          unreviewed: { services: 2, people: 5, devices: 5 },
          not_approved: { services: 1, people: 3, devices: 3 },
        },
        days,
        sensitive: 0,
        sessions: [
          {
            service_id: "deepseek",
            service: "DeepSeek",
            kind: "hourly",
            flags: { not_approved: 4, first_seen: 2, after_hours: 1 },
            score: 7,
            day: "2026-11-14",
          },
        ],
        cut: false,
        total_rows: 400,
        newest: 5000,
        panels_cut: false,
        sources: ["proxy"],
      },
      health: {
        months: [
          {
            source_id: "pa_fw",
            events: 9000,
            silences: [
              {
                start: "2026-11-09T00:00:00Z",
                end: "2026-11-10T02:00:00Z",
                hours: 26,
                judged: true,
              },
            ],
            sent_nothing: false,
            hours_with_events: null,
            added_in_month: false,
            quiet_is_normal: false,
          },
          {
            source_id: "proxy",
            events: 4000,
            silences: [],
            sent_nothing: false,
            hours_with_events: null,
            added_in_month: false,
            quiet_is_normal: false,
          },
        ],
        events: 13000,
        as_of: "2026-12-02T16:00:01Z",
        total: 2,
        healthy: 1,
        removed: false,
        sources: ["pa_fw", "proxy"],
      },
    },
    text: {
      version: 1,
      header: [],
      sections: [
        {
          ...section(
            "funnel",
            "From events to open alerts",
            ["In November the system stored 13,000 events from 2 sources."],
            [
              "The pa_fw source sent nothing for 26 hours on November 9 and 10, so these numbers may be low for those days.",
            ],
          ),
          changes: { events: "Up from 9,000 in October.", matched: "No comparison yet." },
        },
        section("detections", "Detections by severity", [
          "62 of the 1,284 matched events were matched by a rule marked High or Critical.",
        ]),
        section("ai", "AI usage", ["86 people used 12 AI services in November."]),
        section("risks", "Top risks", [
          "The pa_fw source sent nothing for 26 hours on November 9 and 10.",
        ]),
        section("sources", "Sources", ["1 of 2 sources are sending normally as of December 2."]),
      ],
    },
  };
}
