"""Synthetic history rows and a one-query sample cache, without starting any jobs."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gateway import job_times, media_jobs, usual_times


class LengthHistoryTest(unittest.TestCase):
    def test_create_keeps_duration_internally_without_changing_submission_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "jobs.db"
            media_jobs.init_db(db)
            job = media_jobs.MediaJob(intent="video.generate", workflow="sample")
            original = media_jobs._input_hash(job, {"frames": 120})
            created = media_jobs.create(job, input_data={"frames": 120}, path=db,
                                        maker_from_request=False, requested_length_seconds=4.6)       # kept in whole seconds
            internal = media_jobs.get(created.job_id, audience="internal", path=db)
            self.assertEqual(job_times.length_of(internal), 5)
            self.assertEqual(internal["input_hash"], original)
            public = media_jobs.get(created.job_id, audience="client", path=db)
            self.assertNotIn(job_times.REQUESTED_LENGTH_KEY, json.dumps(public))

    def test_many_newer_short_runs_leave_the_long_ones_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.db"
            with sqlite3.connect(db) as conn:
                conn.execute("CREATE TABLE media_jobs (status TEXT, workflow TEXT, updated_at INT, job_json TEXT)")
                for at, size, took in [(1, 600, 300)] * 3 + [(2, 30, 20)] * 60:
                    conn.execute("INSERT INTO media_jobs VALUES ('succeeded', 'song', ?, ?)", (at, json.dumps(
                        {"finished_at": 100 + took, "metadata": {"making_started_at": 100, "requested_length_seconds": size}})))
            self.assertEqual(usual_times.UsualTimes(lambda: db).of("song", length=600), 300)

    def test_only_success_with_seen_start_and_one_read_for_a_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.db"
            with sqlite3.connect(db) as conn:
                conn.execute("CREATE TABLE media_jobs (status TEXT, workflow TEXT, updated_at INT, job_json TEXT)")
                def row(status, workflow, size, elapsed, seen=True):
                    metadata = {"making_started_at": 100} if seen else {}
                    if size is not None:
                        metadata["requested_length_seconds"] = size
                    conn.execute("INSERT INTO media_jobs VALUES (?, ?, ?, ?)",
                                 (status, workflow, 100 + elapsed, json.dumps({"finished_at": 100 + elapsed, "metadata": metadata})))
                for n in (12, 14, 16):
                    row("succeeded", "sample", 5, n)
                for n in (122, 124, 126):
                    row("succeeded", "sample-alias", 60, n)
                row("failed", "sample", 30, 999)
                row("canceled", "sample", 30, 999)
                row("succeeded", "sample", 30, 999, seen=False)
                row("succeeded", "unrelated", 30, 999)
                row("succeeded", "sample", None, 200)
            clock = {"now": 0}
            times = usual_times.UsualTimes(lambda: db, clock=lambda: clock["now"])
            with patch.object(media_jobs, "recent_making_runs", wraps=media_jobs.recent_making_runs) as read:
                self.assertEqual(times.of("sample", "sample-alias", length=5), 14)
                self.assertEqual(times.of("sample-alias", "sample", length=60), 124)
                self.assertEqual(times.of("sample", "sample-alias", length=30), 64)
                self.assertIsNone(times.of("sample", "sample-alias", length=80))
                self.assertEqual(read.call_count, 1)
                clock["now"] = usual_times.KEPT_S
                self.assertEqual(times.of("sample", "sample-alias", length=30), 64)
                self.assertEqual(read.call_count, 2)
            runs = media_jobs.recent_making_runs(("sample", "sample-alias"), path=db)
            self.assertEqual(sorted(t for _, t in runs), [12, 14, 16, 122, 124, 126, 200])


if __name__ == "__main__":
    unittest.main()
