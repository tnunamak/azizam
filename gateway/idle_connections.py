"""Keep SQLite's write-ahead log of a busy store open, so a write does not pay for closing it.

Every store operation opens its own connection. When the last connection to a file closes, SQLite copies the log back
into the file, syncs the disk and deletes the log: about 60 ms, three times in each chat. While the gateway serves, one
idle connection for each file makes sure that no operation is the last.

The idle connection does no work and holds no transaction, so nobody waits for it. Closing also did something useful:
deleted text left the log and the file at once. ``fold`` does that here, beside the requests, every ``FOLD_EVERY_S``.
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Iterable

from gateway import log_scrub
from gateway.sqlite_startup import connect

FOLD_EVERY_S = 15.0
# A fold that cannot start gives up quickly and comes back: it must not keep a request waiting.
_BUSY_S = 0.2


class IdleConnections:
    def __init__(self, paths: Iterable[Path | str]) -> None:
        self._paths = tuple(dict.fromkeys(Path(path) for path in paths))
        self._open: dict[Path, tuple[tuple[int, int], sqlite3.Connection]] = {}
        self._guard = threading.Lock()
        self._closed = False

    def fold(self) -> None:
        """Hold every file that exists, and copy its log back into it. A file that fails is tried again next time."""
        with self._guard:
            if self._closed:
                return
            for path in self._paths:
                try:
                    self._fold(path)
                except (OSError, RuntimeError, sqlite3.Error) as error:
                    self._drop(path)
                    print(f"[sqlite] {path.name}: idle connection failed: {log_scrub.describe_error(error)}", flush=True)

    def _fold(self, path: Path) -> None:
        try:
            stat = path.stat()
        except FileNotFoundError:  # never create a store here
            self._drop(path)
            return
        identity = (stat.st_dev, stat.st_ino)
        if path in self._open and self._open[path][0] != identity:  # another file was put in its place
            self._drop(path)
        if path not in self._open:
            conn = connect(path, timeout=_BUSY_S, check_same_thread=False)
            self._open[path] = (identity, conn)
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()  # SQLite joins the log at the first read
        log = Path(f"{path}-wal")
        if log.exists() and os.path.getsize(log):
            self._open[path][1].execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    def _drop(self, path: Path) -> None:
        held = self._open.pop(path, None)
        if held is not None:
            held[1].close()

    def close(self) -> None:
        with self._guard:
            self._closed = True
            for path in tuple(self._open):
                self._drop(path)


@asynccontextmanager
async def held_open(paths: Iterable[Path | str]) -> AsyncIterator[IdleConnections]:
    """Hold the files while the block runs. Enter it after the stores are checked, and leave it before they stop."""
    held = IdleConnections(paths)

    async def keep() -> None:
        while True:
            await asyncio.sleep(FOLD_EVERY_S)
            await asyncio.to_thread(held.fold)

    task = None
    try:
        await asyncio.to_thread(held.fold)
        task = asyncio.create_task(keep(), name="idle-connections")
        yield held
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(held.close)
