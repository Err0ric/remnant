"""Metadata database (SQLite): sources, checkpoints, and later users and audit.

Migrations are an ordered list of SQL scripts, applied once each and recorded
in `schema_migrations`. Additive only: never edit or reorder an applied script.
"""

import fcntl
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)


def _rebuild_kinds(
    old: tuple[str, ...], new: tuple[str, ...]
) -> Callable[[sqlite3.Connection], None]:
    """A migration that widens the sources.kind CHECK. The CHECK was added as a column
    constraint (migration 23), which SQLite cannot change in place, so the table is rebuilt
    from its own current definition: same columns, rows, indexes, and triggers."""

    def _quoted(kinds: tuple[str, ...]) -> str:
        return "CHECK (kind IN (" + ", ".join(f"'{k}'" for k in kinds) + "))"

    def migrate(con: sqlite3.Connection) -> None:
        (table_sql,) = con.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sources'"
        ).fetchone()
        if table_sql.count(_quoted(old)) != 1:
            raise sqlite3.DatabaseError("sources.kind constraint not found where expected")
        extras = [
            r[0]
            for r in con.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name = 'sources'"
                " AND type IN ('index', 'trigger') AND sql IS NOT NULL"
            )
        ]
        head = table_sql.index("(")
        new_sql = "CREATE TABLE sources_new " + table_sql[head:].replace(_quoted(old), _quoted(new))
        con.execute(new_sql)
        con.execute("INSERT INTO sources_new SELECT * FROM sources")
        con.execute("DROP TABLE sources")
        con.execute("ALTER TABLE sources_new RENAME TO sources")
        for sql in extras:
            con.execute(sql)

    return migrate


OLD_REASONS = "('true_positive', 'benign', 'false_positive', 'follow_up', 'muted')"
NEW_REASONS = (
    "('true_positive', 'benign', 'false_positive', 'follow_up', 'muted',"
    " 'expected', 'approved', 'resolved', 'merged')"
)


def _alert_groups(con: sqlite3.Connection) -> None:
    """Migration 61 (ADR-0043): alert items gain their group (entity, rule, day), when the
    last repeat came, and the list of changes; the close reasons gain Expected, Approved,
    Resolved, and Merged. The reason CHECK is a column constraint, so the table is rebuilt
    from its own definition (same rows, indexes); stored reasons are kept as they were."""
    (table_sql,) = con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'alert_items'"
    ).fetchone()
    if table_sql.count(OLD_REASONS) != 1:
        raise sqlite3.DatabaseError("alert_items.close_reason constraint not found")
    extras = [
        r[0]
        for r in con.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = 'alert_items'"
            " AND type IN ('index', 'trigger') AND sql IS NOT NULL"
        )
    ]
    head = table_sql.index("(")
    new_sql = "CREATE TABLE alert_items_new " + table_sql[head:].replace(OLD_REASONS, NEW_REASONS)
    con.execute(new_sql)
    con.execute("INSERT INTO alert_items_new SELECT * FROM alert_items")
    con.execute("DROP TABLE alert_items")
    con.execute("ALTER TABLE alert_items_new RENAME TO alert_items")
    for sql in extras:
        con.execute(sql)
    for col in (
        "entity TEXT", "rule TEXT", "day TEXT", "last_seen TEXT", "changes TEXT",
        "resolved_at TEXT",
    ):  # fmt: skip
        con.execute(f"ALTER TABLE alert_items ADD COLUMN {col}")
    con.execute(
        "CREATE UNIQUE INDEX alert_items_group ON alert_items (kind, entity, rule, day)"
        " WHERE state = 'open' AND entity IS NOT NULL"
    )


SUPERSEDED_REASONS = NEW_REASONS[:-1] + ", 'superseded')"


def _alert_superseded(con: sqlite3.Connection) -> None:
    """Migration 62 (D213): the close reason `superseded`, for open alerts the current rules
    would no longer raise, closed by the server on upgrade. The reason CHECK is a column
    constraint, so the table is rebuilt from its own definition (same rows, indexes)."""
    (table_sql,) = con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'alert_items'"
    ).fetchone()
    if table_sql.count(NEW_REASONS) != 1:
        raise sqlite3.DatabaseError("alert_items.close_reason constraint not found")
    extras = [
        r[0]
        for r in con.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = 'alert_items'"
            " AND type IN ('index', 'trigger') AND sql IS NOT NULL"
        )
    ]
    head = table_sql.index("(")
    con.execute(
        "CREATE TABLE alert_items_new " + table_sql[head:].replace(NEW_REASONS, SUPERSEDED_REASONS)
    )
    con.execute("INSERT INTO alert_items_new SELECT * FROM alert_items")
    con.execute("DROP TABLE alert_items")
    con.execute("ALTER TABLE alert_items_new RENAME TO alert_items")
    for sql in extras:
        con.execute(sql)


# Migration 28: allow kind 'otlp' (ADR-0015).
_widen_source_kinds = _rebuild_kinds(("file", "loki"), ("file", "loki", "otlp"))


Migration = str | Callable[[sqlite3.Connection], None]

MIGRATIONS: tuple[Migration, ...] = (
    # 1: sources and file checkpoints
    """
    CREATE TABLE sources (
        source_id      TEXT PRIMARY KEY,
        format         TEXT NOT NULL,
        path           TEXT NOT NULL,
        glob           TEXT NOT NULL DEFAULT '*',
        timezone       TEXT NOT NULL DEFAULT 'UTC',
        classification TEXT NOT NULL DEFAULT 'local_only',
        retention_days INTEGER NOT NULL DEFAULT 30,
        enabled        INTEGER NOT NULL DEFAULT 1,
        owner_id       TEXT NOT NULL DEFAULT 'local',
        created_at     TEXT NOT NULL
    );
    CREATE TABLE checkpoints (
        source_id   TEXT NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
        path        TEXT NOT NULL,
        inode       INTEGER NOT NULL,
        offset      INTEGER NOT NULL,
        csv_header  TEXT,
        updated_at  TEXT NOT NULL,
        PRIMARY KEY (source_id, path)
    );
    """,
    # 2: accounts, sessions, append-only audit log (ADR-0001, CLAUDE.md security rule 10)
    """
    CREATE TABLE users (
        user_id       TEXT PRIMARY KEY,
        username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        role          TEXT NOT NULL CHECK (role IN ('admin', 'analyst', 'auditor')),
        disabled      INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL,
        last_login_at TEXT
    );
    CREATE TABLE sessions (
        token_hash   TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        csrf_token   TEXT NOT NULL,
        kind         TEXT NOT NULL CHECK (kind IN ('browser', 'cli')),
        created_at   TEXT NOT NULL,
        expires_at   TEXT NOT NULL
    );
    CREATE INDEX sessions_user ON sessions(user_id);
    CREATE TABLE audit_log (
        audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts       TEXT NOT NULL,
        user_id  TEXT,
        action   TEXT NOT NULL,
        outcome  TEXT NOT NULL CHECK (outcome IN ('success', 'failure', 'denied')),
        ip       TEXT,
        detail   TEXT NOT NULL DEFAULT '{}'
    );
    CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
    CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
    """,
    # 3: a line longer than one read is emitted truncated; the rest of it is skipped
    """
    ALTER TABLE checkpoints ADD COLUMN skip_to_newline INTEGER NOT NULL DEFAULT 0;
    """,
    # 4: one-time invite and reset links (ADR-0004); only a SHA-256 of each token is stored
    """
    CREATE TABLE user_tokens (
        token_hash TEXT PRIMARY KEY,
        user_id    TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        purpose    TEXT NOT NULL CHECK (purpose IN ('invite', 'reset')),
        created_by TEXT,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );
    CREATE INDEX user_tokens_user ON user_tokens(user_id);
    """,
    # 5: source groups, the per-user access boundary (SPEC 3.6, D17, ADR-0004)
    """
    CREATE TABLE source_groups (
        group_id    TEXT PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
        description TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL
    );
    CREATE TABLE group_sources (
        group_id  TEXT NOT NULL REFERENCES source_groups(group_id) ON DELETE CASCADE,
        source_id TEXT NOT NULL,
        PRIMARY KEY (group_id, source_id)
    );
    CREATE TABLE user_groups (
        user_id  TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        group_id TEXT NOT NULL REFERENCES source_groups(group_id) ON DELETE CASCADE,
        PRIMARY KEY (user_id, group_id)
    );
    CREATE INDEX user_groups_user ON user_groups(user_id);
    """,
    # 6: named, listable, revocable CLI and API tokens (sessions of kind 'cli')
    """
    ALTER TABLE sessions ADD COLUMN token_id TEXT;
    ALTER TABLE sessions ADD COLUMN label TEXT;
    ALTER TABLE sessions ADD COLUMN last_used_at TEXT;
    UPDATE sessions SET token_id = lower(hex(randomblob(16))) WHERE token_id IS NULL;
    CREATE UNIQUE INDEX sessions_token_id ON sessions(token_id);
    """,
    # 7: removing a source removes its grants, so a later source with the same id
    # starts ungranted (review finding, ADR-0004 deny by default)
    """
    DELETE FROM group_sources WHERE source_id NOT IN (SELECT source_id FROM sources);
    CREATE TRIGGER sources_delete_grants AFTER DELETE ON sources
    BEGIN DELETE FROM group_sources WHERE source_id = OLD.source_id; END;
    """,
    # 8: saved searches (SPEC 5.4)
    """
    CREATE TABLE saved_searches (
        search_id   TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        owner_id    TEXT NOT NULL,
        visibility  TEXT NOT NULL CHECK (visibility IN ('private', 'shared')),
        tags        TEXT NOT NULL DEFAULT '[]',
        sources     TEXT,
        mode        TEXT NOT NULL DEFAULT 'query' CHECK (mode IN ('query', 'ask')),
        sql         TEXT NOT NULL,
        params      TEXT NOT NULL DEFAULT '[]',
        origin      TEXT,
        verified    INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    );
    CREATE INDEX saved_searches_owner ON saved_searches(owner_id);
    """,
    # 9: model providers (SPEC 6.1); API keys encrypted with data/.key. A fresh install
    # gets one disabled entry for the compose Ollama service.
    """
    CREATE TABLE llm_providers (
        provider_id TEXT PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
        kind        TEXT NOT NULL CHECK (kind IN ('openai_compat')),
        base_url    TEXT NOT NULL,
        model       TEXT NOT NULL DEFAULT '',
        api_key_enc TEXT,
        enabled     INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    );
    INSERT INTO llm_providers (provider_id, name, kind, base_url, created_at, updated_at)
    VALUES (lower(hex(randomblob(16))), 'Local Ollama', 'openai_compat',
            'http://ollama:11434/v1', datetime('now'), datetime('now'));
    """,
    # 10: model-call audit (SPEC 6.4). Written ahead of the call, completed once, then
    # frozen: a row can never be deleted, and after finished_at is set never changed.
    """
    CREATE TABLE llm_calls (
        call_id               TEXT PRIMARY KEY,
        ts                    TEXT NOT NULL,
        owner_id              TEXT NOT NULL,
        provider_id           TEXT NOT NULL,
        model                 TEXT NOT NULL,
        locality              TEXT NOT NULL CHECK (locality IN ('local', 'cloud')),
        purpose               TEXT NOT NULL
                              CHECK (purpose IN ('ask', 'parser_draft', 'explain', 'report')),
        prompt_ref            TEXT NOT NULL,
        sources_in_scope      TEXT NOT NULL,
        classification_result TEXT NOT NULL CHECK (classification_result IN ('allowed', 'blocked')),
        redaction_applied     INTEGER NOT NULL DEFAULT 0,
        prompt_sha256         TEXT,
        prompt_body           TEXT,
        prompt_tokens         INTEGER,
        completion_tokens     INTEGER,
        latency_ms            INTEGER,
        response_sha256       TEXT,
        response_body         TEXT,
        cited_event_ids       TEXT,
        citation_check        TEXT CHECK (citation_check IN ('pass', 'fail')),
        error                 TEXT,
        finished_at           TEXT
    ) WITHOUT ROWID;
    CREATE INDEX llm_calls_ts ON llm_calls(ts);
    CREATE INDEX llm_calls_owner ON llm_calls(owner_id);
    CREATE TRIGGER llm_calls_no_delete BEFORE DELETE ON llm_calls
    BEGIN SELECT RAISE(ABORT, 'llm_calls is append-only'); END;
    CREATE TRIGGER llm_calls_no_replace BEFORE INSERT ON llm_calls
    WHEN EXISTS (SELECT 1 FROM llm_calls WHERE call_id = NEW.call_id)
    BEGIN SELECT RAISE(ABORT, 'llm_calls is append-only'); END;
    CREATE TRIGGER llm_calls_complete_once BEFORE UPDATE ON llm_calls
    WHEN OLD.finished_at IS NOT NULL
      OR NEW.finished_at IS NULL
      OR NEW.call_id IS NOT OLD.call_id
      OR NEW.ts IS NOT OLD.ts
      OR NEW.owner_id IS NOT OLD.owner_id
      OR NEW.provider_id IS NOT OLD.provider_id
      OR NEW.model IS NOT OLD.model
      OR NEW.locality IS NOT OLD.locality
      OR NEW.purpose IS NOT OLD.purpose
      OR NEW.prompt_ref IS NOT OLD.prompt_ref
      OR NEW.sources_in_scope IS NOT OLD.sources_in_scope
      OR NEW.classification_result IS NOT OLD.classification_result
      OR NEW.redaction_applied IS NOT OLD.redaction_applied
      OR NEW.prompt_sha256 IS NOT OLD.prompt_sha256
      OR NEW.prompt_body IS NOT OLD.prompt_body
    BEGIN SELECT RAISE(ABORT, 'llm_calls rows are completed once and then frozen'); END;
    """,
    # 11: INSERT OR REPLACE deletes the old row without firing DELETE triggers, so refuse
    # any insert that reuses an existing audit id (review finding on the gate PR)
    """
    CREATE TRIGGER audit_log_no_replace BEFORE INSERT ON audit_log
    WHEN NEW.audit_id IS NOT NULL
     AND EXISTS (SELECT 1 FROM audit_log WHERE audit_id = NEW.audit_id)
    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
    """,
    # 12: a source can be parsed by a template (SPEC 4); NULL keeps the generic parser
    """
    ALTER TABLE sources ADD COLUMN template_id TEXT;
    """,
    # 13: .evtx checkpoints: signature of a fully read file, so an unchanged file is not
    # re-parsed
    """
    ALTER TABLE checkpoints ADD COLUMN file_signature TEXT;
    """,
    # 14: .evtx checkpoints: digest of the last record read, so a different log reusing the
    # same record ids (another host, or a cleared log) is read from the start
    """
    ALTER TABLE checkpoints ADD COLUMN content_digest TEXT;
    """,
    # 15: template drafts and approvals (ADR-0005). Draft YAML lives in
    # data/templates/drafts/<id>.yaml; these rows hold who, when, and the sample.
    """
    CREATE TABLE template_drafts (
        template_id  TEXT PRIMARY KEY,
        created_by   TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        sample_kind  TEXT NOT NULL CHECK (sample_kind IN ('file', 'pasted', 'none')),
        sample_path  TEXT,
        sample_glob  TEXT,
        sample_text  TEXT,
        llm_call_id  TEXT
    );
    CREATE TABLE template_approvals (
        approval_id  TEXT PRIMARY KEY,
        template_id  TEXT NOT NULL,
        version      TEXT NOT NULL,
        sha256       TEXT NOT NULL,
        approved_by  TEXT NOT NULL,
        approved_at  TEXT NOT NULL,
        llm_call_id  TEXT
    );
    CREATE TRIGGER template_approvals_no_update BEFORE UPDATE ON template_approvals
    BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;
    CREATE TRIGGER template_approvals_no_delete BEFORE DELETE ON template_approvals
    BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;
    """,
    # 16: was the approved YAML exactly what the model wrote, or edited afterwards?
    """
    ALTER TABLE template_drafts ADD COLUMN llm_yaml_sha256 TEXT;
    ALTER TABLE template_approvals ADD COLUMN llm_output_unchanged INTEGER;
    """,
    # 17: Sigma rules (ADR-0006). rule_versions are pinned snapshots of exact file content
    # and never change; rules points each rule id at the version an admin last imported.
    """
    CREATE TABLE rule_imports (
        import_id    TEXT PRIMARY KEY,
        path         TEXT NOT NULL,
        imported_by  TEXT NOT NULL,
        imported_at  TEXT NOT NULL,
        files        INTEGER NOT NULL,
        accepted     INTEGER NOT NULL,
        refused      INTEGER NOT NULL,
        new_rules    INTEGER NOT NULL,
        updated      INTEGER NOT NULL
    );
    CREATE TABLE rule_versions (
        sha256       TEXT PRIMARY KEY,
        rule_id      TEXT NOT NULL,
        title        TEXT NOT NULL,
        author       TEXT NOT NULL,
        level        TEXT NOT NULL,
        status       TEXT NOT NULL,
        product      TEXT,
        service      TEXT,
        category     TEXT,
        tags         TEXT NOT NULL,
        yaml         TEXT NOT NULL,
        import_id    TEXT NOT NULL REFERENCES rule_imports(import_id)
    );
    CREATE TRIGGER rule_versions_no_update BEFORE UPDATE ON rule_versions
    BEGIN SELECT RAISE(ABORT, 'rule versions are immutable'); END;
    CREATE TRIGGER rule_versions_no_delete BEFORE DELETE ON rule_versions
    BEGIN SELECT RAISE(ABORT, 'rule versions are immutable'); END;
    CREATE TABLE rules (
        rule_id      TEXT PRIMARY KEY,
        sha256       TEXT NOT NULL REFERENCES rule_versions(sha256),
        path         TEXT NOT NULL,
        enabled      INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
        import_id    TEXT NOT NULL REFERENCES rule_imports(import_id),
        updated_at   TEXT NOT NULL
    );
    CREATE TABLE rule_refusals (
        import_id    TEXT NOT NULL REFERENCES rule_imports(import_id),
        path         TEXT NOT NULL,
        reason       TEXT NOT NULL
    );
    CREATE INDEX rule_refusals_import ON rule_refusals (import_id);
    """,
    # 18: Sigma rule runs and their matches (ADR-0006 row 6). A run records the exact rule
    # version (sha256) and the sources it read; matches keep event ids. Rows are never
    # edited; old runs may be pruned later (scheduled runs keep the last 30), and the
    # audit log keeps every run regardless.
    """
    CREATE TABLE rule_runs (
        run_id           TEXT PRIMARY KEY,
        rule_id          TEXT NOT NULL,
        sha256           TEXT NOT NULL REFERENCES rule_versions(sha256),
        started_by       TEXT NOT NULL,
        started_at       TEXT NOT NULL,
        range_start      TEXT NOT NULL,
        range_end        TEXT NOT NULL,
        status           TEXT NOT NULL CHECK (status IN ('ok', 'no_data', 'failed')),
        match_count      INTEGER NOT NULL,
        matches_stored   INTEGER NOT NULL,
        elapsed_ms       INTEGER NOT NULL,
        sources_in_scope TEXT NOT NULL,
        error            TEXT
    );
    CREATE INDEX rule_runs_rule ON rule_runs (rule_id, started_at);
    CREATE TABLE rule_matches (
        run_id     TEXT NOT NULL REFERENCES rule_runs(run_id),
        event_id   TEXT NOT NULL,
        event_time TEXT,
        source_id  TEXT NOT NULL
    );
    CREATE INDEX rule_matches_run ON rule_matches (run_id);
    CREATE TRIGGER rule_runs_no_update BEFORE UPDATE ON rule_runs
    BEGIN SELECT RAISE(ABORT, 'rule runs are not edited'); END;
    CREATE TRIGGER rule_matches_no_update BEFORE UPDATE ON rule_matches
    BEGIN SELECT RAISE(ABORT, 'rule matches are not edited'); END;
    """,
    # 19: scheduled saved searches and rules (SPEC 5.5). A schedule runs as its owner with
    # permissions checked every run; runs keep a capped sample and the sources read.
    """
    CREATE TABLE schedules (
        schedule_id      TEXT PRIMARY KEY,
        kind             TEXT NOT NULL CHECK (kind IN ('search', 'rule')),
        target_id        TEXT NOT NULL,
        name             TEXT NOT NULL,
        owner_id         TEXT NOT NULL,
        shared           INTEGER NOT NULL DEFAULT 0 CHECK (shared IN (0, 1)),
        cron             TEXT NOT NULL,
        lookback_minutes INTEGER,
        params           TEXT NOT NULL DEFAULT '{}',
        target_sha256    TEXT NOT NULL,
        scope_sources    TEXT,
        threshold_kind   TEXT CHECK (threshold_kind IN ('above', 'below', 'change_pct')),
        threshold_value  REAL,
        paused           INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
        paused_reason    TEXT,
        next_run_at      TEXT,
        last_run_at      TEXT,
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL
    );
    CREATE INDEX schedules_due ON schedules (paused, next_run_at);
    CREATE TABLE schedule_runs (
        run_id           TEXT PRIMARY KEY,
        schedule_id      TEXT NOT NULL REFERENCES schedules(schedule_id) ON DELETE CASCADE,
        started_at       TEXT NOT NULL,
        range_start      TEXT,
        range_end        TEXT,
        status           TEXT NOT NULL CHECK (status IN ('ok', 'failed', 'paused')),
        row_count        INTEGER,
        elapsed_ms       INTEGER,
        sources_in_scope TEXT NOT NULL,
        columns          TEXT,
        sample           TEXT,
        truncated        INTEGER NOT NULL DEFAULT 0,
        flagged          INTEGER NOT NULL DEFAULT 0,
        flag_reason      TEXT,
        error            TEXT,
        rule_run_id      TEXT
    );
    CREATE INDEX schedule_runs_schedule ON schedule_runs (schedule_id, started_at);
    """,
    # 20: alert routing (ADR-0007). Secrets (webhook URL, SMTP password, signing key) are
    # encrypted with the install key; deliveries keep status and errors, never the URL.
    """
    CREATE TABLE alert_targets (
        target_id            TEXT PRIMARY KEY,
        name                 TEXT NOT NULL UNIQUE,
        kind                 TEXT NOT NULL CHECK (kind IN ('email', 'slack', 'teams', 'webhook')),
        display              TEXT NOT NULL,
        settings             TEXT NOT NULL DEFAULT '{}',
        secret_enc           TEXT NOT NULL,
        created_by           TEXT NOT NULL,
        created_at           TEXT NOT NULL,
        updated_at           TEXT NOT NULL,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        last_error           TEXT,
        last_sent_at         TEXT
    );
    CREATE TABLE schedule_alert_targets (
        schedule_id TEXT NOT NULL REFERENCES schedules(schedule_id) ON DELETE CASCADE,
        target_id   TEXT NOT NULL REFERENCES alert_targets(target_id) ON DELETE CASCADE,
        PRIMARY KEY (schedule_id, target_id)
    );
    CREATE TABLE alert_deliveries (
        delivery_id     TEXT PRIMARY KEY,
        target_id       TEXT NOT NULL,
        schedule_id     TEXT,
        run_id          TEXT,
        alert           TEXT NOT NULL,
        status          TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed')),
        attempts        INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT,
        last_error      TEXT,
        created_at      TEXT NOT NULL,
        sent_at         TEXT
    );
    CREATE INDEX alert_deliveries_due ON alert_deliveries (status, next_attempt_at);
    CREATE INDEX alert_deliveries_schedule ON alert_deliveries (schedule_id, created_at);
    """,
    # 21: the audit log viewer (Slice 5) filters by time, action, and user.
    """
    CREATE INDEX audit_log_ts ON audit_log (ts);
    CREATE INDEX audit_log_action ON audit_log (action, audit_id);
    CREATE INDEX audit_log_user ON audit_log (user_id, audit_id);
    """,
    # 22: Anthropic provider kind (SPEC 6.1). SQLite cannot change a CHECK constraint in
    # place, so the table is rebuilt with the same columns and rows.
    """
    CREATE TABLE llm_providers_new (
        provider_id TEXT PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
        kind        TEXT NOT NULL CHECK (kind IN ('openai_compat', 'anthropic')),
        base_url    TEXT NOT NULL,
        model       TEXT NOT NULL DEFAULT '',
        api_key_enc TEXT,
        enabled     INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    );
    INSERT INTO llm_providers_new (provider_id, name, kind, base_url, model, api_key_enc,
                                   enabled, created_at, updated_at)
    SELECT provider_id, name, kind, base_url, model, api_key_enc, enabled, created_at,
           updated_at FROM llm_providers;
    DROP TABLE llm_providers;
    ALTER TABLE llm_providers_new RENAME TO llm_providers;
    """,
    # 23: pull connectors, Loki first (ADR-0011). A Loki source keeps its settings as JSON
    # and its credential encrypted with the install key; its read position lives in
    # connector_checkpoints (newest timestamp read and the line hashes at it).
    """
    ALTER TABLE sources ADD COLUMN kind TEXT NOT NULL DEFAULT 'file'
        CHECK (kind IN ('file', 'loki'));
    ALTER TABLE sources ADD COLUMN connector TEXT;
    ALTER TABLE sources ADD COLUMN connector_secret_enc TEXT;
    CREATE TABLE connector_checkpoints (
        source_id  TEXT PRIMARY KEY,
        position   TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    # 24: opt-in redaction per provider (ADR-0010, D36), and what each call redacted
    # (counts per kind, never values).
    """
    ALTER TABLE llm_providers ADD COLUMN redact INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE llm_calls ADD COLUMN redaction_counts TEXT;
    """,
    # 25: per-provider thinking control, sent as reasoning_effort (NULL: model default).
    """
    ALTER TABLE llm_providers ADD COLUMN reasoning TEXT
        CHECK (reasoning IS NULL OR reasoning IN ('none', 'low', 'medium', 'high'));
    """,
    # 26: optional single sign-on (ADR-0013): the provider identity bound through an invite.
    """
    ALTER TABLE users ADD COLUMN sso_issuer TEXT;
    ALTER TABLE users ADD COLUMN sso_subject TEXT;
    CREATE UNIQUE INDEX users_sso_identity ON users (sso_issuer, sso_subject)
        WHERE sso_subject IS NOT NULL;
    """,
    # 27: alerts when a source goes quiet (ADR-0014).
    """
    CREATE TABLE source_watches (
        source_id     TEXT PRIMARY KEY,
        quiet_after_s INTEGER NOT NULL CHECK (quiet_after_s BETWEEN 300 AND 604800),
        target_ids    TEXT NOT NULL DEFAULT '[]',
        state         TEXT NOT NULL DEFAULT 'ok' CHECK (state IN ('ok', 'quiet')),
        quiet_since   TEXT,
        last_seen     TEXT,
        created_at    TEXT NOT NULL,
        updated_at    TEXT NOT NULL,
        updated_by    TEXT
    );
    ALTER TABLE alert_deliveries ADD COLUMN source_id TEXT;
    CREATE INDEX alert_deliveries_source ON alert_deliveries (source_id, created_at);
    """,
    # 28: OTLP sources (ADR-0015 row 3): kind 'otlp' (a table rebuild, see above).
    _widen_source_kinds,
    # 29: a hashed ingest token per OTLP source and the admin's choice to keep prompt and
    # tool content (ADR-0015 row 4; off by default).
    """
    ALTER TABLE sources ADD COLUMN otlp_token_hash TEXT;
    ALTER TABLE sources ADD COLUMN otlp_keep_content INTEGER NOT NULL DEFAULT 0;
    CREATE UNIQUE INDEX sources_otlp_token ON sources (otlp_token_hash)
        WHERE otlp_token_hash IS NOT NULL;
    """,
    # 30: AI usage visibility (ADR-0015 rows 1, 7, 9): review status of catalog services,
    # services an admin added, MCP server rules, first sightings, and the AI watch.
    """
    CREATE TABLE ai_service_status (
        service_id TEXT PRIMARY KEY,
        status     TEXT NOT NULL CHECK (status IN ('approved', 'not_approved')),
        note       TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        updated_by TEXT
    );
    CREATE TABLE ai_custom_services (
        service_id TEXT PRIMARY KEY,
        name       TEXT NOT NULL,
        vendor     TEXT NOT NULL DEFAULT '',
        kind       TEXT NOT NULL,
        domains    TEXT NOT NULL,
        created_at TEXT NOT NULL,
        created_by TEXT
    );
    CREATE TABLE ai_mcp_rules (
        pattern    TEXT PRIMARY KEY,
        status     TEXT NOT NULL CHECK (status IN ('approved', 'not_approved')),
        note       TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        updated_by TEXT
    );
    CREATE TABLE ai_sightings (
        kind       TEXT NOT NULL CHECK (kind IN ('service', 'mcp', 'sensitive')),
        name       TEXT NOT NULL,
        subject    TEXT NOT NULL,
        first_seen TEXT NOT NULL,
        PRIMARY KEY (kind, name, subject)
    );
    CREATE TABLE ai_watch (
        id                 INTEGER PRIMARY KEY CHECK (id = 1),
        enabled            INTEGER NOT NULL DEFAULT 0,
        include_unreviewed INTEGER NOT NULL DEFAULT 0,
        sensitive          INTEGER NOT NULL DEFAULT 1,
        target_ids         TEXT NOT NULL DEFAULT '[]',
        cursor             TEXT,
        updated_at         TEXT NOT NULL,
        updated_by         TEXT
    );
    """,
    # 31: Microsoft 365 and Anthropic API sources (ADR-0002, ADR-0015 row 10).
    _rebuild_kinds(("file", "loki", "otlp"), ("file", "loki", "otlp", "m365", "anthropic")),
    # 32: one person under several names (ADR-0018): organization domains and aliases.
    """
    CREATE TABLE identity_domains (
        domain   TEXT PRIMARY KEY,
        position INTEGER NOT NULL,
        added_by TEXT,
        added_at TEXT NOT NULL
    );
    CREATE TABLE identity_aliases (
        alias      TEXT PRIMARY KEY COLLATE NOCASE,
        person     TEXT NOT NULL,
        created_by TEXT,
        created_at TEXT NOT NULL
    );
    """,
    # 33: watched devices on the Health page (ADR-0019).
    """
    CREATE TABLE device_watches (
        device_id   TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        match       TEXT NOT NULL UNIQUE,
        silence_s   INTEGER NOT NULL CHECK (silence_s BETWEEN 300 AND 86400),
        target_ids  TEXT NOT NULL DEFAULT '[]',
        state       TEXT NOT NULL DEFAULT 'ok' CHECK (state IN ('ok', 'quiet')),
        quiet_since TEXT,
        created_by  TEXT,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    );
    """,
    # 34: allowed data levels for AI services, agent deviation alerts (ADR-0020 rows 2 to 4).
    """
    CREATE TABLE ai_service_labels (
        service_id TEXT PRIMARY KEY,
        data_level TEXT NOT NULL CHECK (data_level IN ('public', 'internal', 'confidential')),
        updated_at TEXT NOT NULL,
        updated_by TEXT
    );
    CREATE TABLE ai_agent_items (
        agent      TEXT NOT NULL,
        item_kind  TEXT NOT NULL,
        item       TEXT NOT NULL,
        first_seen TEXT NOT NULL,
        PRIMARY KEY (agent, item_kind, item)
    );
    ALTER TABLE ai_watch ADD COLUMN agents INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE ai_watch ADD COLUMN agents_checked_at TEXT;
    """,
    # 35: allow kind 'syslog', the native syslog listener (ADR-0021).
    _rebuild_kinds(
        ("file", "loki", "otlp", "m365", "anthropic"),
        ("file", "loki", "otlp", "m365", "anthropic", "syslog"),
    ),
    # 36: the read-only MCP server's settings, one row, off until an admin turns it on
    # (ADR-0003).
    """
    CREATE TABLE mcp_settings (
        id             INTEGER PRIMARY KEY CHECK (id = 1),
        enabled        INTEGER NOT NULL DEFAULT 0,
        endpoint_local INTEGER NOT NULL DEFAULT 0,
        updated_at     TEXT,
        updated_by     TEXT
    );
    """,
    # 37: log integrity (ADR-0022): the lake ledger, seals, and the audit chain.
    """
    CREATE TABLE lake_ledger (
        seq       INTEGER PRIMARY KEY AUTOINCREMENT,
        at        TEXT NOT NULL,
        op        TEXT NOT NULL CHECK (op IN ('add', 'remove', 'baseline', 'adopt')),
        path      TEXT NOT NULL,
        sha256    TEXT NOT NULL,
        size      INTEGER NOT NULL,
        reason    TEXT NOT NULL DEFAULT '',
        prev_hash TEXT NOT NULL,
        hash      TEXT NOT NULL
    );
    CREATE INDEX lake_ledger_path ON lake_ledger (path, seq);
    CREATE TRIGGER lake_ledger_no_delete BEFORE DELETE ON lake_ledger
    BEGIN SELECT RAISE(ABORT, 'the integrity ledger is append-only'); END;
    CREATE TRIGGER lake_ledger_no_update BEFORE UPDATE ON lake_ledger
    BEGIN SELECT RAISE(ABORT, 'the integrity ledger is append-only'); END;
    CREATE TABLE integrity_seals (
        seal_id     INTEGER PRIMARY KEY AUTOINCREMENT,
        at          TEXT NOT NULL,
        status      TEXT NOT NULL,
        lake_head   TEXT NOT NULL,
        lake_seq    INTEGER NOT NULL,
        audit_head  TEXT NOT NULL,
        audit_rows  INTEGER NOT NULL,
        files       INTEGER NOT NULL,
        failures    INTEGER NOT NULL,
        warnings    INTEGER NOT NULL,
        findings    TEXT NOT NULL DEFAULT '[]',
        signature   TEXT NOT NULL
    );
    CREATE TRIGGER integrity_seals_no_delete BEFORE DELETE ON integrity_seals
    BEGIN SELECT RAISE(ABORT, 'seals are append-only'); END;
    CREATE TABLE integrity_settings (
        id          INTEGER PRIMARY KEY CHECK (id = 1),
        target_ids  TEXT NOT NULL DEFAULT '[]',
        send_seals  INTEGER NOT NULL DEFAULT 0,
        updated_at  TEXT,
        updated_by  TEXT
    );
    ALTER TABLE audit_log ADD COLUMN chain_hash TEXT;
    """,
    # 38: AI call records join the integrity chain (D61), chained when completed; seals
    # record that chain's head too.
    """
    ALTER TABLE llm_calls ADD COLUMN chain_seq INTEGER;
    ALTER TABLE llm_calls ADD COLUMN chain_hash TEXT;
    CREATE UNIQUE INDEX llm_calls_chain ON llm_calls (chain_seq);
    ALTER TABLE integrity_seals ADD COLUMN llm_head TEXT NOT NULL DEFAULT '';
    ALTER TABLE integrity_seals ADD COLUMN llm_rows INTEGER NOT NULL DEFAULT 0;
    """,
    # 39: enrichment feeds (ADR-0023): one row per feed's installed file and last check,
    # and the one switch for automatic updates (off on a fresh install).
    """
    CREATE TABLE enrichment_feeds (
        feed_id       TEXT PRIMARY KEY,
        version       TEXT,
        sha256        TEXT,
        size          INTEGER NOT NULL DEFAULT 0,
        entries       INTEGER NOT NULL DEFAULT 0,
        source        TEXT CHECK (source IN ('download', 'upload')),
        installed_at  TEXT,
        checked_at    TEXT,
        error         TEXT,
        etag          TEXT,
        last_modified TEXT,
        auth_key      TEXT
    );
    CREATE TABLE enrichment_settings (
        id          INTEGER PRIMARY KEY CHECK (id = 1),
        auto_update INTEGER NOT NULL DEFAULT 0,
        updated_at  TEXT,
        updated_by  TEXT
    );
    """,
    # 40: threat intel feeds can be switched off one by one (ADR-0023 row 7).
    """
    ALTER TABLE enrichment_feeds ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;
    """,
    # 41: security review of the integrity work (D64): seals cannot be edited, and their
    # findings are signed.
    """
    ALTER TABLE integrity_seals ADD COLUMN findings_sha256 TEXT NOT NULL DEFAULT '';
    CREATE TRIGGER integrity_seals_no_update BEFORE UPDATE ON integrity_seals
    BEGIN SELECT RAISE(ABORT, 'seals cannot be changed'); END;
    """,
    # 42: one queue per model provider (ADR-0028): slots and wait budget per provider
    # (NULL: the default), and per call the time spent waiting and the busy retries. The
    # two call columns are not in the chain hash (core/chain.py), which keeps old rows valid.
    """
    ALTER TABLE llm_providers ADD COLUMN max_concurrent INTEGER
        CHECK (max_concurrent IS NULL OR max_concurrent BETWEEN 1 AND 16);
    ALTER TABLE llm_providers ADD COLUMN wait_budget_s INTEGER
        CHECK (wait_budget_s IS NULL OR wait_budget_s BETWEEN 10 AND 600);
    ALTER TABLE llm_calls ADD COLUMN queue_wait_ms INTEGER;
    ALTER TABLE llm_calls ADD COLUMN busy_retries INTEGER;
    """,
    # 43: how a schedule's Dashboard panel is shown (trial finding): width and table or bars.
    """
    ALTER TABLE schedules ADD COLUMN panel_width TEXT NOT NULL DEFAULT 'third'
        CHECK (panel_width IN ('third', 'half', 'full'));
    ALTER TABLE schedules ADD COLUMN panel_view TEXT NOT NULL DEFAULT 'table'
        CHECK (panel_view IN ('table', 'bars'));
    """,
    # 44: a run that dropped to zero right after a source's parser changed says so (F36).
    """
    ALTER TABLE schedule_runs ADD COLUMN parser_change TEXT;
    """,
    # 45: editing a schedule (F37): what changed in its definition is noted on the schedule
    # until the next run, which records it, so run history shows where the definition moved.
    """
    ALTER TABLE schedules ADD COLUMN definition_change TEXT;
    ALTER TABLE schedule_runs ADD COLUMN definition_change TEXT;
    """,
    # 46: dashboards at scale (ADR-0034). A schedule says what its headline number is; each
    # run stores it. Dashboards are objects: named, personal or shared, with panels that
    # carry section, position, and size, and flagged runs that were acknowledged. Existing
    # panels move to one "My dashboard" per owner (with the D82 width and view), and shared
    # schedules also go on one shared "Shared panels" dashboard, so nobody loses a panel.
    """
    ALTER TABLE schedules ADD COLUMN headline_kind TEXT NOT NULL DEFAULT 'rows'
        CHECK (headline_kind IN ('rows', 'sum', 'distinct', 'first'));
    ALTER TABLE schedules ADD COLUMN headline_column TEXT;
    ALTER TABLE schedules ADD COLUMN headline_label TEXT;
    ALTER TABLE schedule_runs ADD COLUMN headline TEXT;
    CREATE TABLE dashboards (
        dashboard_id TEXT PRIMARY KEY,
        name         TEXT NOT NULL,
        owner_id     TEXT NOT NULL,
        shared       INTEGER NOT NULL DEFAULT 0 CHECK (shared IN (0, 1)),
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    );
    CREATE TABLE dashboard_panels (
        dashboard_id TEXT NOT NULL REFERENCES dashboards(dashboard_id) ON DELETE CASCADE,
        schedule_id  TEXT NOT NULL REFERENCES schedules(schedule_id) ON DELETE CASCADE,
        section      TEXT NOT NULL DEFAULT '',
        position     INTEGER NOT NULL DEFAULT 0,
        size         TEXT NOT NULL DEFAULT 'third'
            CHECK (size IN ('tile', 'third', 'half', 'full')),
        view         TEXT NOT NULL DEFAULT 'table' CHECK (view IN ('table', 'bars')),
        PRIMARY KEY (dashboard_id, schedule_id)
    );
    CREATE TABLE dashboard_acks (
        dashboard_id TEXT NOT NULL REFERENCES dashboards(dashboard_id) ON DELETE CASCADE,
        schedule_id  TEXT NOT NULL REFERENCES schedules(schedule_id) ON DELETE CASCADE,
        run_id       TEXT NOT NULL,
        user_id      TEXT NOT NULL,
        acked_at     TEXT NOT NULL,
        PRIMARY KEY (dashboard_id, schedule_id)
    );
    INSERT INTO dashboards (dashboard_id, name, owner_id, shared, created_at, updated_at)
        SELECT 'mine-' || owner_id, 'My dashboard', owner_id, 0, min(created_at),
               min(created_at)
        FROM schedules GROUP BY owner_id;
    INSERT INTO dashboard_panels (dashboard_id, schedule_id, position, size, view)
        SELECT 'mine-' || owner_id, schedule_id,
               row_number() OVER (PARTITION BY owner_id ORDER BY created_at, schedule_id),
               panel_width, panel_view
        FROM schedules;
    INSERT INTO dashboards (dashboard_id, name, owner_id, shared, created_at, updated_at)
        SELECT 'shared-panels', 'Shared panels', owner_id, 1, created_at, created_at
        FROM schedules WHERE shared = 1 ORDER BY created_at, schedule_id LIMIT 1;
    INSERT INTO dashboard_panels (dashboard_id, schedule_id, position, size, view)
        SELECT 'shared-panels', schedule_id,
               row_number() OVER (ORDER BY created_at, schedule_id), panel_width, panel_view
        FROM schedules WHERE shared = 1;
    """,
    # 47: dashboard sections in a stored order (ADR-0034 layout, owner 2026-10-22). A
    # section is named per dashboard; panels name their section (empty: no section). The
    # existing sections start in the order of their first panel.
    """
    CREATE TABLE dashboard_sections (
        dashboard_id TEXT NOT NULL REFERENCES dashboards(dashboard_id) ON DELETE CASCADE,
        name         TEXT NOT NULL CHECK (name <> ''),
        position     INTEGER NOT NULL,
        PRIMARY KEY (dashboard_id, name)
    );
    INSERT INTO dashboard_sections (dashboard_id, name, position)
        SELECT dashboard_id, section,
               row_number() OVER (PARTITION BY dashboard_id ORDER BY min(position), section)
        FROM dashboard_panels WHERE section <> ''
        GROUP BY dashboard_id, section;
    """,
    # 48: alert items, one queue with Close, reopen, and mutes (ADR-0037). Each schedule's
    # latest flagged run becomes an item, closed when a dashboard had acknowledged it (the
    # Needs attention strip as it stood), so nothing open is lost or reopened.
    """
    CREATE TABLE alert_items (
        item_id      TEXT PRIMARY KEY,
        kind         TEXT NOT NULL CHECK (kind IN ('schedule', 'rule', 'ai_watch', 'gap')),
        subject      TEXT NOT NULL,
        ref_id       TEXT,
        title        TEXT NOT NULL,
        detail       TEXT NOT NULL DEFAULT '',
        why          TEXT,
        count        INTEGER,
        sources      TEXT NOT NULL DEFAULT '[]',
        owner_id     TEXT,
        shared       INTEGER NOT NULL DEFAULT 1 CHECK (shared IN (0, 1)),
        range_start  TEXT,
        range_end    TEXT,
        created_at   TEXT NOT NULL,
        state        TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
        closed_at    TEXT,
        closed_by    TEXT,
        close_reason TEXT CHECK (close_reason IN
            ('true_positive', 'benign', 'false_positive', 'follow_up', 'muted')),
        note         TEXT,
        resolved     TEXT
    );
    CREATE UNIQUE INDEX alert_items_ref ON alert_items (kind, ref_id) WHERE ref_id IS NOT NULL;
    CREATE INDEX alert_items_state ON alert_items (state, created_at);
    CREATE TABLE alert_item_history (
        item_id TEXT NOT NULL REFERENCES alert_items(item_id),
        at      TEXT NOT NULL,
        user_id TEXT,
        action  TEXT NOT NULL CHECK (action IN ('close', 'reopen')),
        reason  TEXT,
        note    TEXT
    );
    CREATE INDEX alert_item_history_item ON alert_item_history (item_id, at);
    CREATE TABLE alert_mutes (
        mute_id    TEXT PRIMARY KEY,
        kind       TEXT NOT NULL,
        subject    TEXT NOT NULL,
        title      TEXT NOT NULL,
        until      TEXT NOT NULL,
        created_by TEXT,
        created_at TEXT NOT NULL,
        ended_at   TEXT,
        ended_by   TEXT
    );
    CREATE INDEX alert_mutes_subject ON alert_mutes (kind, subject, until);
    INSERT INTO alert_items (item_id, kind, subject, ref_id, title, why, count, sources,
        owner_id, shared, range_start, range_end, created_at, state, closed_at, closed_by,
        close_reason, note)
    SELECT 'migrated-' || r.run_id,
           CASE s.kind WHEN 'rule' THEN 'rule' ELSE 'schedule' END,
           CASE s.kind WHEN 'rule' THEN s.target_id ELSE s.schedule_id END,
           r.run_id, s.name, r.flag_reason, r.row_count, r.sources_in_scope, s.owner_id,
           s.shared, r.range_start, r.range_end, r.started_at,
           CASE WHEN a.acked_at IS NULL THEN 'open' ELSE 'closed' END,
           a.acked_at, a.user_id,
           CASE WHEN a.acked_at IS NULL THEN NULL ELSE 'benign' END,
           CASE WHEN a.acked_at IS NULL THEN NULL
                ELSE 'Acknowledged before Close existed' END
    FROM schedule_runs r
    JOIN schedules s ON s.schedule_id = r.schedule_id
    LEFT JOIN (SELECT schedule_id, run_id, min(acked_at) AS acked_at, min(user_id) AS user_id
               FROM dashboard_acks GROUP BY schedule_id, run_id) a
        ON a.schedule_id = r.schedule_id AND a.run_id = r.run_id
    WHERE r.flagged = 1 AND r.status = 'ok'
      AND r.started_at = (SELECT max(started_at) FROM schedule_runs x
                          WHERE x.schedule_id = r.schedule_id AND x.flagged = 1);
    INSERT INTO alert_item_history (item_id, at, user_id, action, reason, note)
    SELECT item_id, closed_at, closed_by, 'close', close_reason, note
    FROM alert_items WHERE state = 'closed';
    """,
    # 49: a severity on alert items (ADR-0035 row 11): AI Watch items are high when a
    # service that is not approved is used by more than one person, or for sensitive data.
    """
    ALTER TABLE alert_items ADD COLUMN severity TEXT CHECK (severity IN ('high', 'medium'));
    """,
    # 50: when this server first loaded each template version (F66 release safety): the day
    # a changed mapping starts, since stored events keep the mapping they were parsed with.
    """
    CREATE TABLE template_versions (
        template_id     TEXT NOT NULL,
        version         TEXT NOT NULL,
        first_loaded_at TEXT NOT NULL,
        PRIMARY KEY (template_id, version)
    );
    """,
    # 51: the optional install name shown in the top bar to signed-in people (ADR-0038
    # nav pass 2). One row; empty name means none.
    """
    CREATE TABLE install_settings (
        id         INTEGER PRIMARY KEY CHECK (id = 1),
        name       TEXT NOT NULL DEFAULT '',
        updated_at TEXT,
        updated_by TEXT
    );
    """,
    # 52: approved countries and internal networks (ADR-0038 edits 1 and 10). JSON lists;
    # NULL internal networks means the private defaults, never saved by an admin.
    """
    ALTER TABLE install_settings ADD COLUMN approved_countries TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE install_settings ADD COLUMN internal_networks TEXT;
    ALTER TABLE install_settings ADD COLUMN places_updated_at TEXT;
    """,
    # 53: named ingest tokens per deployment (owner, 2026-10-29): several per OTLP source,
    # each revocable alone. The hash finds the token; the sealed copy (install key) lets a
    # later download carry the same token without ever showing it. Hosts that sent with it.
    """
    CREATE TABLE otlp_tokens (
        token_id     TEXT PRIMARY KEY,
        source_id    TEXT NOT NULL,
        name         TEXT NOT NULL,
        prefix       TEXT NOT NULL,
        token_hash   TEXT NOT NULL UNIQUE,
        sealed       TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        created_by   TEXT,
        revoked_at   TEXT,
        revoked_by   TEXT,
        last_used_at TEXT
    );
    CREATE INDEX otlp_tokens_source ON otlp_tokens (source_id);
    CREATE TABLE otlp_token_hosts (
        token_id  TEXT NOT NULL,
        host      TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        PRIMARY KEY (token_id, host)
    );
    """,
    # 54: when a check last found a feed's content current (F67): an unchanged list (304
    # Not Modified, or this month's edition already installed) is up to date as of then.
    """
    ALTER TABLE enrichment_feeds ADD COLUMN confirmed_at TEXT;
    """,
    # 55: the built-in refused-credentials detection (ADR-0040), on by default (owner).
    """
    ALTER TABLE install_settings ADD COLUMN refusal_alert INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE install_settings ADD COLUMN refusal_threshold INTEGER NOT NULL DEFAULT 10;
    """,
    # 56: AI inventory exclusions (ADR-0038 row 21): who excluded an item, when, and why.
    """
    CREATE TABLE ai_inventory_exclusions (
        item_type   TEXT NOT NULL,
        item_key    TEXT NOT NULL,
        reason      TEXT NOT NULL,
        excluded_by TEXT NOT NULL,
        excluded_at TEXT NOT NULL,
        PRIMARY KEY (item_type, item_key)
    );
    """,
    # 57: the people and devices an alert is about (ADR-0038 rows 27 and 28), as JSON lists
    # taken from the rows that fired; items raised before this have none.
    """
    ALTER TABLE alert_items ADD COLUMN people TEXT;
    ALTER TABLE alert_items ADD COLUMN devices TEXT;
    """,
    # 58: the live search time limit (ADR-0036 row 5), one setting for every role.
    """
    ALTER TABLE install_settings ADD COLUMN live_limit_minutes INTEGER NOT NULL DEFAULT 30;
    """,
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
    _alert_groups,
    # 62: the close reason `superseded`, for alerts a rule change retired (D213).
    _alert_superseded,
    # 63: allow kind 'proxmox', the guest inventory connector (ADR-0045).
    _rebuild_kinds(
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
    _rebuild_kinds(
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
)


def _statements(script: str) -> Iterator[str]:
    """Split a migration into complete statements (trigger bodies stay whole)."""
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                yield buf
            buf = ""
    if buf.strip():
        yield buf  # an incomplete tail: let SQLite report the error


class MetaDB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        # Re-entrant: a nested connect() in the same thread (a bug) then fails fast on
        # SQLite's busy timeout instead of deadlocking the server.
        self._lock = threading.RLock()
        self._migrate()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """A short-lived connection; commits on success, rolls back on error."""
        with self._lock:
            con = sqlite3.connect(self._path, timeout=5)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys = ON")
            # With the write-ahead log, NORMAL syncs at checkpoints, not on every commit:
            # the database cannot be corrupted, and only a power loss or OS crash (not a
            # server crash) can drop the last commits (D145).
            con.execute("PRAGMA synchronous = NORMAL")
            # REPLACE then fires DELETE triggers too (append-only tables stay append-only).
            con.execute("PRAGMA recursive_triggers = ON")
            try:
                yield con
                con.commit()
            except BaseException:
                con.rollback()
                raise
            finally:
                con.close()

    def _migrate(self) -> None:
        """Apply pending migrations in one write transaction, one starting process at a
        time (a lock file beside the database): switching to the write-ahead log needs the
        database to itself, and a second process inside its own BEGIN IMMEDIATE at that
        moment made one of them fail with "database is locked" (CI, 2026-11-21).

        BEGIN IMMEDIATE takes SQLite's write lock before reading which versions are done,
        so a second process starting at the same moment waits and then finds nothing left
        to do. Statements run one by one inside the transaction (executescript would commit
        first), so a failure rolls everything back instead of leaving half a migration.
        """
        with open(self._path.with_name(self._path.name + ".migrate.lock"), "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)  # released when the file closes
            self._migrate_locked()

    def _migrate_locked(self) -> None:
        con = sqlite3.connect(self._path, timeout=60, isolation_level=None)
        try:
            # Off (the default) so a table rebuild cannot cascade; it cannot change inside
            # the transaction, so it is set first.
            con.execute("PRAGMA foreign_keys = OFF")
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)"
            )
            done = {r[0] for r in con.execute("SELECT version FROM schema_migrations")}
            # A newer version migrated this database and this one was started on it (a
            # rollback). Migrations are additive, so the newer tables and columns are left
            # alone and come back into use on roll-forward (docs/install/team-vm.md).
            newer = [v for v in done if v > len(MIGRATIONS)]
            if newer:
                log.warning(
                    "meta.schema_newer",
                    known=len(MIGRATIONS),
                    database=max(newer),
                    newer=len(newer),
                )
            for version, script in enumerate(MIGRATIONS, start=1):
                if version in done:
                    continue
                if callable(script):
                    script(con)
                else:
                    for statement in _statements(script):
                        con.execute(statement)
                con.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
            con.execute("COMMIT")
            # Write-ahead log (stored in the file, so set once): readers never wait for a
            # writer, and a commit appends to the log instead of syncing a rollback journal
            # and the database (owner re-time, 2026-11-01: a cached page's audit row took
            # 73 to 660 ms on networked storage). Backups use SQLite's online backup, which
            # includes the log (D145).
            con.execute("PRAGMA journal_mode = WAL")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()
