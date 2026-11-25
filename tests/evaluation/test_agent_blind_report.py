import unittest

from tests.evaluation.agent_blind_report import load_cases, summarize


class AgentBlindReportTests(unittest.TestCase):
    def test_counts_missing_and_paired_cases_without_inventing_results(self):
        cases = load_cases()
        planned = summarize(cases, [])
        self.assertEqual(planned["planned_cases"], 40)
        self.assertEqual(len(planned["groups"]), 5)
        self.assertIsNone(planned["ready"])
        row = {"id": "vector-01", "observed": "deliver", "correct": True, "silent_change": False,
               "evidence": "evidence/vector01.json", "reviewer": "reviewer A",
               "human_seconds": 10, "model_cost": 0, "clarification_turns": 0}
        paired = summarize(cases, [{**row, "arm": "form"}, {**row, "arm": "agent", "silent_change": True}])
        self.assertEqual(paired["groups"]["vector"]["form_only"], 1)
        self.assertEqual(paired["arms"]["agent"]["correct"], 0)
        self.assertEqual(paired["arms"]["agent"]["silent_changes"], 1)
        self.assertIsNone(paired["ready"])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            summarize(cases, [{**row, "arm": "agent"}] * 2)
