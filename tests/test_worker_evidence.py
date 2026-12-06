import json
import unittest

from factory.worker_evidence import recorded_operator_answers, render_worker_brief, render_worker_evidence


class WorkerEvidenceTests(unittest.TestCase):
    def test_operator_answer_requires_the_matching_question_and_candidate_history(self):
        run = {"id": "run", "attempt": 2, "round": 1, "base_sha": "base", "candidate_sha": "result"}
        question = {"event_id": 1, "kind": "question", "data": {"question_id": "q", "question": "Which license?",
                    "attempt": 2, "round": 0, "workspace_sha": "checkpoint"}}
        answer = {"event_id": 2, "kind": "answer", "data": {"question_id": "q", "answer": "Use the listed license.",
                  "base_sha": "base", "candidate_sha": None, "attempt": 2, "round": 0}}
        candidate = {"event_id": 3, "kind": "candidate", "data": {"attempt": 2, "round": 0, "candidate_sha": "result"}}
        evidence = recorded_operator_answers([question, answer, candidate], run)["recorded_operator_answers"]
        exchange, = evidence["exchanges"]
        self.assertEqual((exchange["question_event_id"], exchange["answer_event_id"], exchange["workspace_sha"]),
                         (1, 2, "checkpoint"))
        for changed in ({"attempt": 1}, {"round": 1}, {"base_sha": "old"}, {"candidate_sha": "other"},
                        {"question_id": "stale"}, {"answer": "x" * 2501}):
            other = {**answer, "data": {**answer["data"], **changed}}
            with self.subTest(changed=list(changed)):
                self.assertEqual(recorded_operator_answers([question, other, candidate], run), {})
        self.assertEqual(recorded_operator_answers([question, candidate, answer], run), {})
        self.assertEqual(recorded_operator_answers([question, answer, candidate], {**run, "candidate_sha": "other"}), {})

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

    def test_near_identical_logs_preserve_unique_diagnostics_and_check_order(self):
        setup = "".join(f'Collected fixture group {i:02d}\r\n' for i in range(24))
        progress = "".join(f'Executed fixture group {i:02d}\n' for i in range(24))
        base = {"name": "totals", "command": ["verify", "totals"], "code": 1,
                "output": setup + "clean control missing configuration\n" + progress + "exit 1"}
        candidate = {**base, "output": "candidate only\n" + setup + "AssertionError: expected €10\n" + progress +
                     "warning: cleanup skipped"}
        reproduced = {**base, "output": setup + "AssertionError: expected €10\n" + progress + "reproduced in 2.1s"}
        receipt = {"base_sha": "a" * 40, "candidate_sha": "b" * 40, "attempt": 2, "round": 1,
                   "base": [base], "candidate": [{"name": "lint", "command": ["lint"], "code": 0,
                                                  "output": "ok"}, candidate]}
        challenge = {"check": 1, "finding": "Cleanup was skipped", "reproduction": reproduced}
        for evidence in ({**receipt, "prior_challenges": [challenge]}, {"feedback": [receipt, challenge]}):
            with self.subTest(keys=list(evidence)):
                original = json.dumps(evidence, ensure_ascii=False)
                rendered = render_worker_evidence(evidence)
                self.assertLess(len(rendered.encode()), len(original.encode()))
                self.assertEqual(rendered.count("Collected fixture group 00"), 1)
                result = json.loads(rendered.rsplit("\n\n", 1)[1])
                shared = result.pop("shared_check_outputs")

                def expand(value):
                    if isinstance(value, str):
                        return value
                    if "index" in value:
                        return shared[value["index"]]
                    return "".join(expand(part) for part in value["parts"])

                records = result.get("feedback", [result, *result.get("prior_challenges", [])])
                for record in records:
                    checks = [*record.get("base", []), *record.get("candidate", [])]
                    if "reproduction" in record:
                        checks.append(record["reproduction"])
                    for check in checks:
                        check["output"] = expand(check["output"])
                self.assertEqual(json.dumps(result, ensure_ascii=False), original)
                self.assertEqual(json.dumps(evidence, ensure_ascii=False), original)
