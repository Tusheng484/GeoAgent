import unittest

from tests.evaluation.run_bench import CASES, summarize_case, summarize_timings


class BenchReportTests(unittest.TestCase):
    def test_every_planned_case_is_present_and_partial_does_not_count_as_pass(self):
        self.assertEqual(list(CASES), [f"T{i:02d}" for i in range(1, 9)])
        row = summarize_case("T02", {"present": {"status": "pass"}}, {
            "road classification": ("present",), "facility IDs": (),
        })
        self.assertEqual(row["status"], "skipped")
        self.assertEqual([scenario["status"] for scenario in row["scenarios"]], ["pass", "skipped"])

    def test_test_failures_override_missing_other_scenarios(self):
        row = summarize_case("T08", {"bad": {"status": "fail", "detail": "broken"}}, {
            "cache": ("bad",), "crash": (),
        })
        self.assertEqual(row["status"], "fail")
        self.assertEqual(row["scenarios"][0]["status"], "fail")

    def test_requires_three_complete_pairs_to_report_medians(self):
        samples = [{"warm_seconds": 3.0, "cache_off_seconds": 5.0},
                   {"warm_seconds": 1.0, "cache_off_seconds": 4.0}]
        self.assertIsNone(summarize_timings(samples)["median_seconds"])
        value = summarize_timings(samples + [{"warm_seconds": 2.0, "cache_off_seconds": 8.0}])
        self.assertEqual(value["median_seconds"], {"warm": 2.0, "cache_off": 5.0})
        self.assertEqual(value["paired_samples"], 3)

