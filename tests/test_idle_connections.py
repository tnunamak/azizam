"""One idle connection keeps a store's log open; nothing else about the store changes."""
import asyncio
import inspect
import sqlite3
from pathlib import Path

import pytest

from gateway import idle_connections, media_jobs, receipt_store, sqlite_startup
from gateway.idle_connections import IdleConnections


def log_of(path: Path) -> Path:
    return Path(f"{path}-wal")


def begin(path: Path, name: str) -> None:
    receipt_store.begin({"request_id": name, "protocol": "openai", "path": "/v1/chat/completions"}, path=path)


@pytest.fixture
def receipts(tmp_path):
    path = tmp_path / "receipts.db"
    receipt_store.init_db(path)
    return path


@pytest.fixture
def held(receipts):
    held = IdleConnections([receipts])
    held.fold()
    yield held
    held.close()


def test_a_write_no_longer_folds_and_deletes_the_log(receipts, held):
    begin(receipts, "r1")
    assert log_of(receipts).stat().st_size > 0
    held.close()
    assert not log_of(receipts).exists()
    begin(receipts, "r2")
    assert not log_of(receipts).exists()  # without the idle connection every write pays for it


def test_a_fold_empties_the_log_and_deleted_text_is_gone_from_both_files(tmp_path):
    path = tmp_path / "media_jobs.db"
    media_jobs.init_db(path)
    held = IdleConnections([path])
    held.fold()
    secret = "a sentence somebody deleted"
    try:
        with media_jobs.connection(path) as conn:
            conn.execute("CREATE TABLE note (text TEXT)")
            conn.execute("INSERT INTO note VALUES (?)", (secret,))
            conn.commit()
        held.fold()
        assert secret.encode() in path.read_bytes()
        with media_jobs.connection(path) as conn:
            conn.execute("DELETE FROM note")
            conn.commit()
        held.fold()
        assert log_of(path).stat().st_size == 0
        assert secret.encode() not in path.read_bytes()
    finally:
        held.close()


def test_it_holds_no_transaction_and_a_busy_store_is_folded_later(receipts, held):
    begin(receipts, "r1")
    with sqlite3.connect(receipts, timeout=0) as writer:
        writer.execute("BEGIN IMMEDIATE")  # fails if the idle connection held the write lock
        held.fold()                        # busy: gives up, and says nothing
        writer.rollback()
    writer.close()
    assert log_of(receipts).stat().st_size > 0
    held.fold()
    assert log_of(receipts).stat().st_size == 0


def test_a_replaced_file_is_noticed_and_a_missing_one_is_not_created(receipts, held, tmp_path):
    other = tmp_path / "restored.db"
    receipt_store.init_db(other)
    begin(other, "restored")
    for old in (receipts, log_of(receipts), Path(f"{receipts}-shm")):
        old.unlink(missing_ok=True)
    held.fold()
    assert not receipts.exists()
    other.rename(receipts)
    held.fold()
    begin(receipts, "new")
    assert log_of(receipts).stat().st_size > 0
    assert receipt_store.count(receipts) == 2


def test_a_failure_is_reported_and_tried_again(receipts, monkeypatch, capsys):
    held = IdleConnections([receipts])
    monkeypatch.setattr(idle_connections, "connect", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("disk")))
    held.fold()
    assert "receipts.db: idle connection failed" in capsys.readouterr().out
    monkeypatch.setattr(idle_connections, "connect", sqlite_startup.connect)
    held.fold()
    begin(receipts, "r1")
    assert log_of(receipts).stat().st_size > 0
    held.close()


def test_held_only_inside_the_block_and_folded_again_and_again(receipts, monkeypatch):
    monkeypatch.setattr(idle_connections, "FOLD_EVERY_S", 0.01)

    async def run():
        async with idle_connections.held_open([receipts]):
            begin(receipts, "r1")
            for _ in range(500):
                if log_of(receipts).stat().st_size == 0:
                    break
                await asyncio.sleep(0.01)
            assert log_of(receipts).stat().st_size == 0
    asyncio.run(run())
    assert not log_of(receipts).exists()


def test_the_gateway_holds_both_stores_while_it_serves():
    import proxy
    source = inspect.getsource(proxy.lifespan)
    assert "idle_connections.held_open((receipt_store.DB_PATH, media_jobs.DB_PATH))" in source
