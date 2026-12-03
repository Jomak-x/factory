"""Read a stopped SQLite database without changing its durable files."""

from contextlib import closing, contextmanager
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory


@contextmanager
def read_stopped_database(database):
    """The caller must hold exclusive access to the database and its journals."""
    database = Path(database).resolve()
    journals = [database.with_name(database.name + suffix) for suffix in ("-journal", "-wal")]
    journals = [path for path in journals if path.exists()]
    if not journals:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
            yield connection
        return

    # SQLite must recover a hot journal and can rebuild a WAL index from the WAL file.
    with TemporaryDirectory(prefix="factory-sqlite-") as scratch:
        for source in (database, *journals):
            shutil.copyfile(source, Path(scratch) / source.name)
        snapshot = Path(scratch) / database.name
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=rw", uri=True)) as connection:
            yield connection
