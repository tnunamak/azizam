"""Only invented temporary SQLite fixtures; no application or service imports."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import stat
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location(
    "invent_history", Path(__file__).resolve().parents[1] / "scripts/perf/invent_history.py"
)
assert SPEC is not None and SPEC.loader is not None
invent = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(invent)
NOW = 1798480277
PEOPLE = [f"usr_{i}" for i in range(6)]
APPS = [(f"app_{i}", PEOPLE[i % len(PEOPLE)]) for i in range(40)]
RECEIPTS = """
CREATE TABLE schema_version (version INTEGER NOT NULL);
INSERT INTO schema_version VALUES (2);
CREATE TABLE receipts (
 request_id TEXT PRIMARY KEY, created_at INTEGER NOT NULL, protocol TEXT, intent TEXT,
 path TEXT, app_profile TEXT, app_id TEXT, api_key_name TEXT, status TEXT, job_id TEXT,
 parent_request_id TEXT, receipt_json TEXT NOT NULL
);
CREATE INDEX receipts_created_at ON receipts(created_at);
CREATE TABLE receipt_history (singleton INTEGER PRIMARY KEY CHECK(singleton=1), floor INTEGER NOT NULL);
INSERT INTO receipt_history VALUES(1,0);
"""
MEDIA = """
CREATE TABLE media_jobs (
 job_id TEXT PRIMARY KEY, request_id TEXT, intent TEXT NOT NULL, workflow TEXT,
 backend TEXT, status TEXT NOT NULL, progress INTEGER NOT NULL DEFAULT 0, error TEXT,
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, app_profile TEXT, api_key_name TEXT,
 parent_request_id TEXT, job_json TEXT NOT NULL, maker_person_id TEXT, maker_credential_id TEXT,
 maker_connection_id TEXT
);
CREATE UNIQUE INDEX media_jobs_unique_request_id ON media_jobs(request_id)
 WHERE request_id IS NOT NULL AND request_id != '';
CREATE TABLE media_job_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, created_at INTEGER NOT NULL,
 event_type TEXT NOT NULL, payload_json TEXT NOT NULL, sequence INTEGER,
 source TEXT NOT NULL DEFAULT 'unavailable', attempt_number INTEGER,
 FOREIGN KEY (job_id) REFERENCES media_jobs(job_id)
);
CREATE UNIQUE INDEX media_job_event_sequence ON media_job_events(job_id,sequence);
CREATE TRIGGER media_job_event_assign_sequence AFTER INSERT ON media_job_events WHEN NEW.sequence IS NULL
 BEGIN UPDATE media_job_events SET sequence=(SELECT COALESCE(MAX(sequence),0)+1 FROM media_job_events
 WHERE job_id=NEW.job_id) WHERE id=NEW.id; END;
CREATE TABLE media_job_asset_origins (
 asset_id TEXT NOT NULL, job_id TEXT NOT NULL, origin_id TEXT NOT NULL,
 PRIMARY KEY(asset_id,job_id), FOREIGN KEY(job_id) REFERENCES media_jobs(job_id) ON DELETE CASCADE
);
CREATE TABLE media_jobs_schema_version (version INTEGER NOT NULL);
INSERT INTO media_jobs_schema_version VALUES(6);
"""


def base(tmp_path: Path, name: str = "state") -> Path:
    folder = tmp_path / name
    folder.mkdir(mode=0o700)
    (folder / "invented").touch()
    (folder / "images").mkdir(mode=0o700)
    for filename, schema in (("receipts.db", RECEIPTS), ("media_jobs.db", MEDIA)):
        with sqlite3.connect(folder / filename) as db:
            db.executescript(schema)
    return folder


def run(folder: Path, files: bool = False):
    return invent.build(folder, PEOPLE, APPS, 30, 300, 60, 1, NOW, files)


def snapshot(folder: Path) -> dict:
    return {str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*") if path.is_file() and not path.is_symlink()}


def rows(folder: Path, filename: str, query: str) -> list:
    with sqlite3.connect(folder / filename) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(query)]


def test_amounts_columns_links_and_floor(tmp_path):
    folder = base(tmp_path)
    summary = run(folder)
    receipts = rows(folder, "receipts.db", "SELECT * FROM receipts ORDER BY request_id")
    jobs = rows(folder, "media_jobs.db", "SELECT * FROM media_jobs ORDER BY job_id")
    origins = rows(folder, "media_jobs.db", "SELECT * FROM media_job_asset_origins")
    events = rows(folder, "media_jobs.db", "SELECT * FROM media_job_events ORDER BY job_id,sequence")
    by_request = {r["request_id"]: r for r in receipts}
    assert len(receipts) == summary["rows"]["main.receipts"] == 300
    assert len(origins) == summary["rows"]["media.media_job_asset_origins"] == 60
    assert len(jobs) == summary["rows"]["media.media_jobs"]
    assert len(events) == summary["rows"]["media.media_job_events"]
    assert not list((folder/"images").iterdir())
    for r in receipts:
        value = json.loads(r["receipt_json"])
        for key in ("request_id", "protocol", "intent", "path", "app_id", "status", "job_id", "parent_request_id"):
            assert r[key] == value[key]
        assert r["created_at"] * 1000 == value["accepted_at_ms"]
        assert value["accepted_at_ms"] <= value["started_at_ms"] <= value["finished_at_ms"] <= NOW*1000
        assert value["updated_at_ms"] == value["finished_at_ms"]
        assert set(invent.NULL_RECEIPT) <= value.keys()
        assert value["owner_key_hash"] == "app:" + r["app_id"]
        if r["parent_request_id"]:
            assert r["parent_request_id"] in by_request
        if value["usage"]:
            usage = value["usage"]
            assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    for j in jobs:
        value = json.loads(j["job_json"])
        for key in ("job_id", "request_id", "intent", "workflow", "status", "progress",
                    "created_at", "updated_at", "maker_person_id"):
            assert j[key] == value[key]
        assert value["created_at"] <= value["started_at"] <= value["finished_at"] <= NOW
        assert by_request[j["request_id"]]["job_id"] == j["job_id"]
        attached = [o for o in origins if o["job_id"] == j["job_id"]]
        assert 1 <= len(attached) <= 4
        assert {o["asset_id"] for o in attached} == {a["asset_id"] for a in value["assets"]}
        assert all(o["origin_id"] == j["request_id"] for o in attached)
        trace = [e for e in events if e["job_id"] == j["job_id"]]
        assert 4 <= len(trace) <= 8
        assert [e["sequence"] for e in trace] == list(range(1, len(trace)+1))
        assert [e["created_at"] for e in trace] == sorted(e["created_at"] for e in trace)
        assert all(j["created_at"] <= e["created_at"] <= j["updated_at"] for e in trace)
    assert rows(folder, "receipts.db", "SELECT floor FROM receipt_history")[0]["floor"] == min(
        r["created_at"] for r in receipts)
    assert rows(folder, "media_jobs.db", "PRAGMA foreign_key_check") == []


def test_file_hashes_metadata_and_silent_wave(tmp_path):
    folder = base(tmp_path)
    run(folder, files=True)
    for row in rows(folder, "media_jobs.db", "SELECT job_json FROM media_jobs"):
        for asset in json.loads(row["job_json"])["assets"]:
            prefix, digest = asset["asset_id"].split("_", 1)
            suffix = {"img": "png", "aud": "wav", "vid": "mp4"}[prefix]
            path = folder / "images" / f"{digest}.{suffix}"
            assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
            note = path.with_suffix(".meta.json")
            value = json.loads(note.read_text())
            assert value["asset_id"] == asset["asset_id"]
            assert value["owner_key_hashes"] == []
            assert stat.S_IMODE(path.stat().st_mode) == stat.S_IMODE(note.stat().st_mode) == 0o600
    # Exercise each output container even when this random sample lacks a kind.
    for index, (intent, suffix) in enumerate((("image.generate", "png"), ("audio.speech", "wav"),
                                              ("video.generate", "mp4")), start=1000):
        item = invent.asset(folder, 1, index, intent, NOW, True)
        digest = item["asset_id"].split("_", 1)[1]
        path = folder / "images" / f"{digest}.{suffix}"
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        if suffix == "png":
            assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
            assert b"tEXt" in path.read_bytes()
        elif suffix == "wav":
            with wave.open(str(path), "rb") as sound:
                assert (sound.getframerate(), sound.getnframes()) == (8000, 400)
                assert sound.readframes(400) == b"\0" * 800


def test_repeatable_rows_and_uneven_use(tmp_path):
    a, b = base(tmp_path, "first"), base(tmp_path, "second")
    run(a)
    run(b)
    for filename, tables in (("receipts.db", ("receipts", "receipt_history")),
                             ("media_jobs.db", ("media_jobs", "media_job_events", "media_job_asset_origins"))):
        for table in tables:
            assert rows(a, filename, f"SELECT * FROM {table} ORDER BY rowid") == rows(
                b, filename, f"SELECT * FROM {table} ORDER BY rowid")
    use = rows(a, "receipts.db", "SELECT app_id, count(*) AS n FROM receipts GROUP BY app_id")
    counts = {p: sum(r["n"] for r in use if dict(APPS)[r["app_id"]] == p) for p in PEOPLE}
    assert 105 <= counts[PEOPLE[0]] <= 225
    assert max(r["n"] for r in use) >= 5 * min(r["n"] for r in use)


def assert_refused(folder: Path, match: str):
    before = snapshot(folder)
    with pytest.raises(ValueError, match=match):
        run(folder)
    assert snapshot(folder) == before


def test_refuse_missing_marker_without_writes(tmp_path):
    folder = base(tmp_path)
    (folder/"invented").unlink()
    assert_refused(folder, "invented marker")


def test_refuse_missing_table_without_writes(tmp_path):
    folder = base(tmp_path)
    with sqlite3.connect(folder/"media_jobs.db") as db:
        db.execute("DROP TABLE media_job_asset_origins")
    assert_refused(folder, "required table or column missing")


def test_refuse_missing_column_without_writes(tmp_path):
    folder = base(tmp_path)
    with sqlite3.connect(folder/"receipts.db") as db:
        db.execute("ALTER TABLE receipts DROP COLUMN path")
    assert_refused(folder, "required table or column missing")


def test_refuse_large_store_without_writes(tmp_path):
    folder = base(tmp_path)
    with sqlite3.connect(folder/"receipts.db") as db:
        db.executemany("INSERT INTO receipts(request_id,created_at,receipt_json) VALUES(?,?,?)",
                       ((f"base_{i}", NOW, "{}") for i in range(1001)))
    assert_refused(folder, "more than 1000 rows")
    other = base(tmp_path, "other")
    with sqlite3.connect(other/"media_jobs.db") as db:
        db.executemany(
            "INSERT INTO media_jobs(job_id,intent,status,created_at,updated_at,job_json) VALUES(?,?,?,?,?,?)",
            ((f"base_{i}", "image.generate", "succeeded", NOW, NOW, "{}") for i in range(1001)),
        )
    assert_refused(other, "more than 1000 rows")


def test_refuse_low_disk_without_writes(tmp_path, monkeypatch):
    folder = base(tmp_path)
    monkeypatch.setattr(invent.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    assert_refused(folder, "too little free disk")


def test_refuse_second_small_run_without_writes(tmp_path):
    folder = base(tmp_path)
    run(folder)
    assert_refused(folder, "already contains an invented history")


def test_refuse_linked_db_without_writes(tmp_path):
    import os

    folder = base(tmp_path)
    linked = tmp_path/"same-fake-db"
    os.link(folder/"receipts.db", linked)
    try:
        assert_refused(folder, "regular, unlinked receipts.db")
    finally:
        assert linked.read_bytes() == (folder/"receipts.db").read_bytes()


def test_existing_rows_untouched(tmp_path):
    folder = base(tmp_path)
    with sqlite3.connect(folder/"receipts.db") as db:
        db.execute("INSERT INTO receipts(request_id,created_at,receipt_json) VALUES(?,?,?)",
                   ("base_fixture", NOW-1, '{"fixture":true}'))
    saved = rows(folder, "receipts.db", "SELECT * FROM receipts WHERE request_id='base_fixture'")
    run(folder)
    assert rows(folder, "receipts.db", "SELECT * FROM receipts WHERE request_id='base_fixture'") == saved
    assert rows(folder, "receipts.db", "SELECT count(*) AS n FROM receipts") == [{"n": 301}]


def test_cli_reports_refusal_with_code_two(tmp_path, capsys):
    folder = base(tmp_path)
    (folder/"invented").unlink()
    people = tmp_path/"people.json"
    people.write_text(json.dumps({"people": [{"id": p} for p in PEOPLE],
                                  "apps": [{"id": a, "person": p} for a,p in APPS]}))
    before = snapshot(folder)
    code = invent.main(["--state", str(folder), "--people", str(people), "--size", "month",
                        "--requests", "300", "--items", "60", "--now", str(NOW), "--no-files"])
    output = capsys.readouterr()
    assert code == 2 and not output.out and "invented marker" in output.err
    assert len(output.err.strip().splitlines()) == 1
    assert snapshot(folder) == before
