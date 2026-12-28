"""Local, synthetic length-estimate regressions; require only the standard library."""
import math
import unittest

from gateway import job_times


class JobLengthTest(unittest.TestCase):
    def test_three_short_three_long_and_middle(self):
        runs = [(5, t) for t in (12, 14, 16)] + [(60, t) for t in (122, 124, 126)]
        self.assertEqual(job_times.usual_for_length(runs, 5), 14)
        self.assertEqual(job_times.usual_for_length(runs, 60), 124)
        self.assertEqual(job_times.usual_for_length(runs, 30), 64)
        self.assertIsNone(job_times.usual_for_length(runs, 80))
        self.assertIsNone(job_times.usual_for_length(runs, 4))

    def test_too_few_runs_near_either_side_are_no_answer(self):
        self.assertIsNone(job_times.usual_for_length([(5, 10), (20, 40), (60, 120)], 30))
        self.assertIsNone(job_times.usual_for_length([(5, 50), (6, 55), (60, 120)], 30))

    def test_one_odd_run_between_two_groups_does_not_hide_the_estimate(self):
        runs = [(30, 30)] * 5 + [(45, 400)] + [(120, 210)] * 5
        self.assertEqual(job_times.usual_for_length(runs, 60), 90)

    def test_many_newer_runs_of_another_length_do_not_hide_the_ones_that_count(self):
        runs = [(30, 20)] * 60 + [(600, 300)] * 3
        self.assertEqual(job_times.usual_for_length(runs, 600), 300)
        self.assertEqual(job_times.usual_for_length(runs, None), 20)
        self.assertEqual(job_times.usual_for_length([(60, 20)] * 20 + [(60, 90)] * 20, 60), 20)  # the last ones count

    def test_interpolation_handles_a_fixed_overhead(self):
        runs = [(5, 14)] * 3 + [(60, 124)] * 3
        # Planted 4-second startup cost plus 2 seconds per second requested.
        # Interpolation preserves the cost unlike a median of per-second rates.
        self.assertEqual(job_times.usual_for_length(runs, 30), 64)

    def test_lengthless_old_workflows_keep_existing_estimates(self):
        for elapsed, expected in [([], None), ([30, 31], None), ([30, 28, 33], 30),
                                  ([30, 28, 33, 31, 400], 31), ([10, 12, 60, 65, 200], None),
                                  ([0, 0, 0], 1)]:
            self.assertEqual(job_times.usual_for_length([(None, t) for t in elapsed], None), expected)

    def test_no_agreement_no_guess(self):
        self.assertIsNone(job_times.usual_for_length([(5, t) for t in (10, 40, 200)], 5))
        self.assertIsNone(job_times.usual_for_length([(5, 10), (5, 12)], 5))
        self.assertIsNone(job_times.usual_for_length([(5, t) for t in (100, 101, 102)] +
                                                     [(60, t) for t in (10, 11, 12)], 30))

    def test_nearby_lengths_and_old_rows(self):
        runs = [(4.9, 10), (5, 11), (5.1, 12), (None, 500), (None, 400)]
        self.assertEqual(job_times.usual_for_length(runs, 5), 11)
        self.assertEqual(job_times.usual_for_length(runs, 5.8), 11)       # near enough
        self.assertIsNone(job_times.usual_for_length(runs, 6.2))
        self.assertEqual(job_times.usual_for_length(runs, None), job_times.usual_from_runs([10, 11, 12, 500, 400]))
        self.assertIsNone(job_times.usual_for_length([(None, 40)] * 3, 5))
        self.assertEqual(job_times.usual_for_length([(None, 40)] * 3, None), 40)

    def test_two_frame_rates_use_declared_roles(self):
        contract = {"capability": "video", "video": {"roles": {"length": "frames", "frame_rate": "fps"},
                                                    "length": {"min_seconds": 1, "max_seconds": 60}},
                    "inputs": {"frames": {"type": "integer"}, "fps": {"type": "number"}}}
        self.assertEqual(job_times.requested_length(contract, {"frames": 120, "fps": 24}), 5)
        self.assertEqual(job_times.requested_length(contract, {"frames": 120, "fps": 30}), 4)

    def test_song_and_missing_denominations(self):
        contract = {"capability": "music", "inputs": {"duration": {"type": "number", "default": 30}}}
        self.assertEqual(job_times.requested_length(contract, {"duration": 60}), 60)
        self.assertEqual(job_times.requested_length(contract, {}), 30)
        self.assertIsNone(job_times.requested_length({"capability": "music", "inputs": {}}, {"duration": 60}))
        self.assertEqual(job_times.requested_length(contract, {"duration": "45"}), 45)
        self.assertEqual(job_times.requested_length(contract, {"duration": None}), 30)
        for invalid in (True, 0, -1, math.nan, math.inf, "long", 10**1000):
            self.assertIsNone(job_times.requested_length(contract, {"duration": invalid}))

    def test_long_video_uses_existing_typed_facts(self):
        contract = {"capability": "video", "video": {"length": {"min_seconds": 1, "max_seconds": 100}}, "inputs": {}}
        self.assertEqual(job_times.requested_length(contract, {}, {"total_seconds": 60}), 60)
        self.assertEqual(job_times.requested_length(contract, {}, {"length_frames": 125, "frame_rate": 25}), 5)
        self.assertEqual(job_times.requested_length(contract, {}, {"total_seconds": 60, "length_frames": 125, "frame_rate": 25}), 60)
        self.assertIsNone(job_times.requested_length(contract, {}, {"length_frames": 125, "frame_rate": 0}))


if __name__ == "__main__":
    unittest.main()
