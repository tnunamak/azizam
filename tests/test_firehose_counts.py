"""Request totals are independent of the bounded latency sample."""
import json
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

import firehose_metrics as fm


class FirehoseCountsTest(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        activity = defaultdict(fm._KEY_ACTIVITY.default_factory)
        # Each one is ended by itself: patch.stopall would also end those that other tests in this worker hold.
        for replaced in (patch.object(fm, "_KEY_ACTIVITY", activity), patch.object(fm, "_WINDOW_STARTED_AT", self.now),
                         patch.object(fm, "_LAST_REPLAY_SKIPPED", 0), patch.object(fm.time, "time", side_effect=lambda: self.now),
                         patch.object(fm, "_persist_event")):
            replaced.start()
            self.addCleanup(replaced.stop)

    def row(self):
        return fm.snapshot_per_key(["app"])[0]

    def test_busy_app_keeps_early_errors_and_latency_sample(self):
        for i in range(5000):
            status = 400 if i < 25 else 503 if i < 50 else 200
            fm.record_request("app", "/synthetic", status, float(i))
        row = self.row()
        self.assertEqual((row["requests_24h"], row["errors_4xx_24h"], row["errors_5xx_24h"]), (5000, 25, 25))
        self.assertEqual(len(fm._KEY_ACTIVITY["app"]["events"]), 2000)
        self.assertEqual(row["latency_ms_p50"], 4000)
        self.assertEqual(row["top_endpoints"], [{"path": "/synthetic", "count": 5000}])

    def test_replay_existing_log_rebuilds_all_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "activity.jsonl"
            with path.open("w") as f:
                for i in range(2500):
                    f.write(json.dumps({"kind": "request", "ts": self.now - 30,
                                        "name": "app", "path": "/synthetic",
                                        "status": 502 if i < 30 else 200,
                                        "latency_ms": None}) + "\n")
            self.assertEqual(fm.replay_persisted(path=path)["requests_replayed"], 2500)
        self.assertEqual((self.row()["requests_24h"], self.row()["errors_5xx_24h"]), (2500, 30))

    def test_buckets_expire_and_tolerate_small_clock_rollback(self):
        for _ in range(600):
            fm.record_request("app", "/synthetic", 200, None)
            self.now += 300
        # A rollback can make the immediately expired bucket relevant again.
        self.assertEqual(self.row()["requests_24h"], 288)
        self.now -= 120
        fm.record_request("app", "/synthetic", 400, None)
        row = self.row()
        self.assertEqual((row["requests_24h"], row["errors_4xx_24h"]), (290, 1))
        self.assertLessEqual(len(fm._KEY_ACTIVITY["app"]["count_buckets"]), 292)
        self.now += 25 * 3600
        self.assertEqual(self.row()["requests_24h"], 0)
