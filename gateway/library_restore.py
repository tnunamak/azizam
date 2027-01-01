"""Put a Library back from the owner's storage, on a new or repaired installation (docs/design/LIBRARY_STORAGE.md, 4.5).

    python -m gateway.library_restore --address https://s3.example.com --bucket azizam --folder library

It asks for the two keys (or reads AZIZAM_STORAGE_ACCESS_KEY and AZIZAM_STORAGE_SECRET_KEY), connects the storage, puts every
record back, and looks that every file is there. The files open from the storage; with ``--everything-here`` they are all
brought back to this computer at once. It changes nothing on the storage, and it can be stopped and run again. A file that is
here under the same name with other content is kept beside it as ``before-restore-…``: left in place, the copier would take
it for the newer one and replace the copy on the storage. The gateway must be stopped meanwhile.

Prompts, jobs, accounts and settings are in the databases, not on the storage: restore a backup of those first if you
have one. Without them, ``--give-to`` hands the files of people who have no account here to one person.
"""

from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from gateway import admin_store, directory_index, gateway_lifetime, private_io
from gateway.admin_api import AdminContext
from gateway.library_files import FileAway
from gateway.library_storage import LibraryStorage, StorageRefused, place_from
from gateway.library_store import LibraryStore, StoreError
from gateway.library_sync import MANIFEST_FIELDS, MANIFEST_FILE, listed_in, owners_of, sha256_of, sidecar_in
from gateway.ownership import principal_key


class RestoreRefused(Exception):
    pass


@dataclass(frozen=True)
class Restored:
    listed: int         # files the storage lists
    back: int           # of those, in the Library again: on this computer, or ready on the storage
    given: int          # of those, handed to the person named with --give-to
    failed: dict[str, str]      # name of a file that did not come back: why
    damaged: int        # entries of the list that cannot be read


def restore(storage: LibraryStorage, body: dict[str, str], *, admin_path: Path, give_to: str | None = None,
            everything_here: bool = False, say: Callable[[str], None] = lambda _text: None) -> Restored:
    people = {str(user["id"]): user for user in admin_store.list_users(path=admin_path)}
    person = None
    if give_to is not None:
        person = next((key for key, user in people.items() if str(user.get("email") or "").lower() == give_to.lower()), None)
        if person is None:
            raise RestoreRefused(f"No account here has the email {give_to}. Sign in once with it, then run this again.")
    place, keys = place_from(body)
    files = storage.files
    private_io.ensure_private_dir(files.folder)
    known = {f"user:{key}" for key in people} | {f"app:{app['id']}" for app in admin_store.list_apps(path=admin_path)}
    rows: list[dict[str, Any]] = []
    damaged = 0
    given: list[str] = []

    def take_over(store: LibraryStore, library_id: str | None) -> Callable[[], None]:
        if library_id is None:
            raise RestoreRefused("There is no Library at this place.")
        nonlocal damaged
        found, damaged = _listed(store.read_text(MANIFEST_FILE), library_id)
        rows.extend(found)
        return lambda: prepare(library_id)

    def prepare(library_id: str) -> None:
        # All of this before the storage counts as connected. If the computer stops in between, a gateway that starts then
        # must not take a different file here for the newer one, and must know every file that is not back.
        here = files.copies.by_key(library_id)
        live: dict[str, list[dict[str, Any]]] = {}
        for copy in here.values():
            if copy.state != "retiring":
                live.setdefault(copy.name, []).append(asdict(copy))
        for row in rows:
            # As in ``adopt``: of a copy that is known here, this installation knows better what became of it.
            counts = live.get(row["name"], []) if row["key"] in here else [row]
            if not counts:
                continue        # deleted here since the list was written
            try:
                _set_aside(files.folder / row["name"], counts)
                # The record belongs to the listed copy: other bytes under the same name can be another person's.
                listed = row["sidecar"] if [copy["key"] for copy in counts] == [row["key"]] else None
                if _record(files.folder, row["name"], listed, known, person):
                    given.append(row["name"])
            except OSError as exc:
                raise RestoreRefused(f"The folder {files.folder} cannot be written: {exc.strerror}. Nothing was changed on the "
                                     "storage. Run this again when that is solved.") from exc
        files.copies.adopt(library_id, [{key: row[key] for key in MANIFEST_FIELDS} for row in rows])

    storage.connect(place, keys, actor=AdminContext(subject="library_restore", actor_kind="system"), expected_revision=None,
                    take_over=take_over, keep_everything=everything_here)
    failed: dict[str, str] = {}
    for at, row in enumerate(rows, start=1):
        try:
            if everything_here:
                files.bring(row["name"])
            if not files.ready(row["name"]):
                failed[row["name"]] = "It was deleted on this installation before."
        except FileAway as exc:
            failed[row["name"]] = exc.message
        except OSError as exc:
            failed[row["name"]] = exc.strerror or type(exc).__name__
        if at % 100 == 0:
            say(f"{at} of {len(rows)} files")
    return Restored(len(rows), len(rows) - len(failed), len(given), failed, damaged)


def _set_aside(path: Path, copies: list[dict[str, Any]]) -> None:
    """Give a file that is here, but is none of these copies, a name that the Library does not use."""
    if not path.exists() or path.stat().st_size in {copy["size"] for copy in copies} and (
            sha256_of(path) in {copy["sha256"] for copy in copies}):
        return
    number = 1
    while (other := path.with_name(f"before-restore-{number}-{path.name}")).exists():
        number += 1
    path.rename(other)
    private_io.sync_directory(path.parent)


def set_aside_in(folder: Path) -> list[str]:
    """What this restore, or an earlier one that broke off, put beside the restored files."""
    return sorted(path.name for path in folder.glob("before-restore-*"))


def _listed(text: str | None, library_id: str) -> tuple[list[dict[str, Any]], int]:
    if text is None:
        raise RestoreRefused("This place has no list of files yet, so there is nothing to restore.")
    rows, damaged = listed_in(text, library_id)
    if damaged and not rows:
        raise RestoreRefused("The list of files on this storage cannot be read, or belongs to another Library.")
    return rows, damaged


def _record(folder: Path, name: str, listed: dict[str, Any] | None, known: Iterable[str], person: str | None) -> bool:
    """Write who made the file, as the storage lists it, unless a record is here. A file of nobody who has an account here
    goes to ``person``, also when an earlier restore wrote its record. Returns whether ``person`` got it."""
    path = folder / f"{directory_index.stored_digest(name)}.meta.json"
    here = sidecar_in(folder, name)
    if here is None and listed is None and path.exists():
        return False        # a damaged record is replaced only by a good one
    record = dict(here or listed or {})
    give = person is not None and not any(owner in known for owner in owners_of(record) or [])
    if give:
        record |= {"owner_key_hashes": [principal_key("user", person)], "maker_person_ids": [person]}
    if record and (give or here is None):
        private_io.atomic_write_text(path, json.dumps(record, sort_keys=True), durable=True)
    return give


def _say_set_aside(folder: Path) -> None:
    for name in set_aside_in(folder):
        print(f"Another file with the name of a restored one was here. It is kept as {name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gateway.library_restore", description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--address", required=True, help="web address of the storage")
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--folder", default="")
    parser.add_argument("--region", default="")
    parser.add_argument("--everything-here", action="store_true", help="bring every file back to this computer now, and keep it here")
    parser.add_argument("--give-to", metavar="EMAIL", help="the person who gets the files of people with no account here")
    args = parser.parse_args(argv)
    body = {"address": args.address, "bucket": args.bucket, "folder": args.folder, "region": args.region,
            "access_key_id": os.environ.get("AZIZAM_STORAGE_ACCESS_KEY") or getpass.getpass("Access key: "),
            "secret_access_key": os.environ.get("AZIZAM_STORAGE_SECRET_KEY") or getpass.getpass("Secret key: ")}
    import proxy        # knows the folder and the databases of this installation; importing it starts nothing

    admin_path = Path(proxy.ADMIN_DB_PATH)
    try:
        with gateway_lifetime.open_lock_file(admin_path) as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RestoreRefused("The gateway is running. Stop it, then run this again.") from None
            done = restore(proxy.LIBRARY_STORAGE, body, admin_path=admin_path, give_to=args.give_to,
                           everything_here=args.everything_here, say=lambda text: print(text, flush=True))
    except (RestoreRefused, StorageRefused, StoreError) as exc:
        print(getattr(exc, "message", str(exc)), file=sys.stderr)
        _say_set_aside(proxy.LIBRARY_STORAGE.files.folder)
        return 1
    print(f"{done.back} of {done.listed} files are in the Library again. The storage is connected.")
    if args.give_to:
        print(f"{done.given} of them now belong to {args.give_to}.")
    _say_set_aside(proxy.LIBRARY_STORAGE.files.folder)
    if done.damaged:
        print(f"{done.damaged} entries of the list are damaged. Those files did not come back, or nobody is named as their "
              "maker.", file=sys.stderr)
    for name, why in done.failed.items():
        print(f"{name}: {why}", file=sys.stderr)
    print("Prompts, jobs, accounts and settings are not on the storage; they come from a backup of the databases.")
    print("A file that was deleted while the storage was off, or just before the old computer stopped, can be back. Delete it again.")
    return 1 if done.failed or done.damaged else 0


if __name__ == "__main__":
    raise SystemExit(main())
