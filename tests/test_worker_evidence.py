import json
import unittest

from factory.worker_evidence import render_worker_brief, render_worker_evidence


class WorkerEvidenceTests(unittest.TestCase):
    def test_brief_renders_the_task_once_as_text_and_keeps_the_structured_evidence(self):
        task = {"title": "Fix the order table", "description": "Preserve rows.\n\nCheck empty state."}
        result = render_worker_brief(task, {"write_paths": ["orders.py"]})
        self.assertEqual(result.count(task["title"]), 1)
        self.assertIn(task["description"], result)
        self.assertEqual(json.loads(result.rsplit("\n\n", 1)[1]), {"write_paths": ["orders.py"]})

    def test_distinct_short_and_legacy_outputs_keep_original_format(self):
        evidence = {
            "base": [{"output": "clean"}, {"output": "α" * 300}],
            "candidate": [{"output": "clean"}, {"output": "á" * 300}, {"output": None}, {}],
            "feedback": [{"finding": "No local reproduction"}],
        }
        self.assertEqual(render_worker_evidence(evidence), json.dumps(evidence, ensure_ascii=False))

    def test_keep_original_when_reference_instructions_cost_more_than_the_duplicate(self):
        output = "x" * 256
        evidence = {"base": [{"output": output}], "candidate": [{"output": output}]}
        self.assertEqual(render_worker_evidence(evidence), json.dumps(evidence, ensure_ascii=False))

    def test_compacted_references_preserve_order_and_verbatim_evidence(self):
        progressive_output = "Revisión: archivo completo\n" * 30
        failure_output = "AssertionError: €10 expected\n" * 30
        evidence = {
            "task": {"description": progressive_output}, "passed": False, "candidate_sha": "b" * 40,
            "base": [{"name": "lint", "code": 0, "output": progressive_output}],
            "candidate": [{"name": "lint", "code": 0, "output": progressive_output},
                          {"name": "totals", "code": 1, "output": failure_output}],
            "prior_challenges": [{"check": 1, "reproduction": {"code": 1, "output": failure_output}}],
        }
        original = json.dumps(evidence, ensure_ascii=False)
        rendered = render_worker_evidence(evidence)
        self.assertLess(len(rendered.encode()), len(original.encode()))
        compacted = json.loads(rendered.split("\n\n")[-1])
        self.assertEqual(compacted.pop("shared_check_outputs"), [progressive_output, failure_output])
        self.assertEqual(compacted["task"], evidence["task"])
        self.assertEqual(compacted["candidate"][1]["output"], {"index": 1})
        self.assertEqual(compacted["prior_challenges"][0]["check"], 1)
        self.assertEqual(compacted["prior_challenges"][0]["reproduction"]["output"], {"index": 1})
        self.assertEqual(json.dumps(evidence, ensure_ascii=False), original)
