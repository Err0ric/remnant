"""Meta database migrations that are functions: each rebuilds a table to change a CHECK."""

import sqlite3
from collections.abc import Callable


def _rebuild(con: sqlite3.Connection, table: str, old: str, new: str, missing: str) -> None:
    """Rebuild `table` from its own current definition with `old`, found in it exactly once,
    replaced by `new`; when it is not, fail with `missing`."""
    (table_sql,) = con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if table_sql.count(old) != 1:
        raise sqlite3.DatabaseError(missing)
    extras = [
        r[0]
        for r in con.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = ?"
            " AND type IN ('index', 'trigger') AND sql IS NOT NULL",
            (table,),
        )
    ]
    head = table_sql.index("(")
    con.execute(f"CREATE TABLE {table}_new " + table_sql[head:].replace(old, new))
    con.execute(f"INSERT INTO {table}_new SELECT * FROM {table}")  # noqa: S608  # a table named here
    con.execute(f"DROP TABLE {table}")
    con.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
    for sql in extras:
        con.execute(sql)


def rebuild_kinds(
    old: tuple[str, ...], new: tuple[str, ...]
) -> Callable[[sqlite3.Connection], None]:
    """A migration that widens the sources.kind CHECK. The CHECK was added as a column
    constraint (migration 23), which SQLite cannot change in place, so the table is rebuilt
    from its own current definition: same columns, rows, indexes, and triggers."""

    def _quoted(kinds: tuple[str, ...]) -> str:
        return "CHECK (kind IN (" + ", ".join(f"'{k}'" for k in kinds) + "))"

    def migrate(con: sqlite3.Connection) -> None:
        missing = "sources.kind constraint not found where expected"
        _rebuild(con, "sources", _quoted(old), _quoted(new), missing)

    return migrate


OLD_REASONS = "('true_positive', 'benign', 'false_positive', 'follow_up', 'muted')"
NEW_REASONS = (
    "('true_positive', 'benign', 'false_positive', 'follow_up', 'muted',"
    " 'expected', 'approved', 'resolved', 'merged')"
)
SUPERSEDED_REASONS = NEW_REASONS[:-1] + ", 'superseded')"
_REASON_MISSING = "alert_items.close_reason constraint not found"


def alert_groups(con: sqlite3.Connection) -> None:
    """Migration 61 (ADR-0043): alert items gain their group (entity, rule, day), when the
    last repeat came, and the list of changes; the close reasons gain Expected, Approved,
    Resolved, and Merged. The reason CHECK is a column constraint, so the table is rebuilt
    from its own definition (same rows, indexes); stored reasons are kept as they were."""
    _rebuild(con, "alert_items", OLD_REASONS, NEW_REASONS, _REASON_MISSING)
    for col in (
        "entity TEXT", "rule TEXT", "day TEXT", "last_seen TEXT", "changes TEXT",
        "resolved_at TEXT",
    ):  # fmt: skip
        con.execute(f"ALTER TABLE alert_items ADD COLUMN {col}")
    con.execute(
        "CREATE UNIQUE INDEX alert_items_group ON alert_items (kind, entity, rule, day)"
        " WHERE state = 'open' AND entity IS NOT NULL"
    )


def alert_superseded(con: sqlite3.Connection) -> None:
    """Migration 62 (D213): the close reason `superseded`, for open alerts the current rules
    would no longer raise, closed by the server on upgrade. The reason CHECK is a column
    constraint, so the table is rebuilt from its own definition (same rows, indexes)."""
    _rebuild(con, "alert_items", NEW_REASONS, SUPERSEDED_REASONS, _REASON_MISSING)
