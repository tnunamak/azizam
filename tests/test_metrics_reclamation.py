"""Telemetry reclaim must preserve history and back off of active writers."""
from pathlib import Path
import sqlite3

import pytest

import metrics_store
from gateway.metrics_writer import MetricsWriter


def seed(path: Path) -> int:
    metrics_store.init_db(path)
    now = 40 * 86400
    with sqlite3.connect(path) as connection:
        rows = [(i, "bulk", "x" * 2400, 1, 1) for i in range(450)]
        connection.executemany("INSERT INTO samples(ts, metric, tags, value, rolled) VALUES (?, ?, ?, ?, ?)", rows)
        connection.execute("INSERT INTO samples VALUES (0, 'unrolled', '', 1, 0)")
        connection.execute("INSERT INTO samples_1hour VALUES (0, 'history', '', 1, 1, 1, 1)")
    return now


def test_daily_writer_prune_reclaims_pages_but_preserves_unrolled_and_hourly_data(tmp_path):
    path = tmp_path / "metrics.db"
    now = seed(path)
    with metrics_store.reader(path) as connection:
        assert connection.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        before = connection.execute("PRAGMA page_count").fetchone()[0]
    writer = MetricsWriter(path)
    try:
        writer.wait_ready()
        assert writer.maintain("prune", now)
        writer.flush()
        with metrics_store.reader(path) as connection:
            after = connection.execute("PRAGMA page_count").fetchone()[0]
            assert 0 < before - after <= 128
            assert connection.execute("SELECT metric FROM samples").fetchall() == [("unrolled",)]
            assert connection.execute("SELECT metric FROM samples_1hour").fetchall() == [("history",)]
    finally:
        writer.close()


def test_reclaim_skips_active_writer_and_offline_conversion_requires_exclusive_use(tmp_path):
    path = tmp_path / "metrics.db"
    now = seed(path)
    with metrics_store.reader(path) as held:
        metrics_store.prune_old(held, now=now)
        assert held.execute("PRAGMA freelist_count").fetchone()[0] > 0
        worker = metrics_store.open_writer(path)
        held.execute("BEGIN IMMEDIATE")
        try:
            assert metrics_store.reclaim_pruned_pages(worker) == 0
            assert worker.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            with pytest.raises(ValueError, match="stop the gateway"):
                metrics_store.compact_offline(path)
        finally:
            worker.close()
            held.rollback()

    legacy = tmp_path / "legacy.db"
    metrics_store.init_db(legacy)
    with sqlite3.connect(legacy) as connection:
        connection.execute("PRAGMA auto_vacuum=NONE")
        connection.execute("VACUUM")
        connection.execute("INSERT INTO samples VALUES (0, 'retained', '', 1, 0)")
        assert connection.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    metrics_store.compact_offline(legacy)
    with sqlite3.connect(legacy) as connection:
        assert connection.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert connection.execute("SELECT metric FROM samples").fetchone() == ("retained",)
