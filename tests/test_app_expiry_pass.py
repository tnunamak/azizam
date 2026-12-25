"""The pass that removes expired songs, over real stores and invented songs. Every way a song can be saved is tried between
the choice and the removal, and every place where the process can stop is followed by a second pass."""
import json
import os
import sqlite3
import threading
from contextlib import closing

import pytest

from gateway import app_expiry_pass
from gateway.app_expiry import Rule
from tests.test_app_expiry_facts import DAY, NOW
from tests.test_app_expiry_facts import Library as Stores


class Stop(BaseException):
    """The process ends here."""


class World:
    def __init__(self, root):
        self.stores = Stores(root)
        self.rules = {"robot": Rule(7, 0, "expire")}
        self.words, self.audit = set(), []
        self.present = True
        self.now = NOW
        self.lock = threading.RLock()
        self.before = {}  # step name -> what happens just before it

    def step(self, name):
        action = self.before.pop(name, None)
        if action:
            action()

    def song(self, number=1, **options):
        asset = self.stores.song(number, **options)
        self.words.add(asset)
        return asset

    def files(self, asset):
        return sorted(path.name for path in self.stores.folder.glob(f"{asset[4:]}*"))

    def rows(self):
        with closing(sqlite3.connect(self.stores.jobs)) as conn:
            return dict(conn.execute("SELECT asset_id, state FROM asset_expiry"))

    def run(self, **options):
        def require_folder():
            if not self.present:
                raise OSError("the folder is away")

        def facts(only):
            if only:
                self.step("decide")
            return self.stores.facts(only) if self.present else []

        def remove(asset):
            self.step("remove")
            path = self.stores.folder / f"{asset[4:]}.flac"
            path.unlink(missing_ok=True)
            self.step("sidecar")
            path.with_name(f"{asset[4:]}.meta.json").unlink(missing_ok=True)

        def finish(asset):
            self.step("finish")
            self.words.discard(asset)
            self.audit.append(asset)
            self.step("done")

        return app_expiry_pass.run_pass(app_expiry_pass.Library(
            jobs_db=self.stores.jobs, rules=lambda: self.rules, facts=facts, require_folder=require_folder,
            lock=self.lock, remove=remove, finish=finish, now=lambda: self.now, pause=self.pause), **options)

    def pause(self, seconds):
        self.step("pause")

    def sidecar(self, asset, change):
        path = self.stores.folder / f"{asset[4:]}.meta.json"
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_an_expired_song_goes_with_its_words_and_the_others_stay(world):
    old = world.song(1)
    person = world.song(2, job={"app_id": "robot", "maker_person_id": "ann"})
    assert world.run() == {"removed": 1, "stayed": 0, "failed": 0}
    assert world.files(old) == [] and world.words == {person} and world.audit == [old]
    assert len(world.files(person)) == 2
    assert world.rows() == {old: "done"}
    assert world.run() == {"removed": 0, "stayed": 0, "failed": 0}


def test_without_a_rule_nothing_goes(world):
    world.song()
    world.rules = {}
    assert world.run()["removed"] == 0 and world.rows() == {}


SAVED = {
    "kept": lambda w, a: w.sidecar(a, lambda d: d["claims"]["app:robot"].update(keep=True)),
    "unmarked now stay": lambda w, a: w.rules.update(robot=Rule(7, 0)),
    "another owner": lambda w, a: w.sidecar(a, lambda d: d["owner_key_hashes"].append("a-key")),
    "a person named": lambda w, a: w.sidecar(a, lambda d: d.update(maker_person_ids=["ann"])),
    "made again": lambda w, a: w.sidecar(a, lambda d: d["claims"]["app:robot"].update(at=NOW)),
    "rule off": lambda w, a: w.rules.clear(),
}


@pytest.mark.parametrize("saved", SAVED)
def test_a_song_saved_after_it_was_chosen_stays(world, saved):
    asset = world.song()
    world.before["decide"] = lambda: SAVED[saved](world, asset)
    assert world.run() == {"removed": 0, "stayed": 1, "failed": 0}
    assert len(world.files(asset)) == 2 and world.words == {asset} and world.rows() == {}


def hold(world, asset, *, timeout=0.05):
    with closing(sqlite3.connect(world.stores.jobs, timeout=timeout)) as conn, conn:
        conn.execute("INSERT INTO media_input_lease VALUES ('l', ?, 'app:robot', 'job', 'j', 1, NULL)", (asset,))


def test_a_hold_taken_after_the_choice_keeps_the_song(world, monkeypatch):
    asset = world.song()
    settle = app_expiry_pass._settle

    def held_first(*args):
        hold(world, asset)
        settle(*args)

    monkeypatch.setattr(app_expiry_pass, "_settle", held_first)
    assert world.run()["stayed"] == 1
    assert len(world.files(asset)) == 2


def test_no_hold_can_land_between_the_decision_and_the_removal(world):
    asset = world.song()
    refused = []

    def try_to_hold():
        try:
            hold(world, asset)
        except sqlite3.OperationalError as error:
            refused.append(str(error))

    world.before["remove"] = try_to_hold
    assert world.run()["removed"] == 1
    assert refused == ["database is locked"]


@pytest.mark.parametrize("moment", ["decide", "remove", "sidecar", "finish", "done"])
def test_a_stop_anywhere_is_finished_by_the_next_pass(world, moment):
    asset, other = world.song(1), world.song(2, job={"app_id": "mine"})

    def stop():
        raise Stop

    world.before[moment] = stop
    with pytest.raises(Stop):
        world.run()
    assert world.rows() == {asset: "removing"}
    world.run()
    assert world.files(asset) == [] and world.words == {other} and world.rows() == {asset: "done"}
    assert len(world.files(other)) == 2


def test_a_song_saved_while_the_process_was_down_stays(world):
    asset = world.song()

    def stop():
        raise Stop

    world.before["decide"] = stop
    with pytest.raises(Stop):
        world.run()
    SAVED["kept"](world, asset)
    assert world.run()["stayed"] == 1
    assert len(world.files(asset)) == 2 and world.rows() == {}


@pytest.mark.parametrize("moment", ["start", "decide"])
def test_a_folder_that_is_away_ends_the_pass_and_loses_nothing(world, moment):
    first, second = world.song(1), world.song(2)

    def away():
        world.present = False

    if moment == "start":
        away()
    else:
        world.before["decide"] = away
    with pytest.raises(OSError):
        world.run()
    assert world.words == {first, second} and world.audit == []
    assert len(world.files(first)) == len(world.files(second)) == 2
    world.present = True
    assert world.run()["removed"] == 2


def test_one_song_that_cannot_be_removed_does_not_stop_the_others(world):
    first, second = world.song(1), world.song(2)

    def broken():
        raise PermissionError("read only")

    world.before["remove"] = broken
    assert world.run() == {"removed": 1, "stayed": 0, "failed": 1}
    assert world.words == {first} and world.rows() == {first: "removing", second: "done"}
    assert world.run()["removed"] == 1


def test_a_pass_takes_the_oldest_up_to_its_limit(world):
    songs = [world.song(number) for number in (1, 2, 3)]
    os.utime(world.stores.folder / f"{songs[0][4:]}.flac", (DAY * 3, DAY * 3))
    assert world.run(limit=2)["removed"] == 2
    assert world.words == {songs[0]}


def test_a_song_made_again_after_it_went_can_expire_again(world):
    asset = world.song()
    world.run()
    world.stores.song(1, job=False)
    world.words.add(asset)
    assert world.run()["removed"] == 1
    assert world.words == set()


def test_finished_rows_go_after_a_month(world):
    world.song()
    world.run()
    world.now += 31 * DAY
    world.run()
    assert world.rows() == {}


def in_a_thread(action):
    thread = threading.Thread(target=action)
    thread.start()
    thread.join()


def test_a_delete_in_progress_can_write_to_the_database_while_the_pass_waits(world):
    asset = world.song()
    in_a_thread(world.lock.acquire)  # a person's delete holds the files
    wrote = []

    def the_delete_ends():
        hold(world, "aud_other")
        wrote.append(True)
        world.lock = threading.RLock()

    world.before["pause"] = the_delete_ends
    assert world.run()["failed"] == 1  # the pass keeps the lock it was given: it gives up on this song for today
    assert wrote and len(world.files(asset)) == 2
    assert world.run()["removed"] == 1


def test_a_song_made_again_right_after_the_file_went_keeps_its_words(world, monkeypatch):
    asset = world.song()
    remove = app_expiry_pass._remove_file

    def made_again(*args):
        outcome = remove(*args)
        world.stores.song(1, job=False)
        return outcome

    monkeypatch.setattr(app_expiry_pass, "_remove_file", made_again)
    assert world.run()["removed"] == 1
    assert world.words == {asset} and len(world.files(asset)) == 2
