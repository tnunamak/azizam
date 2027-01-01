"""The storage is the Library's home: this computer keeps the files used last, and no file is ever without a whole copy."""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from gateway import library_files, library_sync, prompt_metadata_migration
from gateway.library_store import StoreError
from gateway.library_sync import UNUSED_S
from gateway.prompt_metadata_migration import CACHE_MUTATION_LOCK
from tests.library_storage_rig import flac, png, rig


@pytest.fixture
def library(tmp_path, monkeypatch):
    """Every file here was made long before the rig's clock, and the readers look at that same clock."""
    monkeypatch.setattr(library_sync, "MANIFEST_EVERY_S", 0)
    with rig(tmp_path) as made:
        monkeypatch.setattr(library_files, "time", SimpleNamespace(time=made.clock))
        made.connect()
        made.run()
        yield made


def keep(library, size: int | None) -> None:
    library.now = library.files.connected = replace(library.now, keep_here=size)


def songs(library, count: int = 3) -> list:
    return [library.add(flac(bytes([number]) * 100), ".flac") for number in range(count)]


def here(paths) -> list[bool]:
    return [path.exists() for path in paths]


def test_the_files_used_last_stay_and_the_others_still_open(library):
    paths, model = songs(library, 4), library.add(b"weights" * 100, ".safetensors")
    contents = {path: path.read_bytes() for path in paths}
    library.run()
    library.clock.now += 1
    library_files.here(paths[0])
    library.clock.now += 1
    library_files.here(paths[2])
    library.clock.now += UNUSED_S + 1
    keep(library, 2 * len(contents[paths[0]]))
    library.run()
    assert here(paths) == [True, False, True, False] and model.exists()     # a model file is not counted either
    for path, content in contents.items():
        assert library_files.kept(path) and library_files.read(path) == content
    assert all(here(paths))         # each was just used, so nothing goes yet
    library.run()
    assert all(here(paths)) and not library.sync.trouble
    library.clock.now += UNUSED_S + 1
    library.run()
    assert sum(here(paths)) == 2


def test_nothing_goes_that_is_new_or_that_a_new_computer_could_not_find(library, monkeypatch):
    paths = songs(library)
    library.clock.now = paths[0].stat().st_ctime + UNUSED_S - 60
    keep(library, 1)
    library.run()
    assert all(here(paths))
    library.clock.now += 120
    monkeypatch.setattr(library_sync, "MANIFEST_EVERY_S", 10 ** 9)
    library.sync._manifest = replace(library.sync._manifest, keys=frozenset())
    library.run()
    assert all(here(paths))
    monkeypatch.setattr(library_sync, "MANIFEST_EVERY_S", 0)
    library.run()
    assert not any(here(paths))


@pytest.mark.parametrize("harm", ["lost", "damaged", "shorter"])
def test_a_copy_that_is_not_whole_is_sent_again_before_the_file_goes(library, harm):
    [path] = songs(library, 1)
    content = path.read_bytes()
    library.run()
    key = "library/" + library.files.stored(path.name).key
    if harm == "lost":
        library.storage.lose(key)
    else:
        library.storage.objects[key] = content[:-1] + (b"~" if harm == "damaged" else b"")
    keep(library, 1)
    library.run()
    assert path.exists() and library.storage.objects[key] == content
    library.clock.now += library_sync.DAMAGED_AGAIN_S + 1
    library.run()
    assert not path.exists() and library_files.read(path) == content


def test_a_file_that_is_being_deleted_is_not_sent_again(library, monkeypatch):
    [path] = songs(library, 1)
    library.run()
    key = "library/" + library.files.stored(path.name).key
    library.storage.lose(key)
    keep(library, 1)
    digest_of = library_sync.sha256_of

    def slow(path):
        found = digest_of(path)
        library_files.let_go(path)
        return found

    monkeypatch.setattr(library_sync, "sha256_of", slow)
    library.run()
    assert key not in library.storage.objects


def test_a_full_storage_still_loses_deleted_files_and_this_disk_is_freed(library, tmp_path):
    deleted, old = songs(library, 2)
    library.run()
    library.copies.retire_name(deleted.name)
    deleted.unlink()
    waiting = [library.add(flac(tail), ".flac") for tail in (b"a", b"b")]
    library.storage.full = True
    library.clock.now += UNUSED_S + 1
    keep(library, 0)
    for _ in range(2):      # a restart must not take the list, which still names the deleted file, for a lost database
        with pytest.raises(StoreError, match="full"):
            library.run()
        assert list(library.stored()) == [library.copies.stored("library-1", old.name).key]
        assert here([old, *waiting]) == [False, True, True]
        library.sync = library_sync.LibrarySync(library.files, lambda: tmp_path / "clean.db", clock=library.clock)
    library.storage.full = False
    library.clock.now += 700
    library.run()
    rows = json.loads(library.storage.objects["library/manifest.json"])["files"]
    assert {row["name"] for row in rows} == library.names() == {path.name for path in (old, *waiting)}


def test_a_storage_that_is_off_or_is_another_one_takes_nothing_away(library):
    paths = songs(library)
    library.run()
    keep(library, 1)
    library.storage.down = True
    with pytest.raises(StoreError):
        library.run()
    library.storage.down = False
    held = library.storage.objects.pop("library/library.json")
    with pytest.raises(StoreError):
        library.run()
    assert all(here(paths))
    library.storage.objects["library/library.json"] = held
    library.run()
    assert not any(here(paths))


@pytest.mark.parametrize("meanwhile", ["used", "deleted", "let go", "changed", "disconnected", "reconnected"])
def test_what_happens_while_the_copy_is_read_back_wins(library, monkeypatch, meanwhile):
    [path] = songs(library, 1)
    library.run()
    keep(library, 1)
    fetch = library.store.fetch

    def act():
        if meanwhile == "used":
            library_files.here(path)
        elif meanwhile == "deleted":
            with CACHE_MUTATION_LOCK:
                library_files.let_go(path)
                path.unlink()
        elif meanwhile == "let go":     # a delete that broke off before the file went
            library_files.let_go(path)
        elif meanwhile == "changed":
            path.write_bytes(flac(b"newer"))
        elif meanwhile == "disconnected":
            library.files.connected = None
        else:
            library.files.connected = replace(library.now)

    def slow(key, target, *, size):
        found = fetch(key, target, size=size)
        act()
        return found

    monkeypatch.setattr(library.store, "fetch", slow)
    library.run()
    assert path.exists() == (meanwhile != "deleted")
    library.files.connected = library.now
    assert library_files.kept(path) == (meanwhile != "deleted")
    if meanwhile == "changed":
        assert path.read_bytes() == flac(b"newer")


def test_everything_comes_back_when_the_owner_wants_it_here(library, monkeypatch):
    paths = songs(library)
    library.run()
    keep(library, 1)
    library.run()
    assert not any(here(paths))
    keep(library, None)
    monkeypatch.setattr(library_files.shutil, "disk_usage", lambda _path: SimpleNamespace(free=1024))
    library.run()
    assert library.sync.no_room and not any(here(paths))
    monkeypatch.undo()
    library.run()
    assert all(here(paths)) and not library.sync.no_room


def test_files_that_a_new_cleaner_rewrites_do_not_fill_the_disk(library, monkeypatch):
    pictures = [library.add(png(shade), ".png") for shade in range(6)]
    library.run()
    keep(library, 1)
    library.run()
    assert not any(here(pictures))
    monkeypatch.setattr(prompt_metadata_migration, "VERSION", prompt_metadata_migration.VERSION + 1)
    monkeypatch.setattr(library_sync, "PASSING_BYTES", 2 * library.files.stored(pictures[0].name).size - 2)
    library.clock.now = pictures[0].parent.stat().st_ctime      # today: a file that is written now is new in the folder
    cleaned, strip = set(), prompt_metadata_migration.strip_cached_assets

    def rewrite(folder, *more, **how):
        for path in folder.glob("*.png"):
            if path not in cleaned:
                other = path.with_suffix(".new")
                other.write_bytes(path.read_bytes() + b"cleaner")
                other.replace(path)
                cleaned.add(path)
        return strip(folder, *more, **how)

    monkeypatch.setattr(prompt_metadata_migration, "strip_cached_assets", rewrite)
    for _ in range(8):
        library.run()
        assert sum(here(pictures)) <= 2
    assert cleaned == set(pictures) and not any(here(pictures))
    assert [library_files.read(path) for path in pictures] == [png(shade) for shade in range(6)]


def test_a_new_cleaner_waits_while_the_disk_is_nearly_full(library, monkeypatch):
    [song] = songs(library, 1)
    library.run()
    keep(library, 1)
    library.run()
    monkeypatch.setattr(prompt_metadata_migration, "VERSION", prompt_metadata_migration.VERSION + 1)
    nearly_full = SimpleNamespace(free=library_sync.PASSING_ROOM)
    with monkeypatch.context() as now:
        now.setattr(library_sync.shutil, "disk_usage", lambda _path: nearly_full)
        library.run()
        assert not song.exists() and library_files.here(song).exists()      # whoever asks still gets it
        song.unlink()
    library.run()
    assert song.exists()


def test_a_file_that_does_not_fit_does_not_hold_up_a_smaller_one(library, monkeypatch):
    large, small = library.add(flac(b"1" * 5000), ".flac"), library.add(flac(b"2"), ".flac")
    library.run()
    keep(library, 1)
    library.run()
    assert not any(here([large, small]))
    keep(library, None)
    monkeypatch.setattr(library_files.shutil, "disk_usage",
                        lambda _path: SimpleNamespace(free=library_files.FREE_BYTES_KEPT + 1000))
    library.run()
    assert here([large, small]) == [False, True] and library.sync.no_room


def test_a_new_cleaner_sees_every_file_and_they_go_again(library, monkeypatch):
    picture, used = library.add(png(5), ".png"), library.add(png(6), ".png")
    library.run()
    keep(library, 1)
    library.run()
    assert not any(here([picture, used]))
    monkeypatch.setattr(prompt_metadata_migration, "VERSION", prompt_metadata_migration.VERSION + 1)
    library.clock.now = picture.parent.stat().st_ctime      # today: a file that comes back now is new in the folder
    library.run()
    assert all(here([picture, used]))
    library_files.here(used)
    library.run()
    assert here([picture, used]) == [False, True]
    assert library.copies.stored("library-1", picture.name).clean_version == prompt_metadata_migration.VERSION
