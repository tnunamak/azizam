"""The reader of expiry facts, over stores made by the real schemas and invented songs."""
import json
import os
import sqlite3
from contextlib import closing

import pytest

from gateway import admin_store, app_expiry_facts as reader, media_jobs, receipt_store
from gateway.app_expiry import Rule, decide

DAY = 86400
NOW = 100 * DAY
RULES = {"robot": Rule(7, 0, "expire")}


class Library:
    def __init__(self, root):
        self.folder = root / "images"
        self.folder.mkdir()
        self.admin, self.jobs, self.receipts = root / "admin.db", root / "jobs.db", root / "receipts.db"
        admin_store.init_db(self.admin)
        media_jobs.init_db(self.jobs)
        receipt_store.init_db(self.receipts)
        self.write(self.admin, "PRAGMA foreign_keys=OFF")
        for app, kind, owner in (("robot", "service", "ann"), ("mine", "personal", "ann")):
            self.write(self.admin, "INSERT INTO apps(id, kind, name, owner_user_id, created_at) VALUES (?,?,?,?,1)",
                       app, kind, app, owner)

    @staticmethod
    def write(path, sql, *values):
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(sql, values)

    def song(self, number=1, *, suffix=".flac", sidecar=None, job=None, status="succeeded"):
        digest = f"{number:064x}"
        path = self.folder / f"{digest}{suffix}"
        path.write_bytes(b"sound")
        os.utime(path, (DAY, DAY))
        if sidecar is None:
            sidecar = {"owner_key_hashes": ["app:robot"], "claims": {"app:robot": {"at": DAY}}}
        if sidecar is not False:
            text = sidecar if isinstance(sidecar, str) else json.dumps(sidecar)
            (self.folder / f"{digest}.meta.json").write_text(text)
        if job is not False:
            self.write(self.jobs, "INSERT INTO media_jobs(job_id, intent, status, created_at, updated_at, job_json) "
                       "VALUES (?, 'audio.generate', ?, 1, ?, ?)", f"job{number}", status, DAY, json.dumps(job or {"app_id": "robot"}))
            self.write(self.jobs, "INSERT INTO media_job_asset_origins VALUES (?, ?, ?)", f"aud_{digest}", f"job{number}", f"req{number}")
        return f"aud_{digest}"

    def facts(self, only=None):
        return reader.read_facts(self.folder, admin_db=self.admin, jobs_db=self.jobs, receipts_db=self.receipts, only=only)

    def reason(self):
        (fact,) = self.facts()
        verdict = decide(fact, RULES, NOW)
        return verdict.reason or verdict.state


@pytest.fixture
def library(tmp_path):
    return Library(tmp_path)


def test_an_old_song_of_a_service_app_would_go(library):
    library.song()
    assert library.reason() == "expires"


@pytest.mark.parametrize(("song", "reason"), [
    ({"job": False}, "not_a_creation"),
    ({"sidecar": False}, "no_owner"),
    ({"sidecar": "{half"}, "no_owner"),
    ({"sidecar": {"owner_key_hashes": "app:robot"}}, "no_owner"),
    ({"sidecar": {"owner_key_hashes": ["app:robot", "a-key"]}}, "owner_without_rule"),
    ({"sidecar": {"owner_key_hashes": ["app:robot"], "maker_person_ids": ["ann"]}}, "person_made"),
    ({"job": {"app_id": "robot", "maker_person_id": "ann"}}, "person_made"),
    ({"job": {"app_id": "mine"}}, "person_made"),
    ({"job": {"app_id": "gone"}}, "maker_unknown"),
    ({"job": {"other": 1}}, "maker_unknown"),
    ({"sidecar": {"owner_key_hashes": ["app:robot"], "claims": {"app:robot": {"at": 1, "keep": True}}}}, "kept"),
    ({"sidecar": {"owner_key_hashes": ["app:robot"], "claims": "damaged"}}, "kept"),
    ({"sidecar": {"owner_key_hashes": ["app:robot"], "claims": None}}, "kept"),
    ({"sidecar": {"owner_key_hashes": ["app:robot"]}}, "expires"),  # stored before claims existed
    ({"sidecar": {"owner_key_hashes": ["app:robot"], "claims": {"app:robot": {"at": NOW - DAY}}}}, "too_young"),
    ({"sidecar": {"owner_key_hashes": ["app:robot"], "claims": {"app:robot": {"at": "yesterday"}}}}, "age_unknown"),
    *[({"sidecar": {"owner_key_hashes": ["app:robot"], "claims": {"app:robot": {"at": at}}}}, "age_unknown")
      for at in (float("nan"), float("inf"), -1, True, 1e18, None)],
    ({"sidecar": {"owner_key_hashes": ["app:robot"], "claims": {"app:robot": {"name": "Song"}}}}, "age_unknown"),
    ({"status": "running"}, "held"),
])
def test_what_keeps_a_song(library, song, reason):
    library.song(**song)
    assert library.reason() == reason


@pytest.mark.parametrize(("claim", "reason"), [({"at": DAY}, "unmarked"), ({"at": DAY, "keep": False}, "expires")])
def test_by_default_only_a_song_its_app_threw_away_goes(library, claim, reason):
    library.song(sidecar={"owner_key_hashes": ["app:robot"], "claims": {"app:robot": claim}})
    verdict = decide(library.facts()[0], {"robot": Rule(7, 0)}, NOW)
    assert (verdict.reason or verdict.state) == reason


def test_the_receipt_can_name_the_person(library):
    library.song()
    library.write(library.receipts, "INSERT INTO receipts(request_id, created_at, intent, receipt_json) VALUES ('req1', 1, 'audio.generate', ?)",
                  json.dumps({"app_id": "robot", "maker_person_id": "ann"}))
    assert library.reason() == "person_made"


@pytest.mark.parametrize("hold", [
    "INSERT INTO media_input_lease VALUES ('l', ?, 'app:robot', 'job', 'j', 1, NULL)",
    "INSERT INTO media_input_effect VALUES ('e', 'app:robot', ?, 1)",
    "INSERT INTO media_input_created VALUES (?, 'app:robot', 1)",
])
def test_a_hold_keeps_the_song(library, hold):
    library.write(library.jobs, hold, library.song())
    assert library.reason() == "held"


def test_a_released_hold_does_not(library):
    library.write(library.jobs, "INSERT INTO media_input_lease VALUES ('l', ?, 'app:robot', 'job', 'j', 1, 2)", library.song())
    assert library.reason() == "expires"


def test_other_files_are_not_songs(library):
    library.song(suffix=".png")
    (library.folder / "notes.flac").write_bytes(b"x")
    assert library.facts() == []


def test_the_newest_of_all_times_counts(library):
    library.song()
    library.write(library.jobs, "UPDATE media_jobs SET updated_at = ?", int(NOW - DAY))
    assert library.reason() == "too_young"


def test_a_missing_folder_or_store_ends_the_read(library, capsys):
    library.song()
    stores = ["--app", "robot", "--admin-db", str(library.admin), "--jobs-db", str(library.jobs), "--receipts-db"]
    assert reader.main(["--library", str(library.folder / "away"), *stores, str(library.receipts)]) == 1
    away = library.folder.parent / "away.db"
    assert reader.main(["--library", str(library.folder), *stores, str(away)]) == 1
    assert not away.exists()
    assert "Nothing was counted" in capsys.readouterr().err


def test_a_future_share_store_stops_expiry_until_it_is_read(library):
    library.song()
    library.write(library.jobs, "CREATE TABLE asset_shares (asset_id TEXT)")
    with pytest.raises(RuntimeError):
        library.facts()


def test_the_command_counts_and_changes_nothing(library, capsys):
    asset = library.song()
    before = {path: path.read_bytes() for path in library.folder.parent.rglob("*") if path.is_file()}
    command = ["--library", str(library.folder), "--app", "robot", "--admin-db", str(library.admin),
               "--jobs-db", str(library.jobs), "--receipts-db", str(library.receipts)]
    for choice, would_go in (([], []), (["--unmarked", "expire"], [asset])):
        assert reader.main([*command, *choice]) == 0
        assert json.loads(capsys.readouterr().out)["would_go"] == would_go
    after = {path: path.read_bytes() for path in library.folder.parent.rglob("*") if path.is_file()}
    assert {p: b for p, b in after.items() if not p.name.endswith(("-shm", "-wal"))} == {
        p: b for p, b in before.items() if not p.name.endswith(("-shm", "-wal"))}


def test_more_songs_need_no_more_queries(library, monkeypatch):
    seen = []
    connect = sqlite3.connect

    def counting(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(seen.append)
        return conn

    library.song(1)
    monkeypatch.setattr(reader.sqlite3, "connect", counting)
    library.facts()
    one = len(seen)
    monkeypatch.undo()
    for number in range(2, 12):
        library.song(number)
    seen.clear()
    monkeypatch.setattr(reader.sqlite3, "connect", counting)
    assert len(library.facts()) == 11
    assert len(seen) == one


def test_one_song_reads_as_it_does_among_all(library):
    first, second = library.song(1), library.song(2, job={"app_id": "robot", "maker_person_id": "ann"})
    everything = {fact.asset_id: fact for fact in library.facts()}
    assert library.facts(first) == [everything[first]]
    assert library.facts(second) == [everything[second]]
    assert library.facts("aud_" + "f" * 64) == []
