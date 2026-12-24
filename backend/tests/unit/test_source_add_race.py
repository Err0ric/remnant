"""Two writers adding one source id at one moment: one adds it, the other gets the typed
"already exists" error, never a database error. Each writer has its own MetaDB, as two
processes on one data folder do (one MetaDB already runs its writes one at a time)."""

import threading
from pathlib import Path

from app.core.errors import SourceRejectedError
from app.ingest.sources import SourceConfig, SourceStore
from app.meta.db import MetaDB

TRIALS = 40  # before the fix about one trial in three failed with IntegrityError


def _race(folder: Path) -> list[str]:
    folder.mkdir()
    log = folder / "a.log"
    log.write_text("x\n")
    stores = [SourceStore(MetaDB(folder / "meta.sqlite"), [folder]) for _ in range(2)]
    barrier = threading.Barrier(2)
    out: list[str] = []

    def add(store: SourceStore) -> None:
        barrier.wait()
        try:
            store.add(SourceConfig(source_id="files", format="json", path=str(log)))
            out.append("added")
        except SourceRejectedError as e:
            out.append(str(e))
        except Exception as e:  # the fault: any other error is a 500
            out.append(type(e).__name__)

    threads = [threading.Thread(target=add, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(out)


def test_two_writers_adding_one_id_get_one_source_and_the_typed_error(tmp_path: Path) -> None:
    for i in range(TRIALS):
        assert _race(tmp_path.resolve() / f"t{i}") == [
            "A source named files already exists",
            "added",
        ]
