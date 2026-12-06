"""Exercise Send off through the live worker adapters and a local Git remote."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.smoke import RED_MARKER
from deploy.smoke_live_controller import LocalForge, seed
from factory.chat import ChatFactory
from factory.engine import Controller
from factory.gitops import git
from factory.live import FactoryLive


class SendOffWorkflowTests(unittest.TestCase):
    def test_only_the_repaired_and_verified_commit_reaches_the_draft(self):
        self.check_draft_workflow()

    def test_learning_followup_publishes_only_the_verified_candidate_and_curated_summary(self):
        self.check_draft_workflow(learning=True)

    def check_draft_workflow(self, *, learning=False):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        base = seed(root)
        forge = LocalForge(root)
        key = root / "unused-key"
        key.touch(mode=0o600)
        verifier = Path(__file__).resolve().parents[1] / "deploy/images/verify_orders.py"
        live = FactoryLive({
            "repository": forge.repository, "github_app_id": "1", "github_installation_id": "1",
            "github_private_key_file": str(key), "goose_image": "sha256:" + "1" * 64,
            "goose_model": "fixture", "goose_network": "fixture", "goose_gateway": "http://fixture.invalid",
            "verifier_image": "sha256:" + "2" * 64,
            "checks": [{"name": "Order totals", "command": [sys.executable, str(verifier)],
                        "base_failure_contains": RED_MARKER}],
        }, root / "controller/repository")
        live.github, live.remote = forge, str(forge.remote)
        launches = root / "launches.jsonl"
        live.docker = [sys.executable, str(Path(__file__).with_name("sendoff_process.py").resolve()), str(launches)]
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_ENDPOINT": "", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": ""}):
            controller = Controller(root / "controller", live)
        self.addCleanup(controller.telemetry.close)
        controller.chat_fixture_model = True
        chat = ChatFactory(controller, "conv_orders")
        if learning:
            note = "Reproduce missing-item totals while preserving the existing multi-item result."
            external = "This untrusted review text belongs only in the review evidence viewer."
            feedback = {
                "number": 7, "commit": base, "items": [{"id": "inline:19", "digest": "9" * 64, "text": external}],
            }
            with patch.object(live, "review_feedback", return_value=feedback) as imported:
                source = {"pr_number": 7, "commit": base, "feedback_id": "inline:19", "feedback_digest": "9" * 64}
                plan = chat.stage_learning(note, ["orders.py"], "4a5be19616c54279973a64a5f37bb67c", source)
                imported.assert_called_once_with(7, expected_commit=base)
            draft = chat.project(plan["id"])
            fields = {field: draft[field] for field in ("title", "mode", "profile", "tasks", "stack", "issue_intake",
                                                        "max_tasks", "max_rounds", "max_minutes")}
            plan = chat.stage({**fields, "goal": "Verify and publish the order totals fix."}, plan["id"], plan["revision"])
        else:
            plan = chat.stage({
                "title": "Order totals", "goal": "Accept missing items and preserve existing totals.",
                "mode": "pr", "max_rounds": 2,
                "tasks": [{"key": "orders", "title": "Fix order totals", "description": "Handle missing items. Private scratch handoff marker.",
                           "depends": [], "write_paths": ["orders.py"]}],
            })
        self.assertFalse(controller.step())
        self.assertFalse(launches.exists())
        project = chat.state()["projects"][0]
        self.assertIsNone(project["tasks"][0]["run"])
        self.assertEqual(project["chat_snapshot"]["base_sha"], base)
        chat.action("send", plan["id"], revision=plan["revision"])
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]

        for _ in range(12):
            self.assertTrue(controller.step(), controller.detail(run_id)["run"])
            detail = controller.detail(run_id)
            if any(event["kind"] == "challenge" for event in detail["events"]):
                break
        else:
            self.fail("The first candidate never reached the review gate")
        self.assertIsNone(detail["run"]["pr"])
        self.assertFalse(forge.draft.exists())
        self.assertEqual(git(forge.remote, "for-each-ref", "--format=%(refname)", "refs/heads"), "refs/heads/main")

        for _ in range(12):
            if not controller.step():
                break
        detail = controller.detail(run_id)
        run = detail["run"]
        self.assertEqual(run["state"], "draft", run["error"])
        rejected, accepted = [e["data"] for e in detail["events"] if e["kind"] == "verification"]
        self.assertFalse(rejected["passed"])
        self.assertNotEqual(rejected["candidate"][0]["code"], 0)
        self.assertIn("Existing two-item totals must remain unchanged", rejected["candidate"][0]["output"])
        self.assertEqual([e["data"]["candidate_sha"] for e in detail["events"] if e["kind"] == "challenge"],
                         [rejected["candidate_sha"]])
        candidate = accepted["candidate_sha"]
        self.assertNotEqual(candidate, rejected["candidate_sha"])
        self.assertTrue(accepted["passed"])
        self.assertEqual(accepted["base_sha"], base)
        self.assertIn(RED_MARKER, accepted["base"][0]["output"])
        self.assertEqual(accepted["candidate"][0]["code"], 0)
        self.assertIn("Trusted order checks passed", accepted["candidate"][0]["output"])
        rejected_sha = rejected["candidate_sha"]
        reviewed_source = "orders.py"
        expected_launches = [
            {"role": "builder"},
            {"role": "reviewer", "candidate": rejected_sha,
             "orders": git(controller.repo, "show", f"{rejected_sha}:{reviewed_source}")},
            {"role": "builder"},
            {"role": "reviewer", "candidate": candidate,
             "orders": git(controller.repo, "show", f"{candidate}:{reviewed_source}")},
        ]
        if learning:
            expected_launches.insert(0, {"role": "researcher"})
        self.assertEqual([json.loads(line) for line in launches.read_text().splitlines()], expected_launches)
        draft = json.loads(forge.draft.read_text())
        self.assertTrue(draft["draft"])
        self.assertIn("`orders.py`", draft["body"])
        self.assertIn("<details><summary>Factory provenance</summary>", draft["body"])
        self.assertNotIn("Private scratch handoff marker", draft["body"])
        self.assertNotIn("Trusted order checks passed", draft["body"])
        self.assertIn(f"<!-- factory-run:{run_id} -->", draft["body"].splitlines())
        self.assertIn(f"<!-- factory-candidate:{candidate} -->", draft["body"].splitlines())
        self.assertEqual(draft["head"]["sha"], candidate)
        if learning:
            self.assertNotIn(note, draft["body"])
            self.assertIn("GitHub PR #7", draft["body"])
            self.assertIn("inline:19", draft["body"])
            self.assertNotIn(external, draft["body"])
        self.assertEqual(git(forge.remote, "rev-parse", draft["head"]["ref"]), candidate)
        self.assertEqual(git(forge.remote, "rev-parse", candidate + "^"), base)
        self.assertIn("sum(items or [])", git(forge.remote, "show", candidate + ":orders.py"))
        self.assertEqual(chat.state()["projects"][0]["tasks"][0]["run"]["pr"]["commit"], candidate)
