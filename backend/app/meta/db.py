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

from app.meta.migrations_1_to_58 import MIGRATIONS_1_TO_58
from app.meta.migrations_59_on import MIGRATIONS_59_ON

log = structlog.get_logger(__name__)

Migration = str | Callable[[sqlite3.Connection], None]

MIGRATIONS: tuple[Migration, ...] = (*MIGRATIONS_1_TO_58, *MIGRATIONS_59_ON)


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
