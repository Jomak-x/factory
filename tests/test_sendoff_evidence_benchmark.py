import json
import unittest
from unittest.mock import Mock

from scripts.benchmark_sendoff_evidence import CASES, REVIEW_MODEL, longer_windows, review_row


class SendoffEvidenceBenchmarkTests(unittest.TestCase):
    def test_reviewer_can_retrieve_the_original_window_a_selector_missed(self):
        case = CASES[0]
        windows = longer_windows(case)
        neon = Mock()
        usage = {"prompt_tokens": 100, "completion_tokens": 10}
        neon.chat.side_effect = [
            ({"read_full_log": True}, usage),
            ({"verdict": "challenge", "finding": "Cents were rounded off", "windows": ["w2"]}, usage),
        ]
        shortlist = {"forwarded": ["w1"], "fallback": False, "ms": 20, "estimated_usd": 0.0001}
        result = review_row(neon, case, windows, shortlist)
        first, second = neon.chat.call_args_list
        self.assertEqual(first.args[0], REVIEW_MODEL)
        self.assertEqual(second.args[0], REVIEW_MODEL)
        self.assertEqual(json.loads(first.args[2])["visible_windows"], {"w1": windows["w1"]})
        self.assertEqual(json.loads(second.args[2])["visible_windows"], windows)
        self.assertEqual(result["verdict"], "challenge")
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["input_tokens"], 200)
        self.assertTrue(result["retrieved_full_log"])

    def test_unknown_window_in_full_review_keeps_result_invalid(self):
        case = CASES[0]
        neon = Mock()
        neon.chat.return_value = ({"verdict": "accept", "finding": "No issue", "windows": ["unknown"]}, {})
        result = review_row(neon, case, longer_windows(case))
        self.assertIsNone(result["verdict"])
        self.assertEqual(result["error"], "invalid review")
        neon.chat.assert_called_once()
