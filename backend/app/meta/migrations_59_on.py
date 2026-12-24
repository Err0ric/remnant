"""Meta database migrations from 59 on: the schema changes since v0.3.0. A new migration
goes at the end; near 1,000 lines, close this list and start the next (`app.meta.db`)."""

from app.meta.table_rebuilds import alert_groups, alert_superseded, rebuild_kinds

MIGRATIONS_59_ON = (
    # 59: one-time fixes the server applies at start and records here, so each runs once
    # per install (D168: default quiet alerts on existing push sources turned off).
    """
    CREATE TABLE one_time_fixes (
        fix_id     TEXT PRIMARY KEY,
        applied_at TEXT NOT NULL,
        changed    INTEGER NOT NULL DEFAULT 0
    );
    """,
    # 60: the last refusal the receiver gave each named token (D170): why, and when.
    """
    ALTER TABLE otlp_tokens ADD COLUMN last_error TEXT;
    ALTER TABLE otlp_tokens ADD COLUMN last_error_at TEXT;
    """,
    # 61: alert grouping per entity, rule, and day, and the new close reasons (ADR-0043).
    alert_groups,
    # 62: the close reason `superseded`, for alerts a rule change retired (D213).
    alert_superseded,
    # 63: allow kind 'proxmox', the guest inventory connector (ADR-0045).
    rebuild_kinds(
        ("file", "loki", "otlp", "m365", "anthropic", "syslog"),
        ("file", "loki", "otlp", "m365", "anthropic", "syslog", "proxmox"),
    ),
    # 64: whether Auditors may run SQL (D220); off on new and existing installs.
    """
    ALTER TABLE install_settings ADD COLUMN auditor_sql INTEGER NOT NULL DEFAULT 0;
    """,
    # 65: scheduled backups (handoff item 8): one settings row, on by default for new and
    # existing installs (a low-disk check skips a run), and the last runs for Health.
    """
    CREATE TABLE backup_settings (
        id         INTEGER PRIMARY KEY CHECK (id = 1),
        enabled    INTEGER NOT NULL DEFAULT 1,
        at_time    TEXT NOT NULL DEFAULT '02:15',
        keep       INTEGER NOT NULL DEFAULT 14,
        updated_at TEXT NOT NULL,
        updated_by TEXT
    );
    CREATE TABLE backup_runs (
        run_id      TEXT PRIMARY KEY,
        slot        TEXT NOT NULL,
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        result      TEXT NOT NULL,
        file        TEXT,
        bytes       INTEGER,
        error       TEXT
    );
    CREATE INDEX backup_runs_started ON backup_runs (started_at);
    """,
    # 66: external alerts seen (ADR-0049 3.1): one row per product and vendor alert ID, so
    # a resent alert updates its item instead of raising another.
    """
    CREATE TABLE external_alert_keys (
        product    TEXT NOT NULL,
        alert_id   TEXT NOT NULL,
        item_id    TEXT NOT NULL,
        severity   TEXT,
        first_seen TEXT NOT NULL,
        last_seen  TEXT NOT NULL,
        PRIMARY KEY (product, alert_id)
    );
    """,
    # 67: an item's vendor alerts, listed and searched by item (0b): thousands per item
    # must not scan the whole table.
    """
    CREATE INDEX external_alert_keys_item ON external_alert_keys (item_id, first_seen);
    """,
    # 68: vendor alert limits and messages per source (ADR-0049 0b, D231): who hears about
    # new vendor alerts, the items each source created in the last hour (the cap), a pause
    # while a source is over it, and the alerts held (stored, not raised) during one.
    """
    CREATE TABLE external_alert_settings (
        source_id    TEXT PRIMARY KEY,
        notify       INTEGER NOT NULL DEFAULT 0 CHECK (notify IN (0, 1)),
        target_ids   TEXT NOT NULL DEFAULT '[]',
        min_severity TEXT NOT NULL DEFAULT 'high'
            CHECK (min_severity IN ('critical', 'high', 'medium', 'low', 'info')),
        updated_at   TEXT NOT NULL,
        updated_by   TEXT
    );
    CREATE TABLE external_alert_created (source_id TEXT NOT NULL, at TEXT NOT NULL);
    CREATE INDEX external_alert_created_source ON external_alert_created (source_id, at);
    CREATE TABLE external_alert_pauses (
        source_id    TEXT PRIMARY KEY,
        paused_since TEXT NOT NULL
    );
    CREATE TABLE external_alert_held (
        product    TEXT NOT NULL,
        alert_id   TEXT NOT NULL,
        source_id  TEXT NOT NULL,
        severity   TEXT NOT NULL,
        held_at    TEXT NOT NULL,
        PRIMARY KEY (product, alert_id)
    );
    CREATE INDEX external_alert_held_source ON external_alert_held (source_id, held_at);
    """,
    # 69: a vendor alert that rises after its item was closed opens a new item linked to the
    # closed one (ADR-0049 0c): the closed item's id, so the close and its reason stay intact.
    """
    ALTER TABLE alert_items ADD COLUMN follows TEXT;
    """,
    # 70: a pause or failure that stops detection is never silent (D33 amended): one row per
    # stopped thing while it lasts, so the stopped and running-again messages go once each
    """
    CREATE TABLE detection_stops (
        key      TEXT PRIMARY KEY,
        title    TEXT NOT NULL,
        since    TEXT NOT NULL,
        sent_at  TEXT
    );
    CREATE TABLE detection_flaps (
        key            TEXT PRIMARY KEY,
        title          TEXT NOT NULL DEFAULT '',
        last_pair_at   TEXT,
        flapping_since TEXT,
        stable_since   TEXT
    );
    CREATE TABLE detection_starts (
        key TEXT NOT NULL,
        at  TEXT NOT NULL
    );
    CREATE INDEX detection_starts_key ON detection_starts (key, at);
    """,
    # 71: a source storing events without its parser (ADR-0050 row 5): one row while it
    # lasts, so the start and cleared messages go once each, across restarts, with the count
    """
    CREATE TABLE source_fallbacks (
        source_id   TEXT PRIMARY KEY,
        template_id TEXT NOT NULL,
        since       TEXT NOT NULL,
        events      INTEGER NOT NULL DEFAULT 0
    );
    """,
    # 72: reparse jobs (ADR-0050 rows 7 and 8): a source's template_missing rows rewritten
    # with its template once it loads again; the reparsed time range is kept for the rule
    # re-run over it. A job left running by a restart is marked interrupted at start.
    # A source_fallbacks row is kept once cleared (cleared_at), until a reparse is done, so
    # Sources can offer the reparse without reading the lake.
    """
    ALTER TABLE source_fallbacks ADD COLUMN cleared_at TEXT;
    CREATE TABLE reparse_jobs (
        job_id          TEXT PRIMARY KEY,
        source_id       TEXT NOT NULL,
        template_id     TEXT NOT NULL,
        user_id         TEXT,
        state           TEXT NOT NULL
                        CHECK (state IN ('running', 'done', 'failed', 'interrupted')),
        started_at      TEXT NOT NULL,
        finished_at     TEXT,
        rows_found      INTEGER NOT NULL DEFAULT 0,
        rows_rewritten  INTEGER NOT NULL DEFAULT 0,
        files_rewritten INTEGER NOT NULL DEFAULT 0,
        time_min        TEXT,
        time_max        TEXT,
        error           TEXT
    );
    CREATE INDEX reparse_jobs_source ON reparse_jobs (source_id, started_at);
    """,
    # 73: the rule re-run over a done reparse job's rows (ADR-0050 row 7, slice 3b): its
    # state and counts on the job; the event ids each job rewrote, in chunks of at most
    # 10,000 (a JSON list per row), so the re-run reads only those rows, recorded before
    # their file is published (`published` 0 until it is); and each rule's progress for a
    # job: `stored` (its run and matches are saved, in the same transaction), `done` (its
    # item raised or grown, in the same transaction), or `failed` (retried by the next
    # start), with its match count and whether its late-detection message is queued
    # (D241). Alert items a re-run raised or grew are marked late, with the event range.
    """
    ALTER TABLE reparse_jobs ADD COLUMN rules_state TEXT
        CHECK (rules_state IN ('running', 'done', 'partial', 'failed', 'interrupted'));
    ALTER TABLE reparse_jobs ADD COLUMN rules_run_at TEXT;
    ALTER TABLE reparse_jobs ADD COLUMN rules_finished_at TEXT;
    ALTER TABLE reparse_jobs ADD COLUMN rules_count INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE reparse_jobs ADD COLUMN rules_matched INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE reparse_jobs ADD COLUMN rules_items INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE reparse_jobs ADD COLUMN rules_error TEXT;
    CREATE TABLE reparse_job_events (
        job_id    TEXT NOT NULL,
        seq       INTEGER NOT NULL,
        event_ids TEXT NOT NULL,
        published INTEGER NOT NULL DEFAULT 1 CHECK (published IN (0, 1)),
        PRIMARY KEY (job_id, seq)
    );
    CREATE TABLE reparse_rule_runs (
        job_id   TEXT NOT NULL,
        rule_id  TEXT NOT NULL,
        run_id   TEXT,
        state    TEXT NOT NULL CHECK (state IN ('stored', 'done', 'failed')),
        title    TEXT,
        error    TEXT,
        matched  INTEGER NOT NULL DEFAULT 0,
        notified INTEGER NOT NULL DEFAULT 0 CHECK (notified IN (0, 1)),
        PRIMARY KEY (job_id, rule_id)
    );
    ALTER TABLE alert_items ADD COLUMN late INTEGER NOT NULL DEFAULT 0 CHECK (late IN (0, 1));
    ALTER TABLE alert_items ADD COLUMN late_start TEXT;
    ALTER TABLE alert_items ADD COLUMN late_end TEXT;
    """,
    # 74: View people in AI usage (ADR-0029 G1, D242): a per-user permission, off for
    # every existing analyst and auditor. Admins always have it; their flag is ignored.
    """
    ALTER TABLE users ADD COLUMN view_ai_people INTEGER NOT NULL DEFAULT 0
        CHECK (view_ai_people IN (0, 1));
    """,
    # 75: a value a one-time fix keeps with its row (D242: the key check of
    # `alerts.person_codes`, which scripts/restore_alert_text.py compares with its key).
    """
    ALTER TABLE one_time_fixes ADD COLUMN value TEXT;
    """,
    # 76: the one-time setup link's hash and expiry (D245), so `app-admin setup-link` on
    # the server and the running server share it. One row; removed when used.
    """
    CREATE TABLE setup_link (
        id         INTEGER PRIMARY KEY CHECK (id = 1),
        digest     TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );
    """,
    # 77: one read position per text file, keyed by the file and not its path (ADR-0051,
    # D250). `checkpoints` stays and is still written, so going back a version reads on.
    """
    CREATE TABLE file_positions (
        source_id       TEXT NOT NULL,
        device          INTEGER NOT NULL,
        inode           INTEGER NOT NULL,
        path            TEXT NOT NULL,
        offset          INTEGER NOT NULL,
        size            INTEGER NOT NULL,
        mtime_ns        INTEGER NOT NULL,
        head            TEXT NOT NULL,
        tail            TEXT NOT NULL,
        csv_header      TEXT,
        skip_to_newline INTEGER NOT NULL DEFAULT 0,
        updated_at      TEXT NOT NULL,
        seen_at         TEXT NOT NULL,
        PRIMARY KEY (source_id, device, inode)
    );
    """,
    # 78: each user's pins of saved searches and dashboards for the rail (D259). The target
    # is named by kind and id only; the API lists a pin only while the user may see it.
    """
    CREATE TABLE pins (
        user_id   TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        kind      TEXT NOT NULL CHECK (kind IN ('search', 'dashboard')),
        target_id TEXT NOT NULL,
        pinned_at TEXT NOT NULL,
        PRIMARY KEY (user_id, kind, target_id)
    );
    """,
    # 79: "Quiet is normal for up to N days" on push sources (D260). NULL: off, as before.
    """
    ALTER TABLE sources ADD COLUMN quiet_ok_days INTEGER;
    """,
    # 80: how many devices and addresses an alert named before its list was cut at 20, so
    # the pane can say "20 of N" (owner, 2026-11-14). NULL: not said (older items).
    """
    ALTER TABLE alert_items ADD COLUMN devices_total INTEGER;
    """,
    # 81: one reader per text file across sources: a file's positions by device and inode.
    """
    CREATE INDEX file_positions_by_file ON file_positions (inode, device);
    """,
    # 82: Ask's model time limit saved by an Admin in Settings > AI providers (owner,
    # 2026-11-17). NULL: `ask.model_timeout_s` from the config, as before.
    """
    ALTER TABLE install_settings ADD COLUMN ask_model_timeout_s INTEGER;
    """,
    # 83: working hours for AI usage's After hours flag, set in Settings > AI watch (ADR-0054
    # row 7, D283). NULL: Monday to Friday, 08:00 to 18:00.
    """
    ALTER TABLE ai_watch ADD COLUMN work_days TEXT;
    ALTER TABLE ai_watch ADD COLUMN work_start TEXT;
    ALTER TABLE ai_watch ADD COLUMN work_end TEXT;
    """,
    # 84: AI Watch's detections (ADR-0055, D287): each rule's switch and settings as JSON,
    # and the check's cursor (NULL: every rule on with its defaults, and a first check);
    # and the hosts a paste-site item matched, for its drill (NULL: none, other items).
    """
    ALTER TABLE ai_watch ADD COLUMN detections TEXT;
    ALTER TABLE ai_watch ADD COLUMN detections_cursor TEXT;
    ALTER TABLE alert_items ADD COLUMN hosts TEXT;
    """,
    # 85: an AI detection item's AI usage service, the UTC hour of its hit, and the Activity
    # rows it is about as JSON (sessions or Copilot threads), for its chip (ADR-0055 row 4)
    # and a Copilot rule's drill. NULL: other items, and detection items raised before.
    """
    ALTER TABLE alert_items ADD COLUMN service TEXT;
    ALTER TABLE alert_items ADD COLUMN hit_hour TEXT;
    ALTER TABLE alert_items ADD COLUMN row_keys TEXT;
    CREATE INDEX alert_items_hit_hour ON alert_items (hit_hour) WHERE service IS NOT NULL;
    """,
    # 86: allow kind 'browser', the browser extension's receiver (ADR-0056, D286).
    rebuild_kinds(
        ("file", "loki", "otlp", "m365", "anthropic", "syslog", "proxmox"),
        ("file", "loki", "otlp", "m365", "anthropic", "syslog", "proxmox", "browser"),
    ),
    # 87: the browser extension's signing key, sealed with the install key (NULL until an
    # admin first opens its settings), and the last build's input hash and its time stamp,
    # the version's last two parts (ADR-0056 row 2).
    """
    ALTER TABLE install_settings ADD COLUMN browser_signing_key TEXT;
    ALTER TABLE install_settings ADD COLUMN browser_build_hash TEXT;
    ALTER TABLE install_settings ADD COLUMN browser_build_number INTEGER NOT NULL DEFAULT 0;
    """,
    # 88: the first day retention has kept per source, the newest cutoff ever applied
    # (ADR-0058 numbers row 14); written by each retention run, kept when a source is
    # removed, since its folder still ages out and the same id may be added again.
    """
    CREATE TABLE retention_marks (
        source_id  TEXT PRIMARY KEY,
        kept_from  TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    # 89: when each AI service and MCP server was first seen per source, kept past the lake
    # day (ADR-0058 decision row 3, ADR-0035 row 7 as amended): written by the AI rollup when
    # it indexes a day, removed with its source; keys and times only, no person, device, or
    # address. And the day the record began and the catalog's (service, domain) pairs its
    # service times were judged with, as JSON (both NULL until the rollup's first run).
    """
    CREATE TABLE ai_first_seen (
        source_id TEXT NOT NULL,
        key       TEXT NOT NULL,
        first_at  TEXT NOT NULL,
        PRIMARY KEY (source_id, key)
    );
    ALTER TABLE install_settings ADD COLUMN ai_first_seen_from TEXT;
    ALTER TABLE install_settings ADD COLUMN ai_first_seen_domains TEXT;
    """,
    # 90: stored Monthly reports (ADR-0058 decision row 13): the month (YYYY-MM in its zone),
    # who made it and when, the sources it read in all and per compared figure, the
    # retention marks it was checked against, the month before each comparison came from,
    # its wording version, and its figures with their SHA-256 (lists, maps, and figures as
    # JSON). Never updated or deleted: no code path does either.
    """
    CREATE TABLE reports (
        report_id        TEXT PRIMARY KEY,
        month            TEXT NOT NULL,
        timezone         TEXT NOT NULL,
        author_id        TEXT NOT NULL,
        generated_at     TEXT NOT NULL,
        sources_in_scope TEXT NOT NULL,
        figure_sources   TEXT NOT NULL,
        retention_marks  TEXT NOT NULL,
        compared_with    TEXT NOT NULL,
        template_version INTEGER NOT NULL,
        figures          TEXT NOT NULL,
        sha256           TEXT NOT NULL
    );
    CREATE INDEX reports_month ON reports (month, timezone);
    """,
    # 91: the first-seen record's start (89) was set at its first fill and never moved back
    # by older days indexed after it, so it could name a day after rows it holds: moved back
    # to the UTC day of its earliest row. Left NULL before the first fill.
    """
    UPDATE install_settings SET ai_first_seen_from =
        min(ai_first_seen_from, (SELECT substr(min(first_at), 1, 10) FROM ai_first_seen))
    WHERE id = 1 AND ai_first_seen_from IS NOT NULL
        AND EXISTS (SELECT 1 FROM ai_first_seen);
    """,
    # 92: the monthly run's owner (ADR-0058 decision row 19): the Admin who last switched
    # "Make the report each month" on, whom the run generates as; NULL: off.
    """
    ALTER TABLE install_settings ADD COLUMN report_monthly_owner TEXT;
    """,
)
