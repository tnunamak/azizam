"""Synthetic receipt aggregation; no real receipts or model calls."""
import json
import sqlite3

import pytest

from gateway.backup_model_use import backup_model_use


def test_backup_model_use_counts_successful_steps_only():
    until = 1_800_000_000
    since = until - 7 * 24 * 60 * 60
    with sqlite3.connect(":memory:") as conn:
        conn.execute(
            "CREATE TABLE receipts (created_at INTEGER NOT NULL, status TEXT, "
            "receipt_json TEXT NOT NULL)"
        )
        conn.execute("CREATE INDEX receipts_created_at ON receipts(created_at)")

        def receipt(name, model):
            return json.dumps({"requested_model": name, "metadata": {
                "model_step": {"number": 1, "of": 2, "model": model}
            }})

        conn.executemany("INSERT INTO receipts VALUES (?, ?, ?)", [
            (since, "succeeded", receipt("list-a", "current")),
            (since + 1, "failed", receipt("list-a", "current")),
            (since + 2, "succeeded", receipt("list-a", "backup")),
            (since + 3, "succeeded", receipt("list-a", "backup")),
            (since + 4, "succeeded", receipt("list-b", "different")),
            (since + 5, "succeeded", '{"requested_model":"list-a"}'),
            (since + 6, "succeeded", "{not json"),
            (since + 7, "succeeded", '["not a receipt"]'),
            (since + 8, "succeeded", '{"requested_model":"list-a","metadata":{"model_step":{"model":4}}}'),
            (since - 1, "succeeded", receipt("list-a", "old")),
            (until, "succeeded", receipt("list-a", "future")),
        ])
        assert backup_model_use(conn, since=since, until=until) == {
            "since": since, "until": until, "names": [
                {"name": "list-a", "answers": 3, "steps": [
                    {"model": "backup", "answers": 2},
                    {"model": "current", "answers": 1},
                ]},
                {"name": "list-b", "answers": 1, "steps": [
                    {"model": "different", "answers": 1},
                ]},
            ],
        }


def test_backup_model_use_rejects_unbounded_or_invalid_windows():
    with sqlite3.connect(":memory:") as conn:
        for since, until in [(0, 0), (10, 9), (0, 604801), (False, 10)]:
            with pytest.raises(ValueError):
                backup_model_use(conn, since=since, until=until)
