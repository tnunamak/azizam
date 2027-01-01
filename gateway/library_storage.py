"""The owner's own storage for the Library: which one it is, how it is connected, and what the screen says about it
(docs/design/LIBRARY_STORAGE.md, 7).

The setting holds the place and two secret references. This module stores secrets and never reads one back: the gateway
passes in the function that does, and the copier and the readers get a ready store.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from gateway import admin_store, log_scrub, secret_refs, session_guard
from gateway.admin_api import AdminContext
from gateway.library_copies import Copy
from gateway.library_files import LIBRARY_FILE, Connected, LibraryFiles, holds, library_id
from gateway.library_store import LibraryStore, Place, S3Store, Stat, StoreError
from gateway.library_sync import LibrarySync, is_copy_of, library_files_in

SETTING_KEY = "library_storage"
GB = 10 ** 9
KEEP_HERE_GB = 10       # what stays on this computer of a storage that is connected for the first time

# What the owner reads when a pass of the copier failed. The state is one of the screen's, the code one of a StoreError.
_TROUBLE = {
    "unreachable": ("unreachable", "Your storage does not answer. Copying goes on by itself when it does."),
    "refused": ("refused", "Your storage refuses the access key. Connect it again with a key that may read, write and delete."),
    "full": ("full", "Your storage is full. Copying goes on by itself when there is room."),
    "no_bucket": ("wrong_place", "The bucket is not there any more. Nothing was changed. Check your storage."),
    "wrong_place": ("wrong_place", "This place does not hold your Library any more. Nothing was changed. Check that the right bucket is there."),
    "restore_first": ("error", "Your storage lists files that this Azizam does not know. Its databases are lost or older than "
                      "the storage. Nothing was changed there. Stop Azizam and run: python -m gateway.library_restore"),
}
_OTHER_TROUBLE = ("error", "Copying to your storage failed. It is tried again by itself.")

# What the owner reads when a connection is refused.
_REFUSALS = {
    "unreachable": (503, "Nothing answers as S3 storage at this address. Check the address and that the storage is on."),
    "refused": (400, "The storage refused these keys. Check both keys, and that they may read, write and delete in this bucket."),
    "no_bucket": (400, "There is no such bucket. Create it on your storage first."),
    "full": (400, "The storage is full."),
}
_OTHER_REFUSAL = (502, "The storage did not work as S3 storage should: a small test file could not be written and read back.")


class StorageRefused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, f"library_storage_{code}", message


@dataclass(frozen=True)
class Keys:
    access_key_id: str
    secret_access_key: str


class _NoKeys:
    """In the place of a storage whose keys cannot be read here. What is known of its copies stays known, so a file that
    is only there is never taken for a deleted one."""

    def _refuse(self) -> StoreError:
        return StoreError("refused")

    def put(self, key: str, source: Path, *, sha256: str, size: int) -> None:
        raise self._refuse()

    def stat(self, key: str) -> Stat | None:
        raise self._refuse()

    def fetch(self, key: str, target: BinaryIO, *, size: int) -> str:
        raise self._refuse()

    def delete(self, key: str) -> None:
        raise self._refuse()

    def read_text(self, key: str) -> str | None:
        raise self._refuse()

    def write_text(self, key: str, text: str) -> None:
        raise self._refuse()

    def check(self) -> bool:
        raise self._refuse()


def place_from(body: dict[str, Any]) -> tuple[Place, Keys]:
    """What the owner typed, checked before anything is sent anywhere."""
    allowed = {"address", "bucket", "folder", "region", "access_key_id", "secret_access_key"}
    if not set(body) <= allowed or not all(isinstance(value, str) and len(value) <= 1024 for value in body.values()):
        raise StorageRefused(400, "invalid", f"Send only these, each as text: {', '.join(sorted(allowed))}.")
    text = {name: body.get(name, "").strip() for name in allowed}
    address = text["address"].rstrip("/")
    parts = urlsplit(address)
    if secret_refs.origin_or_none(address) is None or parts.username or parts.path or parts.query or parts.fragment:
        raise StorageRefused(400, "invalid", "The address must be a web address without a path, such as https://s3.example.com.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,254}", text["bucket"]):
        raise StorageRefused(400, "invalid", "The bucket name is missing or has characters that a bucket cannot have.")
    folder = text["folder"].strip("/")
    if folder and not all(re.fullmatch(r"[A-Za-z0-9._ -]+", part) and part not in (".", "..") for part in folder.split("/")):
        raise StorageRefused(400, "invalid", "The folder may hold letters, digits, spaces, dots, dashes and slashes.")
    if text["region"] and not re.fullmatch(r"[A-Za-z0-9-]{1,64}", text["region"]):
        raise StorageRefused(400, "invalid", "The region may hold letters, digits and dashes.")
    if not text["access_key_id"] or not text["secret_access_key"]:
        raise StorageRefused(400, "invalid", "Enter the access key and the secret key.")
    for name in ("access_key_id", "secret_access_key"):     # before the test: a storage can echo what it was sent
        log_scrub.remember(text[name], f"library_storage:{name}")
    return Place(address, text["bucket"], folder, text["region"]), Keys(text["access_key_id"], text["secret_access_key"])


class LibraryStorage:
    def __init__(self, files: LibraryFiles, sync: LibrarySync, *, admin_path: Callable[[], Path],
                 secret_for: Callable[[str, str | None], str],
                 make_store: Callable[..., LibraryStore] = S3Store) -> None:
        self._files, self._sync, self._admin_path = files, sync, admin_path
        self._secret_for, self._make_store = secret_for, make_store
        self._changing = threading.Lock()
        self._made: set[str] = set()        # ids this process gave to a place, also when connecting it then failed

    @property
    def files(self) -> LibraryFiles:
        return self._files

    # ---- what is connected

    def _setting(self) -> dict[str, Any]:
        record = admin_store.get_operator_setting(SETTING_KEY, path=self._admin_path())
        return dict(record["value"]) if record else {}

    def open(self) -> None:
        """Use the storage of the setting. Nothing is sent: what is known of its copies must be known at once, also when
        the storage is off."""
        setting = self._setting()
        if not setting.get("connected"):
            self._files.connected = None
            return
        place = _place(setting)
        origin = secret_refs.origin_or_none(place.address)
        store: LibraryStore
        try:
            store = self._make_store(place, self._secret_for(setting["access_key_ref"], origin),
                                     self._secret_for(setting["secret_key_ref"], origin))
        except Exception:  # noqa: BLE001 - a lost secret, or an address the S3 library refuses
            store = _NoKeys()
        keep = setting.get("keep_here_gb")
        self._files.connected = Connected(store, setting["library_id"], setting["checks_bytes"],
                                          None if keep is None else keep * GB)
        self._sync.wake()

    # ---- changing it

    def connect(self, place: Place, keys: Keys, *, actor: AdminContext, expected_revision: str | None,
                take_over: Callable[[LibraryStore, str | None], Callable[[], None]] | None = None,
                keep_everything: bool = False) -> None:
        """Test the storage and use it. ``take_over`` (a restore) accepts the Library of another installation: it gets the
        storage and the id found there, and refuses by raising. What it returns is called when nothing can refuse any more,
        just before the setting is saved. Nothing is kept, here or there, before that."""
        with self._changing, self._files.staying:
            before = self._still(actor, expected_revision)
            marked = False      # whether this call wrote the id there
            accepted: Callable[[], None] | None = None
            try:
                store = self._make_store(place, keys.access_key_id, keys.secret_access_key)
                found = library_id(store)       # looked at before anything is written there
                if take_over is not None:
                    accepted = take_over(store, found)
                elif found is not None and found not in self._made | self._files.copies.library_ids() | (
                        {before["library_id"]} if before else set()):
                    raise StorageRefused(409, "other_library", "This place holds the Library of another Azizam. Choose another "
                                         "folder, or restore that Library with: python -m gateway.library_restore")
                checks_bytes = store.check()
                if before.get("connected") and (_place(before), before["library_id"]) != (place, found) and not self._all_there(
                        store, same=found == before["library_id"], checks_bytes=checks_bytes):
                    raise StorageRefused(409, "files_there", "Some files are only on the storage that is connected now. "
                                         "Connect that same place, or wait until they are back on this computer.")
                if found is None:
                    found = uuid.uuid4().hex
                    self._made.add(found)
                    store.write_text(LIBRARY_FILE, json.dumps({"library_id": found, "made_at": int(time.time())}))
                    marked = True
                    if library_id(store) != found:
                        raise StoreError("other")
            except StoreError as exc:
                status, message = _REFUSALS.get(exc.code, _OTHER_REFUSAL)
                raise StorageRefused(status, exc.code if exc.code in _REFUSALS else "failed", message) from None
            keep = None if keep_everything else before.get("keep_here_gb") if before else KEEP_HERE_GB
            try:
                if accepted is not None:
                    accepted()
                self._save({**asdict(place), "library_id": found, "checks_bytes": checks_bytes, "connected": True,
                            "keep_here_gb": keep}, before, keys, actor=actor, expected_revision=expected_revision)
            except BaseException:
                if marked:      # else the place would count as the Library of another Azizam the next time
                    with suppress(StoreError):
                        store.delete(LIBRARY_FILE)
                raise
            self.open()

    def keep_here(self, body: dict[str, Any], *, actor: AdminContext, expected_revision: str | None) -> None:
        """How much of the Library stays on this computer too. The copier brings back or frees the difference."""
        gb = body.get("keep_here_gb")
        if set(body) != {"keep_here_gb"} or not (gb is None or type(gb) is int and 1 <= gb <= 1_000_000):
            raise StorageRefused(400, "invalid", "Send keep_here_gb: a whole number of GB from 1, or null to keep everything.")
        with self._changing, self._files.staying:
            before = self._still(actor, expected_revision)
            if not before.get("connected"):
                raise StorageRefused(409, "not_connected", "No storage is connected, so everything stays on this computer.")
            self._save({**before, "keep_here_gb": gb}, before, None, actor=actor, expected_revision=expected_revision)
            self.open()

    def _still(self, actor: AdminContext, expected_revision: str | None) -> dict[str, Any]:
        """The setting to change, or a refusal before anything is sent. Saving looks again, in its transaction."""
        path = self._admin_path()
        record = admin_store.get_operator_setting(SETTING_KEY, path=path)
        if expected_revision is not None and expected_revision != admin_store.operator_setting_revision(record):
            raise admin_store.SettingsConflictError("Settings changed elsewhere; reload to see the latest")
        return dict(record["value"]) if record else {}

    def _all_there(self, store: LibraryStore, *, same: bool, checks_bytes: bool) -> bool:
        """Whether every file that is only on the present storage is at the new place too (its address changed, or it moved)."""
        only_there = self._only_there()
        return not only_there or same and all(
            holds(store, copy, checks_bytes=checks_bytes) for copy in only_there)

    def disconnect(self, *, actor: AdminContext, expected_revision: str | None) -> None:
        with self._changing, self._files.staying:
            before = self._setting()
            if not before.get("connected"):
                return
            if self._only_there():
                raise StorageRefused(409, "files_there", "Some files are only on your storage. Keep everything on this computer "
                                     "first, and disconnect when they are back.")
            # The place and its id stay in the setting: the same storage can be connected again without copying anything twice.
            kept = {key: value for key, value in before.items() if key not in ("access_key_ref", "secret_key_ref")}
            self._save({**kept, "connected": False}, before, None, actor=actor, expected_revision=expected_revision)
            self.open()

    def _save(self, value: dict[str, Any], before: dict[str, Any], keys: Keys | None, *, actor: AdminContext,
              expected_revision: str | None) -> None:
        path, made = self._admin_path(), []
        old = [before[name] for name in ("access_key_ref", "secret_key_ref") if before.get(name) and name not in value]
        try:
            if keys is not None:
                origin = secret_refs.origin_or_none(value["address"])
                for name, secret in (("access_key_ref", keys.access_key_id), ("secret_key_ref", keys.secret_access_key)):
                    value[name] = secret_refs.store(secret, db_path=path, origin=origin, session=actor.browser_session)
                    made.append(value[name])
            admin_store.put_operator_setting_with_audit(
                SETTING_KEY, value, updated_by=actor.subject, path=path, expected_revision=expected_revision,
                validate_in_transaction=lambda conn: session_guard.require_live(conn, actor.browser_session),
                audit_action="operator.library_storage.update", audit_actor_kind=actor.actor_kind,
                audit_actor_id=actor.audit_actor_id, audit_actor_label=actor.actor_label,
                audit_target_kind="operator_setting", audit_target_id=SETTING_KEY,
                audit_metadata={name: value.get(name) for name in ("address", "bucket", "folder", "connected", "keep_here_gb")})
        except BaseException:
            _discard(made, path)
            raise
        _discard(old, path)

    def _only_there(self) -> list[Copy]:
        now = self._files.connected
        if now is None:
            return []
        present = {name for name, _ in library_files_in(self._files.folder)}
        return [copy for name, copy in self._files.copies.stored_names(now.library_id).items() if name not in present]

    # ---- what the screen shows

    def view(self) -> dict[str, Any]:
        record = admin_store.get_operator_setting(SETTING_KEY, path=self._admin_path())
        setting = dict(record["value"]) if record else {}
        present = dict(library_files_in(self._files.folder))
        return {"revision": admin_store.operator_setting_revision(record),
                "here": {"path": str(self._files.folder), **_total(info.st_size for info in present.values())},
                "storage": self._storage_view(setting, present) if setting.get("connected") else None}

    def _storage_view(self, setting: dict[str, Any], present: dict[str, os.stat_result]) -> dict[str, Any]:
        copies, library = self._files.copies, setting["library_id"]
        stored, held, trouble = copies.stored_names(library), self._sync.held, self._sync.trouble
        too_large = present.keys() & (held.too_large | {
            name for name, copy in copies.current(library).items() if copy.state == "sending" and copy.error == "too_large"})
        unreadable = present.keys() & held.unreadable
        state, message = _TROUBLE.get(trouble.code, _OTHER_TROUBLE) if trouble else ("ok", None)
        return {
            **asdict(_place(setting)), "state": state, "message": message, "since": int(trouble.since) if trouble else None,
            "copied": _total(copy.size for copy in stored.values()),
            "to_copy": _total(info.st_size for name, info in present.items()
                              if not (name in stored and is_copy_of(stored[name], info))
                              and name not in too_large and name not in unreadable),
            "only_there": _total(copy.size for name, copy in stored.items() if name not in present),
            "keep_here_gb": setting.get("keep_here_gb"), "no_room": self._sync.no_room,
            "too_large": len(too_large), "unreadable": len(unreadable)}


def _place(setting: dict[str, Any]) -> Place:
    return Place(setting["address"], setting["bucket"], setting["folder"], setting["region"])


def _total(sizes: Any) -> dict[str, int]:
    sizes = list(sizes)
    return {"files": len(sizes), "bytes": sum(sizes)}


def _discard(refs: list[str], path: Path) -> None:
    for ref in refs:
        try:
            secret_refs.delete(ref, db_path=path)
        except KeyError:
            pass
