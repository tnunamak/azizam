"""Read the facts that ``gateway.app_expiry`` decides on, and report which songs would go. Reads only.

Every database is opened read-only and never created. What cannot be read stays unknown, and unknown means the song stays.
A folder or a database that is missing ends the read: a drive that is away must not look like a Library without songs.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from gateway import admin_store, asset_claims, asset_types, media_jobs, receipt_store
from gateway.app_expiry import Facts, Rule, dry_run, is_time
from gateway.directory_index import stored_digest

AUDIO_SUFFIXES = frozenset(asset_types.asset_suffixes_by_prefix()["aud"])


@contextmanager
def _reader(path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        yield conn
    finally:
        conn.close()


def _object(text: Any) -> Mapping[str, Any]:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, Mapping) else {}


def _refuse_a_share_store(conn: sqlite3.Connection) -> None:
    """Nothing stores shares yet, so no song is shared. Once something does, this reader must read it first."""
    found = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%share%'").fetchone()
    if found:
        raise RuntimeError(f"{found[0]} may hold shares, and expiry does not read it yet")


def read_facts(library: Path, *, admin_db: Path, jobs_db: Path, receipts_db: Path, only: str | None = None) -> list[Facts]:
    """One row for each stored audio file, or for the one with the asset id ``only``. The number of queries does not grow
    with the number of files."""
    songs = [path for path in library.iterdir()
             if path.suffix.lower() in AUDIO_SUFFIXES and stored_digest(path.name) is not None
             and only in (None, f"aud_{path.stem}")]

    with _reader(admin_db) as conn:
        _refuse_a_share_store(conn)
        apps = {str(app): (kind, owner) for app, kind, owner in conn.execute("SELECT id, kind, owner_user_id FROM apps")}
    service_owners = frozenset(f"app:{app}" for app, (kind, _) in apps.items() if kind == "service")

    origins: dict[str, list[tuple[str, str | None, Mapping[str, Any], Any]]] = defaultdict(list)
    with _reader(jobs_db) as conn:
        conn.execute("BEGIN")  # one moment for the holds and the jobs
        _refuse_a_share_store(conn)
        held = {row[0] for row in conn.execute(
            "SELECT asset_id FROM media_input_lease WHERE released_at IS NULL "
            "UNION SELECT asset_id FROM media_input_effect UNION SELECT asset_id FROM media_input_created")}
        for asset, origin, status, job, updated in conn.execute(
                "SELECT o.asset_id, o.origin_id, j.status, j.job_json, j.updated_at FROM media_job_asset_origins o "
                "LEFT JOIN media_jobs j ON j.job_id = o.job_id WHERE o.asset_id LIKE 'aud\\_%' ESCAPE '\\' "
                "AND (?1 IS NULL OR o.asset_id = ?1)", (only,)):
            origins[asset].append((origin, status, _object(job), updated))
    with _reader(receipts_db) as conn:
        wanted = {origin for rows in origins.values() for origin, *_ in rows}
        receipts = {request: _object(receipt) for request, receipt in conn.execute(
            "SELECT request_id, receipt_json FROM receipts WHERE intent LIKE 'audio%'" if only is None else
            f"SELECT request_id, receipt_json FROM receipts WHERE request_id IN ({','.join('?' * len(wanted))})",
            () if only is None else tuple(wanted)) if request in wanted}

    return [_facts(path, origins.get(f"aud_{path.stem}", []), receipts, apps, service_owners, held)
            for path in sorted(songs)]


def _facts(path: Path, origins: list[tuple[str, str | None, Mapping[str, Any], Any]], receipts: Mapping[str, Mapping[str, Any]],
           apps: Mapping[str, tuple[str, Any]], service_owners: frozenset[str], held: set[str]) -> Facts:
    asset_id = f"aud_{path.stem}"
    stat = path.stat()
    try:
        sidecar = _object(path.with_name(f"{path.stem}.meta.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        sidecar = {}
    owners, recorded = sidecar.get("owner_key_hashes"), sidecar.get("maker_person_ids", [])
    readable = isinstance(owners, list) and all(isinstance(owner, str) for owner in owners) and isinstance(recorded, list)

    records = [job for _, _, job, _ in origins] + [receipts[origin] for origin, *_ in origins if origin in receipts]
    makers = {str(person) for person in recorded if person} if readable else set()
    makers |= {str(record["maker_person_id"]) for record in records if record.get("maker_person_id")}
    makers |= {str(apps[app][1]) for app in {str(record.get("app_id")) for record in records}
               if app in apps and apps[app][0] == "personal" and apps[app][1]}
    # A creating record that names neither a person nor an app we know leaves the maker unknown.
    known = readable and bool(origins) and all(str(record.get("app_id")) in apps for record in records)

    claims = sidecar.get("claims", {})
    # Files from before claims existed have none. One that is there and cannot be read makes the age unknown.
    stored = [claim.get("at") if isinstance(claim, Mapping) else None for claim in claims.values()] if isinstance(claims, Mapping) else []
    times = [stat.st_mtime, *stored, *(updated for *_, updated in origins if updated is not None)]
    unfinished = any(status is not None and status not in media_jobs.TERMINAL_STATUSES for _, status, _, _ in origins)
    return Facts(
        asset_id=asset_id, is_audio=True, is_creation=bool(origins),
        owners=frozenset(owners) if readable else None, service_owners=service_owners,
        makers=frozenset(makers), provenance_known=known,
        kept=asset_claims.kept(sidecar) if isinstance(claims, Mapping) else None,
        thrown_away=asset_claims.thrown_away(sidecar),
        shared=False, held=asset_id in held or unfinished,
        newest_store_time=max(times) if all(map(is_time, times)) else None, size=stat.st_size,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gateway.app_expiry_facts",
        description="Which songs would go if these apps' songs expired after this many days, as JSON. Removes nothing.")
    parser.add_argument("--library", type=Path, required=True, help="the folder with the stored files")
    parser.add_argument("--app", action="append", required=True, help="app id; repeat for more apps")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--unmarked", choices=("keep", "expire"), default="keep",
                        help="what happens to songs their app has said nothing about")
    parser.add_argument("--admin-db", type=Path, default=admin_store.DB_PATH)
    parser.add_argument("--jobs-db", type=Path, default=media_jobs.DB_PATH)
    parser.add_argument("--receipts-db", type=Path, default=receipt_store.DB_PATH)
    args = parser.parse_args(argv)
    now = time.time()
    try:
        rules = {app: Rule(days=args.days, since=0, unmarked=args.unmarked) for app in args.app}
        facts = read_facts(args.library, admin_db=args.admin_db, jobs_db=args.jobs_db, receipts_db=args.receipts_db)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"Nothing was counted: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"at": now, "days": args.days, "unmarked": args.unmarked, **dry_run(facts, rules, now)}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
