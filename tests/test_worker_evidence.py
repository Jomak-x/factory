import json
import unittest

from factory.worker_evidence import public_pr_summary, render_worker_brief, render_worker_evidence


class WorkerEvidenceTests(unittest.TestCase):
    def test_public_summary_omits_quoted_or_copied_private_prompt_material(self):
        inputs = ["Reviewer skill\nMaintain the private experimental scoring procedure across all cohorts.",
                  "Operator supplied a confidential delivery group name.", "Cobalt Wing",
                  "Keep the internal alias Silver Heron within the private rollout group.",
                  "Handle missing items. Private scratch handoff marker.",
                  "Skill question: which team owns staging approval today?",
                  "Fixture credentials: deploy_token=staging-9y7Q.", "Authorization: Bearer fixtureB7x8"]
        for line in ("Maintain the private experimental scoring procedure for this release.",
                     "Routes requests to Cobalt Wing.", "Uses the 'restricted source' setting.",
                     "Returns “only in the internal record” to users.", "Returns «undisclosed» as a label.",
                     "Routes eligible orders through Silver Heron.",
                     "The service stores the private scratch handoff marker.",
                     "The release records which team owns staging for future changes.",
                     "The importer handles staging-9y7Q when validating deployments.",
                     "The importer handles ghp_fixture1234 during migration.",
                     "The importer handles fixtureB7x8 during migration."):
            with self.subTest(line=line):
                self.assertIsNone(public_pr_summary({"why": "Improve order totals.", "changes": [line]}, inputs))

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
