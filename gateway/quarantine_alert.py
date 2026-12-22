"""Tell the operator when a start replaced a damaged database with an empty one.

``sqlite_startup`` moves a damaged file into ``<database>.broken-<time>-<id>/`` and the store starts empty. This module
reads those directories, not the event itself, so a replacement made by a maintenance script, or by a start that died
before it could say so, is still reported by the next start. Each directory is one problem report, sent to the
operator's own destinations (``gateway/problem_reports.py``). A ``reported`` file in the directory, written once a destination took the message, ends the matter.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Iterable

from gateway import problem_reports

CALLER = problem_reports.Caller(app_id="gateway", app_name="Azizam gateway", person_id=None, internal=True)
MARKER = "reported"
RETRY_AFTER_S = (60.0, 300.0, 900.0, 3600.0)
_QUARANTINE = re.compile(r"(?P<database>.+)\.broken-\d+-[0-9a-f]{32}")


def unreported(folders: Iterable[Path]) -> list[tuple[Path, str]]:
    """Every quarantine directory nobody was told about, with the name of the database it holds."""
    found = []
    for folder in sorted({Path(folder).resolve() for folder in folders}):
        for path in sorted(folder.glob("*.broken-*")):
            match = _QUARANTINE.fullmatch(path.name)
            if match and path.is_dir() and not (path / MARKER).exists():
                found.append((path, match["database"]))
    return found


def _stored(reports: problem_reports.ProblemReports, name: str) -> dict | None:
    return next((row for row in reports.list(limit=500) if row["target"] == name), None)


async def _tell(path: Path, database: str, reports: problem_reports.ProblemReports) -> bool:
    """File the report if no earlier start did, send it, and mark the directory once a destination took it."""
    row = await asyncio.to_thread(_stored, reports, path.name)
    if row is None:
        # The directory name is the target, so two damaged files are never folded into one report.
        filed = await reports.submit(CALLER, {
            "category": "failure", "target": path.name,
            "summary": f"The database {database} was damaged, so the gateway started with an empty one. Its records are "
                       f"missing until someone recovers them. The damaged file is kept in {path.name}, next to the new "
                       "database; do not delete it."}, tell=False)
        row = {"id": filed["report_id"], "status": "open"}
    if row["status"] == "open" and not await reports.tell(row["id"]):
        return False
    try:
        await asyncio.to_thread((path / MARKER).touch, 0o600)
    except OSError as error:  # told all the same: sending it again now would only repeat it
        print(f"[sqlite] {path.name} could not be marked as reported ({type(error).__name__}); the next start says it again", flush=True)
    return True


async def report(folders: Iterable[Path], reports: problem_reports.ProblemReports,
                 *, retry_after_s: Iterable[float] = RETRY_AFTER_S) -> int:
    """Tell the operator about each directory; return how many are settled.

    Damage often follows a power cut, when the operator's network may still be down, so an undelivered message is tried
    again. One that nobody took stays unmarked, and the next start tries it again.
    """
    waiting = await asyncio.to_thread(unreported, folders)
    settled, delays = 0, iter(retry_after_s)
    while waiting:
        undelivered = []
        for path, database in waiting:
            why = "no destination took the message"
            try:
                if await _tell(path, database, reports):
                    settled += 1
                    continue
            except Exception as error:  # noqa: BLE001 - one folder's trouble stops neither the others nor the gateway
                why = type(error).__name__
            print(f"[sqlite] nobody was told yet about the damaged database in {path.name}: {why}", flush=True)
            undelivered.append((path, database))
        waiting, delay = undelivered, next(delays, None)
        if not waiting or delay is None:
            break
        await asyncio.sleep(delay)
    return settled
