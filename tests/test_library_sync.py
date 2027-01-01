"""The copier: every Library file reaches the storage once, clean and proven, and nothing the storage does loses one."""
from __future__ import annotations

import errno
import json
import os
import time

import pytest

from gateway import library_files, library_sync, prompt_metadata_migration
from gateway.library_copies import LATE_S, LibraryCopies
from gateway.library_files import LibraryFiles
from gateway.library_store import StoreError
from gateway.library_sync import LibrarySync
from tests.library_storage_rig import PROMPT, flac, glb, jpg, png, rig


@pytest.fixture
def library(tmp_path):
    with rig(tmp_path) as made:
        made.connect()
        yield made


def fails(library, code: str) -> None:
    with pytest.raises(StoreError) as caught:
        library.run()
    assert caught.value.code == code


def unproven(library) -> list[str]:
    now, copies = library.files.connected, library.files.copies
    return [name for name, copy in copies.current(now.library_id).items() if copy.state == "sending"]


# ---- copying

def test_every_kind_is_copied_once_and_the_copy_has_exactly_its_bytes(library):
    paths = [library.add(png(1), ".png"), library.add(jpg(2), ".jpg"), library.add(flac(), ".flac"), library.add(glb(), ".glb"),
             library.add(b"weights", ".safetensors")]
    (library.folder / "notes.txt").write_text("not of the Library")
    library.run()
    assert library.names() == {path.name for path in paths}
    assert sorted(library.stored().values()) == sorted(path.read_bytes() for path in paths)
    sent = sum(method == "PUT" and "/files/" in key for method, key in library.storage.requests)
    library.run()
    assert sum(method == "PUT" and "/files/" in key for method, key in library.storage.requests) == sent == len(paths)


def test_a_prompt_in_a_file_never_leaves_this_computer(library):
    path = library.add(png(3, PROMPT), ".png")
    assert PROMPT.encode() in path.read_bytes()
    library.run()
    assert library.stored() and not any(PROMPT.encode() in data for data in library.storage.objects.values())


def test_a_file_the_cleaner_cannot_read_is_not_copied_and_is_counted(library):
    good, bad = library.add(png(4), ".png"), library.add(b"\x89PNG\r\n\x1a\n" + b"broken", ".png")
    library.run()
    assert library.names() == {good.name} and library.sync.held == library_sync.Held(unreadable=frozenset({bad.name}))
    library.run()       # not read again and again, and still counted
    assert library.sync.held.unreadable == {bad.name}
    bad.unlink()
    library.run()
    assert not library.sync.held.unreadable


def test_a_file_that_is_too_large_does_not_stop_the_others(library, monkeypatch):
    monkeypatch.setattr(library_sync, "MAX_OBJECT_BYTES", 100)
    large = library.add(flac(b"x" * 200), ".flac")
    small = library.add(flac(), ".flac")
    library.run()
    assert library.names() == {small.name} and library.sync.held.too_large == {large.name}


def test_a_storage_that_checks_no_bytes_is_read_back_before_a_copy_counts(tmp_path):
    with rig(tmp_path) as library:
        library.storage.checks_bytes = False
        assert library.store.check() is False
        library.now = library_files.Connected(library.store, "library-1", False)
        library.connect()
        path = library.add(flac(), ".flac")
        library.run()
        assert library.names() == {path.name}
        key = library.copies.stored("library-1", path.name).key
        assert ("GET", f"library/{key}") in library.storage.requests


def test_bytes_that_arrive_damaged_never_count_as_a_copy(library):
    library.storage.checks_bytes = False
    library.now = library_files.Connected(library.store, "library-1", False)
    library.files.connected = library.now
    path, put = library.add(flac(), ".flac"), library.store.put

    def damaged(key, source, **told):
        put(key, source, **told)
        library.storage.damage(f"library/{key}")

    library.store.put = damaged
    library.run()
    assert not library.names() and path.exists()
    library.store.put = put
    library.clock.now += 61
    library.run()
    assert library.names() == {path.name}


def test_new_bytes_under_the_same_name_replace_the_copy(library):
    path = library.add(flac(b"first"), ".flac")
    library.run()
    first = library.copies.stored("library-1", path.name)
    path.write_bytes(flac(b"second"))
    library.clock.now += 1
    library.run()
    assert library.copies.stored("library-1", path.name).key != first.key
    assert list(library.stored().values()) == [flac(b"second")]     # the old one is removed there


def test_a_restart_copies_nothing_again(library, tmp_path):
    library.add(flac(), ".flac")
    library.run()
    library.sync = library_sync.LibrarySync(library.files, lambda: tmp_path / "clean.db", clock=library.clock)
    before = len(library.storage.requests)
    library.run()
    assert not [1 for method, key in library.storage.requests[before:] if method == "PUT" and "/files/" in key]


# ---- a storage that fails

@pytest.mark.parametrize(("switch", "code"), [("down", "unreachable"), ("refuse_keys", "refused"), ("slow_down", "unreachable")])
def test_a_storage_that_is_off_loses_nothing_and_is_caught_up_later(library, switch, code):
    first = library.add(flac(b"1"), ".flac")
    library.run()
    second = library.add(flac(b"2"), ".flac")
    setattr(library.storage, switch, True)
    fails(library, code)
    assert first.exists() and second.exists() and library.names() == {first.name}
    setattr(library.storage, switch, False)
    library.clock.now += 700
    library.run()
    assert library.names() == {first.name, second.name}


def test_a_full_storage_says_so_and_goes_on_when_there_is_room(library):
    path = library.add(flac(), ".flac")
    library.storage.full = True
    fails(library, "full")
    library.storage.full = False
    library.clock.now += 700
    library.run()
    assert library.names() == {path.name}


def test_an_upload_whose_answer_was_lost_is_found_and_not_sent_twice(library):
    path = library.add(flac(), ".flac")
    library.storage.late_puts = True
    fails(library, "unreachable")
    library.storage.late_puts = False
    library.storage.deliver_late()
    library.clock.now += 700
    before = len(library.storage.requests)
    library.run()
    assert library.names() == {path.name}
    assert not [1 for method, key in library.storage.requests[before:] if method == "PUT" and "/files/" in key]


@pytest.mark.parametrize("change", ["wiped", "replaced", "no_bucket"])
def test_a_place_that_is_not_ours_any_more_is_never_written_to_or_deleted_from(library, change):
    path = library.add(flac(), ".flac")
    library.run()
    library.files.copies.retire_name(path.name)
    if change == "no_bucket":
        library.storage.bucket_exists = False
    else:
        library.storage.wipe()
        if change == "replaced":
            library.store.write_text("library.json", json.dumps({"library_id": "another"}))
    before = len(library.storage.requests)
    fails(library, "no_bucket" if change == "no_bucket" else "wrong_place")
    assert {method for method, _ in library.storage.requests[before:]} == {"GET"}


def test_the_thread_reports_trouble_goes_on_and_ends_when_asked(library, monkeypatch):
    monkeypatch.setattr(library_sync, "FIRST_RETRY_S", 0.05)
    monkeypatch.setattr(library_sync, "LONGEST_RETRY_S", 0.05)
    monkeypatch.setattr(library_sync, "IDLE_S", 0.05)
    library.storage.down = True
    path = library.add(flac(), ".flac")
    library.sync.start()
    try:
        until(lambda: library.sync.trouble is not None)
        assert library.sync.trouble == library_sync.Trouble("unreachable", library.clock.now)
        library.storage.down = False
        until(lambda: library.names() == {path.name} and library.sync.trouble is None)
    finally:
        library.sync.stop()
    assert not library.sync._thread.is_alive()


def until(true, seconds: float = 20) -> None:
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


# ---- deleted files

def test_a_deleted_file_is_deleted_there_and_leaves_the_manifest_first(library):
    path, other = library.add(flac(b"1"), ".flac"), library.add(flac(b"2"), ".flac")
    library.run()
    library_files.let_go(path)
    path.unlink()
    library.run()
    assert list(library.stored().values()) == [flac(b"2")]
    listed = json.loads(library.storage.objects["library/manifest.json"])["files"]
    assert [row["name"] for row in listed] == [other.name]
    writes = [(method, key) for method, key in library.storage.requests if method == "DELETE" or key.endswith("manifest.json")]
    assert writes[-2][1].endswith("manifest.json") and writes[-1][0] == "DELETE"


def test_an_upload_that_arrives_after_the_delete_is_deleted_too(library):
    path = library.add(flac(), ".flac")
    library.storage.late_puts = True
    fails(library, "unreachable")
    library.storage.late_puts = False
    library_files.let_go(path)
    path.unlink()
    library.run()
    library.storage.deliver_late()
    assert library.stored()
    library.clock.now += LATE_S + 3600
    library.run()
    assert not library.stored()


def test_a_file_that_is_missing_here_is_not_deleted_there(library):
    path = library.add(flac(), ".flac")
    library.run()
    path.unlink()       # not by the Library: a disk that failed, or a folder that is not mounted
    library.run()
    assert library.names() == {path.name} and list(library.stored().values()) == [flac()]


def test_an_upload_whose_answer_was_lost_is_kept_when_the_disk_loses_the_file(library):
    path = library.add(flac(), ".flac")
    library.storage.late_puts = True
    fails(library, "unreachable")
    library.storage.late_puts = False
    path.unlink()       # not by the Library
    library.clock.now += 3600
    library.run()       # nothing there yet, but it may still arrive
    library.storage.deliver_late()
    library.clock.now += 3600
    library.run()
    assert library.names() == {path.name} and list(library.stored().values()) == [flac()]
    assert library_files.read(path) == flac()


def test_an_upload_that_never_arrived_of_a_file_that_is_gone_ends(library):
    path = library.add(flac(), ".flac")
    library.storage.late_puts = True
    fails(library, "unreachable")
    library.storage.late_puts = False
    assert unproven(library) == [path.name]
    path.unlink()
    library.clock.now += LATE_S + 3600
    library.run()
    assert not unproven(library) and not library.names() and not library.stored()


def test_the_only_copy_is_not_deleted_when_the_storage_describes_it_wrongly(library):
    path, other = library.add(flac(), ".flac"), flac(b"another song")
    library.storage.late_puts = True
    fails(library, "unreachable")
    library.storage.late_puts = False
    library.storage.deliver_late()
    path.unlink()
    (key, kept), = [item for item in library.storage.objects.items() if "/files/" in item[0]]
    library.storage.objects[key] = kept[:-1]      # what a wrong size in its answer looks like
    library.clock.now += LATE_S + 3600
    later = library.add(other, ".flac")
    library.run()
    assert unproven(library) == [path.name] and key in library.storage.objects
    assert library.names() == {later.name}      # it does not stop the others
    library.storage.objects[key] = kept
    library.clock.now += 7 * 3600
    library.run()
    assert library.names() == {path.name, later.name}


def test_a_list_with_files_that_are_not_known_here_is_never_replaced(library, tmp_path):
    old = library.add(flac(), ".flac")
    library.run()
    held = dict(library.storage.objects)
    lost = LibraryCopies(tmp_path / "empty.db", clock=library.clock)     # the database did not survive, the setting did
    files = LibraryFiles(lambda: library.folder, lambda: lost)
    files.connected = library.now
    old.unlink()
    library.add(flac(b"new"), ".flac")
    with pytest.raises(StoreError) as caught:
        LibrarySync(files, lambda: tmp_path / "clean.db", clock=library.clock).run_once(library.now)
    assert caught.value.code == "restore_first" and dict(library.storage.objects) == held
    lost.close()
    library.sync._manifest = None       # a start with the right database goes on
    library.run()
    assert len(library.names()) == 2


def test_a_lost_folder_does_not_take_the_owners_out_of_the_list(library):
    path = library.add(flac(), ".flac")
    record = library.folder / f"{path.stem}.meta.json"
    record.write_text('{"maker_person_ids": ["somebody"]}')
    library.run()
    path.unlink()
    record.unlink()
    library.add(flac(b"new"), ".flac")
    library.sync._manifest = None       # a new start
    library.clock.now += library_sync.MANIFEST_EVERY_S + 1
    library.run()
    listed = {row["name"]: row["sidecar"] for row in json.loads(library.store.read_text("manifest.json"))["files"]}
    assert len(listed) == 2 and listed[path.name] == {"maker_person_ids": ["somebody"]}


def test_a_damaged_record_here_does_not_replace_the_listed_one(library):
    path = library.add(flac(), ".flac")
    record = library.folder / f"{path.stem}.meta.json"
    record.write_text('{"maker_person_ids": ["somebody"]}')
    library.run()
    record.write_text('{"maker_person_ids": 5}')
    for _ in range(2):
        library.sync._manifest = None
        library.clock.now += library_sync.MANIFEST_EVERY_S + 1
        library.run()
        assert json.loads(library.store.read_text("manifest.json"))["files"][0]["sidecar"] == {"maker_person_ids": ["somebody"]}


def test_a_listed_record_is_not_given_to_other_bytes_of_that_name(library):
    path = library.add(flac(), ".flac")
    record = library.folder / f"{path.stem}.meta.json"
    record.write_text('{"maker_person_ids": ["somebody"]}')
    library.run()
    record.unlink()
    path.write_bytes(flac(b"of another"))
    os.utime(path, (2_000_000_000, 2_000_000_000))
    library.clock.now += library_sync.MANIFEST_EVERY_S + 1
    library.run()
    assert [row["sidecar"] for row in json.loads(library.store.read_text("manifest.json"))["files"]] == [None]


def test_a_damaged_entry_is_kept_under_another_name_and_stops_nothing(library):
    library.add(flac(), ".flac")
    library.run()
    listed = json.loads(library.store.read_text("manifest.json"))
    listed["files"].append({"name": "x", "key": "files/unknown"})
    library.store.write_text("manifest.json", json.dumps(listed))
    library.sync._manifest = None
    library.clock.now += library_sync.MANIFEST_EVERY_S + 1
    library.run()
    kept = [json.loads(data) for key, data in library.storage.objects.items() if "manifest-unreadable-" in key]
    assert kept == [listed] and len(json.loads(library.store.read_text("manifest.json"))["files"]) == 1


def test_a_list_that_cannot_be_read_is_kept_under_another_name(library):
    library.add(flac(), ".flac")
    library.store.write_text("manifest.json", '{"files": [{"na')
    library.run()
    kept = [data for key, data in library.storage.objects.items() if "manifest-unreadable-" in key]
    assert kept == [b'{"files": [{"na'] and len(json.loads(library.store.read_text("manifest.json"))["files"]) == 1


# ---- bringing back

@pytest.mark.parametrize(("content", "ending"), [(png(9), ".png"), (jpg(9), ".jpg"), (flac(), ".flac"), (glb(), ".glb")], ids=["png", "jpg", "flac", "glb"])
def test_a_file_that_is_only_there_is_kept_and_opens(library, content, ending):
    path = library.add(content, ending)
    library.run()
    before, content = library_files.stat(path), path.read_bytes()       # the cleaner may have written it anew
    library.leave_only_there(path)
    away = library_files.stat(path)
    assert (away.size, away.modified_ns, away.here) == (before.size, before.modified_ns, False)
    assert library_files.kept(path) and not path.exists()
    assert library_files.stored_name(library.folder, path.stem) == path.name
    assert path.name in library_files.names(library.folder, [])
    assert library_files.read(path) == content
    assert path.stat().st_mtime_ns == before.modified_ns
    count = len(library.storage.requests)
    library.run()       # it is known as copied: only looked at, never sent again
    assert not [1 for method, key in library.storage.requests[count:] if method == "PUT" and "/files/" in key]


@pytest.mark.parametrize(("harm", "code", "status"), [
    ("down", "library_storage_unreachable", 503), ("damage", "library_file_damaged", 502),
    ("lose", "library_file_lost", 410), ("wipe", "library_storage_unreachable", 503), ("no_room", "library_no_room", 507)])
def test_a_file_that_cannot_be_brought_back_says_why_and_leaves_nothing_half_written(library, monkeypatch, harm, code, status):
    path = library.add(flac(), ".flac")
    library.run()
    library.leave_only_there(path)
    key = "library/" + library.copies.stored("library-1", path.name).key
    if harm == "down":
        library.storage.down = True
    elif harm == "wipe":
        library.storage.wipe()
    elif harm == "no_room":
        monkeypatch.setattr(library_files, "FREE_BYTES_KEPT", 1 << 62)
    else:
        getattr(library.storage, harm)(key)
    with pytest.raises(library_files.FileAway) as caught:
        library_files.read(path)
    assert (caught.value.code, caught.value.status_code) == (code, status)
    assert not list(library.folder.iterdir()) and library_files.kept(path)


def test_a_file_cut_off_on_its_way_is_not_kept(library):
    path = library.add(flac(b"x" * 5000), ".flac")
    library.run()
    library.leave_only_there(path)
    library.storage.cut_after = 100
    with pytest.raises(library_files.FileAway):
        library_files.read(path)
    assert not list(library.folder.iterdir())
    library.storage.cut_after = None
    assert library_files.read(path) == flac(b"x" * 5000)


def test_a_file_deleted_while_it_is_on_its_way_does_not_come_back(library):
    path, fetch = library.add(flac(), ".flac"), library.store.fetch
    library.run()
    library.leave_only_there(path)

    def slow(key, target, *, size):
        found = fetch(key, target, size=size)
        library_files.let_go(path)
        return found

    library.store.fetch = slow
    with pytest.raises(FileNotFoundError):
        library_files.read(path)
    assert not path.exists() and not library_files.kept(path)


def test_model_files_and_files_of_an_older_cleaner_are_brought_back_by_themselves(library, monkeypatch):
    model, picture = library.add(b"weights", ".safetensors"), library.add(png(5), ".png")
    library.run()
    library.leave_only_there(model, picture)
    library.run()
    assert model.exists() and not picture.exists()
    monkeypatch.setattr(prompt_metadata_migration, "VERSION", prompt_metadata_migration.VERSION + 1)
    library.run()
    assert picture.exists()
    library.run()
    assert library.copies.stored("library-1", picture.name).clean_version == prompt_metadata_migration.VERSION


def test_without_a_storage_only_the_folder_counts(tmp_path):
    with rig(tmp_path) as library:
        path = library.add(flac(), ".flac")
        assert library_files.stat(path).here and library_files.read(path) == flac()
        path.unlink()
        assert not library_files.kept(path) and library_files.names(library.folder, ["x"]) == {"x"}
        with pytest.raises(FileNotFoundError):
            library_files.read(path)
        assert not library.storage.requests


def test_a_write_that_fails_at_the_last_step_leaves_no_file(library, monkeypatch):
    path = library.add(flac(), ".flac")
    library.run()
    library.leave_only_there(path)
    replace = os.replace

    def full(source, target):
        if str(target) == str(path):
            raise OSError(errno.ENOSPC, "no space")
        return replace(source, target)

    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError):
        library_files.read(path)
    assert not list(library.folder.iterdir())
