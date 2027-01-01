"""The record of every copy of a Library file on the owner's storage (docs/design/LIBRARY_STORAGE.md, 4.2).

One row per upload, written before anything is sent, with a new object key each time. Only the functions here change the
rows, and each is one step of the model in ``docs/design/library-storage-tla``. Nothing here touches a file or a storage.
Whether a file is in the media folder is not recorded: the folder alone knows that.

The record has a database file of its own. A delete marks the copies while its caller may hold a write transaction on the
job database (``MediaInputLedger.discard_unheld``), and a second writer there would wait for itself.
"""
from __future__ import annotations

import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gateway import private_io

DDL = """
CREATE TABLE IF NOT EXISTS library_copies (
  key TEXT PRIMARY KEY,
  library_id TEXT NOT NULL,
  name TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL,
  modified_ns INTEGER NOT NULL,
  clean_version INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('sending', 'stored', 'retiring')),
  created_at REAL NOT NULL,
  proven_at REAL,
  last_sent_at REAL,
  tries INTEGER NOT NULL DEFAULT 0, next_try_at REAL NOT NULL DEFAULT 0, error TEXT
);
CREATE INDEX IF NOT EXISTS library_copies_name ON library_copies(name, state);
"""


LATE_S = 86400      # a request that was sent can still arrive for this long


@dataclass(frozen=True)
class Copy:
    key: str
    library_id: str
    name: str
    sha256: str
    size: int
    modified_ns: int        # of the local file these bytes were read from; a file with this size and time is not read again
    clean_version: int
    state: str
    created_at: float
    proven_at: float | None
    last_sent_at: float | None
    tries: int
    next_try_at: float
    error: str | None


class LibraryCopies:
    def __init__(self, db_path: Path, *, clock: Callable[[], float] = time.time,
                 new_key: Callable[[], str] = lambda: secrets.token_hex(16)) -> None:
        self._path = db_path
        self._clock = clock
        self._key = new_key
        self._lock = threading.Lock()
        private_io.prepare_private_database(db_path)
        # Only this connection measures data_version; every write, including ours,
        # goes through another connection. Keep it out of transactions.
        self._watch = self._connect()
        self._watch.execute("PRAGMA journal_mode=WAL")
        self._watch.executescript(DDL)
        self._seen: tuple[int, str] | None = None
        self._stored: dict[str, Copy] = {}
        self._digests: dict[str, str] = {}

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=5, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        # A committed intent must survive a power cut before its PUT can escape.
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except BaseException:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    def close(self) -> None:
        with self._lock:
            self._watch.close()

    def plan(self, library_id: str, name: str, sha256: str, size: int, *, modified_ns: int, clean_version: int) -> Copy | None:
        """The row of a new upload, or None when these bytes are already copied or on their way."""
        with self._connection(write=True) as conn:
            if conn.execute(
                "UPDATE library_copies SET modified_ns=?,clean_version=? WHERE name=? AND library_id=? AND sha256=? "
                "AND state IN ('sending','stored')", (modified_ns, clean_version, name, library_id, sha256),
            ).rowcount:
                return None
            key = f"files/{self._key()}{Path(name).suffix}"
            # Preserve generation order even if the wall clock moves backwards.
            last = conn.execute("SELECT MAX(created_at) FROM library_copies WHERE name=?", (name,)).fetchone()[0]
            created = max(self._clock(), last) if last is not None else self._clock()
            conn.execute(
                "INSERT INTO library_copies(key,library_id,name,sha256,size,modified_ns,clean_version,state,created_at)"
                " VALUES(?,?,?,?,?,?,?,'sending',?)",
                (key, library_id, name, sha256, size, modified_ns, clean_version, created),
            )
            return Copy(**conn.execute("SELECT * FROM library_copies WHERE key=?", (key,)).fetchone())

    def sent(self, key: str) -> bool:
        """An upload is about to start, the first or a repair of a stored copy. From now on its bytes may arrive for a
        while, whatever happens here. False: the file was deleted since, so nothing may be sent."""
        with self._connection(write=True) as conn:
            return bool(conn.execute(
                "UPDATE library_copies SET last_sent_at=? WHERE key=? AND state IN ('sending','stored')",
                (self._clock(), key)).rowcount)

    def failed(self, key: str, error: str | None, *, retry_after: float) -> None:
        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE library_copies SET tries=tries+1,error=?,next_try_at=? WHERE key=?",
                (error, self._clock() + retry_after, key),
            )

    def prove(self, key: str, *, sha256: str, size: int) -> bool:
        """The storage holds these bytes. Older copies of the same file on this storage are retired with it."""
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT rowid,library_id,name,created_at FROM library_copies "
                "WHERE key=? AND state='sending' AND sha256=? AND size=?",
                (key, sha256, size),
            ).fetchone()
            if row is None:
                return False
            self._count(conn, key, row)
            return True

    def _count(self, conn: sqlite3.Connection, key: str, row: sqlite3.Row) -> None:
        conn.execute("UPDATE library_copies SET state='stored',proven_at=?,error=NULL,next_try_at=0 WHERE key=?",
                     (self._clock(), key))
        conn.execute(
            "UPDATE library_copies SET state='retiring',next_try_at=0 WHERE name=? AND library_id=? AND state!='retiring' "
            "AND (created_at < ? OR (created_at=? AND rowid < ?))",
            (row["name"], row["library_id"], row["created_at"], row["created_at"], row["rowid"]))

    def give_up(self, key: str) -> None:
        """The bytes of this upload are no longer in the folder."""
        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE library_copies SET state='retiring',next_try_at=0 WHERE key=? AND state='sending'", (key,),
            )

    def retire_name(self, name: str) -> int:
        """The file is being deleted: every copy of it, on any storage, is to go."""
        with self._connection(write=True) as conn:
            return conn.execute("UPDATE library_copies SET state='retiring', next_try_at=0 "
                                "WHERE name=? AND state!='retiring'", (name,)).rowcount

    def stored(self, library_id: str, name: str) -> Copy | None:
        """The newest proven copy, read from the database now."""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM library_copies WHERE name=? AND library_id=? AND state='stored' "
                "ORDER BY created_at DESC,rowid DESC LIMIT 1", (name, library_id),
            ).fetchone()
            return Copy(**row) if row is not None else None

    def stored_names(self, library_id: str) -> dict[str, Copy]:
        """The newest proven copy of every file, by name. Kept in memory until the table changes: a Library list asks for
        thousands. The caller must not change it."""
        return self._view(library_id)[0]

    def stored_digests(self, library_id: str) -> dict[str, str]:
        """The stored file name for each public digest."""
        return self._view(library_id)[1]

    def _view(self, library_id: str) -> tuple[dict[str, Copy], dict[str, str]]:
        with self._lock:
            now = (self._changes(), library_id)     # read first: a change during the query below is seen the next time
            if now != self._seen:
                self._stored = self._newest(library_id, ("stored",))
                self._digests = {name.partition(".")[0]: name for name in sorted(self._stored, reverse=True)}
                self._seen = now
            return self._stored, self._digests

    def current(self, library_id: str) -> dict[str, Copy]:
        """The newest copy of every file that is proven or on its way."""
        return self._newest(library_id, ("sending", "stored"))

    def _newest(self, library_id: str, states: tuple[str, ...]) -> dict[str, Copy]:
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM library_copies WHERE library_id=? AND state IN ({','.join('?' * len(states))}) "
                "ORDER BY created_at,rowid", (library_id, *states))
            return {row["name"]: Copy(**row) for row in rows}      # the last one of a name wins

    def due(self, library_id: str, state: str, *, limit: int) -> list[Copy]:
        with self._connection() as conn:
            return [Copy(**row) for row in conn.execute(
                "SELECT * FROM library_copies WHERE library_id=? AND state=? AND next_try_at<=? "
                "ORDER BY created_at,rowid LIMIT ?", (library_id, state, self._clock(), max(0, limit)),
            )]

    def adopt(self, library_id: str, rows: Iterable[Mapping[str, Any]]) -> None:
        """Learn from the manifest of a storage what this table does not know. The manifest is written after the table, so
        a key that is not here means that the table is the older of the two (it is new, or came from a backup), and the
        listed copy counts. A key that is here means that the table was there when that copy was made: what it says since
        (replaced, deleted) stands, for the manifest can be some minutes behind. Only a proof can be news then. The cleaner
        of this installation has passed no copy that it did not know (version 0)."""
        now = self._clock()
        with self._connection(write=True) as conn:
            for row in rows:
                known = conn.execute("SELECT rowid,* FROM library_copies WHERE key=?", (row["key"],)).fetchone()
                if known is not None:
                    if (known["state"], known["library_id"], known["sha256"]) == ("sending", library_id, row["sha256"]):
                        self._count(conn, row["key"], known)
                    continue
                at = conn.execute("SELECT MAX(created_at) FROM library_copies WHERE name=?", (row["name"],)).fetchone()[0]
                conn.execute(
                    "INSERT INTO library_copies(key,library_id,name,sha256,size,modified_ns,clean_version,state,created_at,proven_at,"
                    "last_sent_at) VALUES(:key,:library_id,:name,:sha256,:size,:modified_ns,0,'stored',:at,:now,:now)",
                    {**row, "library_id": library_id, "at": max(now, (at or 0) + 0.001), "now": now})
                conn.execute(
                    "UPDATE library_copies SET state='retiring',next_try_at=0 WHERE name=? AND library_id=? AND key!=? "
                    "AND state!='retiring'", (row["name"], library_id, row["key"]))

    def forget(self, key: str, *, wait_s: float = LATE_S) -> bool:
        """Call only after the storage confirmed absence, and no upload can still arrive."""
        with self._connection(write=True) as conn:
            return bool(conn.execute(
                "DELETE FROM library_copies WHERE key=? AND state='retiring' "
                "AND (last_sent_at IS NULL OR last_sent_at<?)",
                (key, self._clock() - wait_s),
            ).rowcount)

    def by_key(self, library_id: str) -> dict[str, Copy]:
        """Every object on this storage that the table knows, in any state."""
        with self._connection() as conn:
            return {row["key"]: Copy(**row) for row in conn.execute(
                "SELECT * FROM library_copies WHERE library_id=? ORDER BY created_at,rowid", (library_id,))}

    def library_ids(self) -> set[str]:
        """Every storage this installation ever copied to and still has a record of."""
        with self._connection() as conn:
            return {row[0] for row in conn.execute("SELECT DISTINCT library_id FROM library_copies")}

    def changes(self) -> int:
        """A number that differs after any commit to the database, by this process or another. Only for comparing."""
        with self._lock:
            return self._changes()

    def _changes(self) -> int:
        return self._watch.execute("PRAGMA data_version").fetchone()[0]
