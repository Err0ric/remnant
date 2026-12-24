"""A data folder that was copied (a file-level restore, a Docker volume copied back, a move
to another folder) keeps its spool files' read positions: a spool file is the server's own,
known by its source and file name and checked by content, never by inode number or folder.
Before, the copy's new inode numbers sent the current hour's spool files back to their
start and every event in them was stored twice."""

import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.ingest.listener import spool_record
from app.ingest.sources import SourceConfig, SourceStore, spool_name
from app.ingest.watcher import IngestService
from app.meta.db import MetaDB
from tests.integration.test_sources import NOW, count, env  # noqa: F401

KINDS = ("otlp", "browser", "syslog")


def _service(data: Path) -> IngestService:
    meta = MetaDB(data / "meta.sqlite")
    store = SourceStore(meta, allowed_roots=[], spool_root=data / "spool")
    return IngestService(store, meta, data / "lake", clock=lambda: NOW)


def _add(svc: IngestService, kind: str) -> None:
    more: dict[str, Any] = {"format": "json"}
    if kind == "syslog":
        more = {"format": "syslog", "syslog": {"port": 5514}}
    svc._sources.add(SourceConfig(source_id="pushed", kind=kind, **more))  # type: ignore[arg-type]


def _spool(data: Path, kind: str, name: str | None = None) -> Path:
    folder = data / "spool" / "pushed"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / (name or spool_name(NOW, kind))


def _append(path: Path, kind: str, *messages: str) -> None:
    with path.open("ab") as fh:
        for m in messages:
            if kind == "syslog":
                line = f"<38>Oct 10 11:59:01 bastion sshd[7]: {m}".encode()
                fh.write(spool_record(line, "192.0.2.7", False))
            else:
                fh.write(b'{"message": "%s"}\n' % m.encode())


def _warnings(svc: IngestService) -> tuple[Any, ...]:
    return tuple(svc.status()["pushed"].warnings)


def _copy(data: Path, new: Path, same_path: bool) -> Path:
    """Copy the data folder file by file, so every file has a new inode number: to another
    folder, or back under the folder's own path (a volume restored in place)."""
    shutil.copytree(data, new)
    if not same_path:
        return new
    data.rename(data.with_name("before"))  # kept, so no inode number is given out again
    new.rename(data)
    return data


@pytest.mark.parametrize("same_path", [True, False])
@pytest.mark.parametrize("kind", KINDS)
def test_a_copied_data_folder_does_not_store_the_hour_twice(
    env: dict[str, Path],  # noqa: F811
    kind: str,
    same_path: bool,
) -> None:
    data = env["data"]
    svc = _service(data)
    _add(svc, kind)
    _append(_spool(data, kind), kind, "one", "two")
    assert svc.run_once() == 2
    before = _spool(data, kind).stat().st_ino

    env["data"] = _copy(data, env["root"] / "restored", same_path)
    assert _spool(env["data"], kind).stat().st_ino != before
    again = _service(env["data"])
    assert again.run_once() == 0  # was 2: the hour read again
    assert count(env) == 2
    assert _warnings(again) == ()
    _append(_spool(env["data"], kind), kind, "three")
    assert again.run_once() == 1 and again.run_once() == 0
    assert count(env) == 3
    with sqlite3.connect(env["data"] / "meta.sqlite") as con:  # one record, the copy's own
        for table in ("checkpoints", "file_positions"):
            rows = con.execute(f"SELECT path FROM {table}").fetchall()
            assert rows in ([], [(str(_spool(env["data"], kind)),)]), table


@pytest.mark.parametrize("kind", KINDS)
def test_a_copied_older_hour_that_was_read_is_still_removed(
    env: dict[str, Path],  # noqa: F811
    kind: str,
) -> None:
    """A file of an hour that is over, read to its end and copied before it was deleted:
    not read again, and deleted as usual (it would count against the spool limit for ever)."""
    data = env["data"]
    svc = _service(data)
    _add(svc, kind)
    name = spool_name(NOW, kind)
    _append(_spool(data, kind), kind, "one", "two")
    assert svc.run_once() == 2
    new = _copy(data, env["root"] / "restored", same_path=False)
    old_hour = _spool(new, kind, "2026101011" + name[10:])
    _spool(new, kind).rename(old_hour)
    with sqlite3.connect(new / "meta.sqlite") as con:  # as if read under the older name
        for table in ("checkpoints", "file_positions"):
            con.execute(
                f"UPDATE {table} SET path = ?",
                (str(_spool(data, kind, old_hour.name)),),
            )
    env["data"] = new
    assert _service(new).run_once() == 0
    assert count(env) == 2 and not old_hour.exists()
    with sqlite3.connect(new / "meta.sqlite") as con:
        for table in ("checkpoints", "file_positions"):
            assert con.execute(f"SELECT path FROM {table}").fetchall() == [], table


@pytest.mark.parametrize("kind", KINDS)
def test_a_new_file_under_a_known_name_and_inode_is_read_from_its_start(
    env: dict[str, Path],  # noqa: F811
    kind: str,
) -> None:
    """`app-admin restore` brings the database back without the spool. A file the server
    then starts under a name the database knows, even with the inode number the old one
    had (pinned here by refilling the file in place), has other content: all of it is
    read. The syslog spool, matched by inode alone, skipped the first records."""
    data = env["data"]
    svc = _service(data)
    _add(svc, kind)
    f = _spool(data, kind)
    _append(f, kind, "one", "two")
    assert svc.run_once() == 2
    inode = f.stat().st_ino
    f.write_bytes(b"")
    _append(f, kind, "three", "four", "five")
    assert f.stat().st_ino == inode
    assert _service(data).run_once() == 3
    assert count(env) == 5


@pytest.mark.parametrize("kind", KINDS)
def test_copies_that_got_each_others_inode_numbers_are_not_read_again(
    env: dict[str, Path],  # noqa: F811
    kind: str,
) -> None:
    """Two spool files with a record each, copied so that each copy has the number the
    other file's record is under: a record is found by file name, never by number."""
    data = env["data"]
    svc = _service(data)
    _add(svc, kind)
    name = spool_name(NOW, kind)
    later = "2026101013" + name[10:]
    _append(_spool(data, kind), kind, "one", "two")
    _append(_spool(data, kind, later), kind, "three", "four", "five")
    assert svc.run_once() == 5
    new = _copy(data, env["root"] / "restored", same_path=False)
    a, b = _spool(new, kind).stat().st_ino, _spool(new, kind, later).stat().st_ino
    with sqlite3.connect(new / "meta.sqlite") as con:
        for table in ("checkpoints", "file_positions"):
            for (path,) in con.execute(f"SELECT path FROM {table}").fetchall():
                con.execute(
                    f"UPDATE {table} SET inode = ? WHERE path = ?",
                    (b if path.endswith(name) else a, path),
                )
    env["data"] = new
    again = _service(new)
    assert again.run_once() == 0
    _append(_spool(new, kind), kind, "six")
    _append(_spool(new, kind, later), kind, "seven")
    assert again.run_once() == 2 and _service(new).run_once() == 0
    assert count(env) == 7 and _warnings(again) == ()


@pytest.mark.parametrize("kind", KINDS)
def test_a_moved_data_folder_reads_on_and_removes_what_it_read(
    env: dict[str, Path],  # noqa: F811
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The folder renamed on the same disk (same inode numbers, another path), with a file
    of an hour that is over, read but not yet removed: nothing is read again, the file is
    removed as usual, and no row of the old path is left."""
    data = env["data"]
    svc = _service(data)
    _add(svc, kind)
    name = spool_name(NOW, kind)
    old_hour = "2026101011" + name[10:]
    _append(_spool(data, kind, old_hour), kind, "one", "two")
    _append(_spool(data, kind), kind, "three")
    with monkeypatch.context() as m:  # stopped after the read, before the removal
        m.setattr(IngestService, "_drop_read_spool", lambda self, source, paths: paths)
        assert svc.run_once() == 3
    new = env["root"] / "moved"
    data.rename(new)
    env["data"] = new
    again = _service(new)
    assert again.run_once() == 0
    assert count(env) == 3 and not _spool(new, kind, old_hour).exists()
    _append(_spool(new, kind), kind, "four")
    assert again.run_once() == 1 and _warnings(again) == ()
    with sqlite3.connect(new / "meta.sqlite") as con:
        for table in ("checkpoints", "file_positions"):
            rows = con.execute(f"SELECT path FROM {table}").fetchall()
            assert rows == [(str(_spool(new, kind)),)], table


@pytest.mark.parametrize("kind", KINDS)
def test_a_checkpoint_from_before_is_used_by_inode_and_gets_its_content_check(
    env: dict[str, Path],  # noqa: F811
    kind: str,
) -> None:
    """The update: a row an earlier version saved has no content check. It is still used
    for the file it names, and has the check after one pass, with nothing read twice."""
    data = env["data"]
    svc = _service(data)
    _add(svc, kind)
    f = _spool(data, kind)
    _append(f, kind, "one", "two")
    assert svc.run_once() == 2
    with sqlite3.connect(data / "meta.sqlite") as con:
        con.execute("UPDATE checkpoints SET content_digest = NULL")
    assert _service(data).run_once() == 0
    with sqlite3.connect(data / "meta.sqlite") as con:
        (row,) = con.execute("SELECT inode, offset, content_digest FROM checkpoints").fetchall()
    assert row[:2] == (f.stat().st_ino, f.stat().st_size) and row[2]  # the way back still reads
    env["data"] = _copy(data, env["root"] / "restored", same_path=True)
    assert _service(env["data"]).run_once() == 0
    assert count(env) == 2
