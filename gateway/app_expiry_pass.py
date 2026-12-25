"""Remove the songs that ``gateway.app_expiry`` says expire. Nothing calls this yet.

A song goes in three steps: a durable row that says ``removing``; the file, in one write transaction on the jobs database
that decides again; then its words and the row's ``done``. A new hold on a file needs that same write lock, so it lands
either before the decision, which sees it, or after the file is gone. A stop leaves ``removing`` rows, and the next pass
finishes them first.

A person's own delete holds the file lock while it writes to the jobs database. So this pass, which holds the database
first, never waits for the file lock: it lets go of the database and tries again.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from gateway import media_jobs
from gateway.app_expiry import Facts, Rule, decide

LIMIT = 200  # a wrong setting is noticed before it has done much
_KEEP_ROWS_S = 30 * 86_400
_TRIES, _PAUSE_S = 50, 0.1
_log = logging.getLogger(__name__)

DDL = """CREATE TABLE IF NOT EXISTS asset_expiry (
  asset_id TEXT PRIMARY KEY,
  state TEXT NOT NULL CHECK(state IN ('removing', 'done')),
  size INTEGER,
  at REAL NOT NULL
)"""


@dataclass(frozen=True)
class Library:
    """What the pass reads and changes outside its own table."""

    jobs_db: Path
    rules: Callable[[], Mapping[str, Rule]]                # the setting as it is now, never a copy
    facts: Callable[[str | None], Iterable[Facts]]         # of every song, or of one asset id
    require_folder: Callable[[], None]                     # raises when the folder is not the recorded one
    lock: threading.RLock                                  # held by everything that changes stored files
    # The file, then what belongs to it on disk (sidecar, thumbnail). Safe to repeat, and must not write to the jobs
    # database: its write lock is held. Every owner's rule has agreed, so there is no other claim to spare.
    remove: Callable[[str], object]
    finish: Callable[[str], object]                        # its words and the audit line, after the file; safe to repeat
    now: Callable[[], float] = time.time
    pause: Callable[[float], object] = time.sleep


def run_pass(library: Library, *, limit: int = LIMIT) -> dict[str, int]:
    """Finish what a stop left, then remove at most ``limit`` songs, oldest first.

    A folder that is away ends the pass with its error. A song that fails is counted, and its row stays for the next pass.
    """
    count = {"removed": 0, "stayed": 0, "failed": 0}
    library.require_folder()
    with media_jobs.connection(library.jobs_db) as conn:
        conn.execute(DDL)
        conn.execute("DELETE FROM asset_expiry WHERE state = 'done' AND at < ?", (library.now() - _KEEP_ROWS_S,))
        conn.commit()
        left = [row[0] for row in conn.execute("SELECT asset_id FROM asset_expiry WHERE state = 'removing' ORDER BY at, asset_id")]
    for asset_id in left[:limit]:
        _settle(library, asset_id, count)

    rules, now = library.rules(), library.now()
    due = [fact for fact in library.facts(None) if fact.asset_id not in left and decide(fact, rules, now).state == "expires"]
    due.sort(key=lambda fact: (fact.newest_store_time, fact.asset_id))
    for fact in due[:max(0, limit - len(left))]:
        with media_jobs.connection(library.jobs_db) as conn:
            conn.execute(
                "INSERT INTO asset_expiry(asset_id, state, size, at) VALUES (?, 'removing', ?, ?) "
                "ON CONFLICT(asset_id) DO UPDATE SET state = 'removing', size = excluded.size, at = excluded.at",
                (fact.asset_id, fact.size, library.now()))
            conn.commit()
        _settle(library, fact.asset_id, count)
    return count


def _settle(library: Library, asset_id: str, count: dict[str, int]) -> None:
    library.require_folder()
    try:
        for _ in range(_TRIES):
            outcome = _remove_file(library, asset_id)
            if outcome != "busy":
                break
            library.pause(_PAUSE_S)
        else:
            raise TimeoutError("the stored files stayed in use")
        if outcome != "stayed":
            with library.lock:  # no jobs transaction is open, so this is the order of a person's own delete
                library.require_folder()
                if not list(library.facts(asset_id)):  # made again since: the words belong to that song now
                    library.finish(asset_id)
            with media_jobs.connection(library.jobs_db) as conn:
                conn.execute("UPDATE asset_expiry SET state = 'done', at = ? WHERE asset_id = ?", (library.now(), asset_id))
                conn.commit()
    except Exception:
        library.require_folder()  # a drive that went away ends the pass; anything else is this song's own failure
        _log.exception("an expired song was not removed; the next pass tries again")
        outcome = "failed"
    if outcome in count:
        count[outcome] += 1


def _remove_file(library: Library, asset_id: str) -> str:
    """``removed``, ``stayed`` (its row is dropped), or ``gone``: a stop came after the file went, so only the rest is left;
    ``busy``: something else is changing stored files, and nothing was decided."""
    with media_jobs.connection(library.jobs_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not library.lock.acquire(blocking=False):
            conn.rollback()
            return "busy"
        try:
            try:
                found = list(library.facts(asset_id))
                # Asked after the read: a folder that went away during it must not count as a file that is gone.
                library.require_folder()
                if found and (len(found) > 1 or decide(found[0], library.rules(), library.now()).state != "expires"):
                    outcome = "stayed"
                    conn.execute("DELETE FROM asset_expiry WHERE asset_id = ?", (asset_id,))
                else:
                    outcome = "removed" if found else "gone"
                    library.remove(asset_id)
            finally:
                library.lock.release()
            conn.commit()
            return outcome
        except BaseException:
            conn.rollback()
            raise
