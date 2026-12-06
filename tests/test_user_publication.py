import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import ValidationError

from factory import demo
from factory.accounts import AccountRoutes
from factory.app import ChatAction
from factory.chat import ChatFactory
from factory.engine import Conflict, Controller, STALE_PUBLICATION_ERROR
from factory.gitops import DraftBaseMoved, git
from factory.live import FactoryLive
from evidence_fixture import write_fixture_evidence
from test_send_off_routing import configuration


class OwnerPublicationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.controller = Controller(temporary.name)
        self.base = git(self.controller.repo, "rev-parse", "HEAD")
        self.rules = [{"name": "Factory acceptance (head)", "app_id": 15368}]
        self.live = SimpleNamespace(
            repository="example/orders", base_branch="main", verifier_image="fixture",
            verify_checks=[{"name": "totals", "command": ["verify"]}], config={},
            owner_publish_login="ExampleOwner", owner_publish_user_id=37,
            owner_publish_repository_id=17, required_ci_checks=self.rules,
            build=self.build, verify=self.verify, critique=Mock(side_effect=self.critique),
            publish=Mock(side_effect=self.publish), required_status=Mock(side_effect=self.required_status),
            prepare=lambda: self.base,
        )
        self.controller.live = self.live
        self.controller.chat_fixture_model = True
        self.chat = ChatFactory(self.controller, "owner-chat")
        self.plan = {"title": "Fix totals", "goal": "Preserve non-empty totals", "mode": "pr", "tasks": demo.TASKS[:1]}
        self.remote_base = self.base
        self.ci_status = "passed"

    def build(self, work, task, prompt, interrupted, **options):
        source = work / "orders.py"
        original = source.read_text()
        if "sum(items or [])" in original:
            source.write_text(original + "\n# Repair fixture\n")
        else:
            source.write_text("def total(items):\n    return sum(items or [])\n")
        write_fixture_evidence(work, prompt)
        return {}

    def verify(self, work, task, interrupted):
        passed = "sum(items or [])" in (work / "orders.py").read_text()
        return [{"name": "totals", "code": 0 if passed else 1,
                 "output": "totals passed" if passed else "missing totals",
                 "expected_base_failure": "missing totals"}]

    def critique(self, work, task, prompt, interrupted, **options):
        evidence = json.loads(prompt.split("\n\n")[-1])
        comparison = evidence["controller_comparison"]
        self.assertEqual(comparison["base_sha"], evidence["base_sha"])
        self.assertEqual(comparison["candidate_sha"], evidence["candidate_sha"])
        self.assertIn("orders.py", comparison["changed_files"])
        self.assertIn("+    return sum(items or [])", comparison["diff"])
        return {"verdict": "accept", "finding": "The exact patch preserves the expected behavior",
                "public_summary": {"why": "Empty orders need a valid total.",
                                   "changes": ["An absent item list now sums to zero."]}}

    def publish(self, repo, branch, base, candidate, title, body, run_id, **options):
        self.assertEqual(git(repo, "rev-parse", candidate + "^"), self.base)
        if options["base_sha"] != self.remote_base:
            raise DraftBaseMoved()
        options["on_intent"]({"branch": branch, "base": base, "base_sha": self.base, "candidate_sha": candidate})
        options["before_write"]()
        return {"url": "https://github.com/example/orders/pull/8", "number": 8,
                "title": title, "state": "open", "is_draft": True, "base": base,
                "base_sha": self.base, "head": branch, "commit": candidate,
                "author_login": self.live.owner_publish_login, "author_id": self.live.owner_publish_user_id}

    def required_status(self, draft, rules, run_id):
        self.assertEqual(rules, self.rules)
        return {**draft, "ci": self.ci_status, "ci_checks": []}

    def current(self):
        return self.chat.state()["projects"][0]["tasks"][0]["run"]

    def start(self):
        self.chat.stage(self.plan)
        project = self.chat.state()["projects"][0]
        self.chat.action("send", project["id"], revision=project["revision"])
        for _ in range(4):
            self.assertTrue(self.controller.step())
        return project["id"], self.current()

    def approve(self, project_id, run, **kwargs):
        self.chat.action("publish_as_user", project_id, run_id=run["id"],
                         candidate_sha=kwargs.get("candidate_sha", run["candidate_sha"]),
                         description_sha256=kwargs.get("description_sha256", (run.get("publish_review") or {}).get("description_sha256")))

    def test_chat_reviews_and_approves_exact_candidate_then_waits_for_required_ci(self):
        project, candidate = self.start()
        self.assertEqual(candidate["state"], "ready_to_publish")
        self.assertFalse(self.controller.step())
        self.live.publish.assert_not_called()
        preview = candidate["publish_review"]
        self.assertEqual(preview["login"], "ExampleOwner")
        self.assertIn("Empty orders need a valid total.", preview["description"])
        self.assertIn("An absent item list now sums to zero.", preview["description"])
        self.assertNotIn("The exact patch preserves", preview["description"])
        self.assertEqual(preview["candidate_sha"], candidate["candidate_sha"])
        self.assertEqual(preview["base_sha"], self.base)
        self.assertIn("orders.py", preview["changed_files"])
        self.assertIn("+    return sum(items or [])", preview["diff"])
        self.assertFalse(preview["truncated"])

        self.approve(project, candidate)
        self.assertEqual(self.current()["state"], "publish")
        with self.controller.connect(True) as db:
            self.controller.event(db, candidate["id"], "model_usage", "Late provenance",
                                  attempt=candidate["attempt"], role="reviewer", provider="codex", model="late-model")
        self.assertTrue(self.controller.step())
        waiting = self.current()
        self.assertEqual(waiting["state"], "awaiting_ci")
        self.assertEqual(waiting["pr"]["author_login"], "ExampleOwner")
        self.assertEqual(waiting["pr"]["commit"], candidate["candidate_sha"])
        self.chat.action("sync", project, run_id=candidate["id"])
        self.assertEqual(self.current()["state"], "draft")
        self.assertEqual(self.current()["pr"]["ci"], "passed")
        self.assertEqual(self.live.publish.call_count, 1)
        self.assertEqual(self.live.publish.call_args.args[5], preview["description"])

    def test_changed_preview_fails_and_legacy_approval_uses_only_deterministic_text(self):
        project, candidate = self.start()
        with self.assertRaisesRegex(Conflict, "description changed"):
            self.approve(project, candidate, description_sha256="0" * 64)
        self.assertEqual(self.current()["state"], "ready_to_publish")
        self.approve(project, candidate, description_sha256=None)
        self.assertTrue(self.controller.step())
        body = self.live.publish.call_args.args[5]
        self.assertNotIn("Empty orders need a valid total.", body)
        self.assertIn("`orders.py`", body)

    def test_private_reviewer_summary_uses_changed_paths_instead(self):
        self.plan["tasks"] = [{**self.plan["tasks"][0], "description": "Handle missing items. Private scratch handoff marker."}]
        self.live.critique.side_effect = lambda *args, **kwargs: {
            "verdict": "accept", "finding": "Reviewed",
            "public_summary": {"why": "The service stores the private scratch handoff marker.",
                               "changes": ["An absent item list now sums to zero."]},
        }
        project, candidate = self.start()
        body = candidate["publish_review"]["description"]
        self.assertIn("`orders.py`", body)
        self.assertNotIn("private scratch handoff marker", body.lower())
        self.approve(project, candidate)
        self.assertTrue(self.controller.step())
        self.assertEqual(self.live.publish.call_args.args[5], body)

    def test_publication_uses_the_selected_account_receipt_and_rejects_drift(self):
        config = configuration()
        self.controller.accounts = accounts = AccountRoutes(config, broker_probe=lambda *_: {
            "status": "connected", "observed_at": int(time.time()), "ordinary_usage_allowed": True,
            "limit_status": "reported", "limits": [{"name": "primary", "used_percent": 15}],
        })
        self.addCleanup(accounts.close)
        self.plan["model_accounts"] = ["codex"]
        project, run = self.start()
        self.assertEqual(run["publish_review"]["candidate_sha"], run["candidate_sha"])

        builder = accounts.role_routes["builder"]
        original = builder["model"]
        builder["model"] = "changed-builder"
        blocked = self.current()
        guidance = "Stop this Sendoff and approve a new plan"
        self.assertIsNone(blocked["publish_review"])
        self.assertIn(guidance, blocked["error"])
        with self.assertRaisesRegex(Conflict, guidance):
            self.approve(project, run)
        self.live.publish.assert_not_called()

        builder["model"] = original
        self.approve(project, run)
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["pr"]["commit"], run["candidate_sha"])
        self.assertEqual(self.live.publish.call_count, 1)

    def test_wrong_chat_sha_and_concurrent_clicks_cannot_dispatch_extra_writes(self):
        project, candidate = self.start()
        with self.assertRaises(KeyError):
            ChatFactory(self.controller, "other-chat").action(
                "publish_as_user", project, run_id=candidate["id"], candidate_sha=candidate["candidate_sha"],
            )
        with self.assertRaises(Conflict):
            self.approve(project, candidate, candidate_sha="e" * 40)
        self.assertEqual(self.current()["state"], "ready_to_publish")

        def click():
            try:
                self.approve(project, candidate)
                return True
            except Conflict:
                return False

        with ThreadPoolExecutor(max_workers=2) as actors:
            self.assertEqual(sorted(actors.map(lambda _: click(), range(2))), [False, True])
        self.assertTrue(self.controller.step())
        self.assertEqual(self.live.publish.call_count, 1)

    def test_approved_publication_shows_replan_guidance_after_pre_intent_routing_change(self):
        project, candidate = self.start()
        self.approve(project, candidate)
        with patch.object(self.controller, "routing_is_current", return_value=False):
            self.assertTrue(self.controller.step())

        blocked = self.current()
        self.assertEqual(blocked["state"], "needs_you")
        self.assertEqual(blocked.get("error"), STALE_PUBLICATION_ERROR)
        self.assertTrue(any(event["kind"] == "routing_changed" for event in blocked["events"]))
        self.assertIsNone(blocked["pr"])
        self.live.publish.assert_not_called()

    def test_review_and_current_publisher_and_active_window_are_required(self):
        project, candidate = self.start()
        self.chat.action("pause", project)
        with self.assertRaises(Conflict):
            self.approve(project, candidate)
        self.chat.action("resume", project)
        self.live.owner_publish_user_id = 50
        self.assertIsNone(self.current()["publish_review"])
        with self.assertRaises(Conflict):
            self.approve(project, candidate)
        self.live.owner_publish_user_id = 37
        with self.controller.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=? WHERE id=?", (time.time() - 7200, project))
        with self.assertRaisesRegex(Conflict, "Renew"):
            self.approve(project, candidate)
        self.chat.action("renew", project, minutes=30)
        with self.controller.connect(True) as db:
            db.execute("DELETE FROM events WHERE kind='review' AND run_id=?", (candidate["id"],))
        self.assertIsNone(self.current()["publish_review"])
        with self.assertRaises(Conflict):
            self.approve(project, candidate)
        self.live.publish.assert_not_called()

    def test_unapproved_or_moved_candidate_cannot_publish(self):
        project, candidate = self.start()
        with self.controller.connect(True) as db:
            db.execute("UPDATE runs SET state='publish' WHERE id=?", (candidate["id"],))
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "needs_you")
        self.live.publish.assert_not_called()

        with self.controller.connect(True) as db:
            db.execute("UPDATE runs SET state='ready_to_publish' WHERE id=?", (candidate["id"],))
        self.approve(project, candidate)
        self.remote_base = "e" * 40
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "needs_you")
        self.assertIsNone(self.current()["pr"])

    def test_ci_repair_parks_a_new_candidate_for_explicit_approval(self):
        project, candidate = self.start()
        self.approve(project, candidate)
        self.assertTrue(self.controller.step())
        self.ci_status = "failed"
        self.chat.action("sync", project, run_id=candidate["id"])
        for _ in range(3):
            self.assertTrue(self.controller.step())
        repair = self.current()
        self.assertEqual(repair["state"], "ready_to_publish")
        self.assertNotEqual(repair["candidate_sha"], candidate["candidate_sha"])
        self.assertEqual(repair["pr"]["commit"], candidate["candidate_sha"])
        self.assertEqual(self.live.publish.call_count, 1)
        with self.assertRaises(Conflict):
            self.approve(project, repair, candidate_sha=candidate["candidate_sha"])
        self.approve(project, repair)
        self.assertTrue(self.controller.step())
        self.assertEqual(self.live.publish.call_count, 2)

    def test_rejects_chat_publication_request_without_exact_sha(self):
        payload = {"action": "publish_as_user", "project_id": "a" * 12, "run_id": "b" * 12}
        for bad in (None, "ab", "e" * 41, "G" * 40):
            with self.assertRaises(ValidationError):
                ChatAction(**payload, candidate_sha=bad)
        self.assertEqual(ChatAction(**payload, candidate_sha="c" * 40).candidate_sha, "c" * 40)
        with self.assertRaises(ValueError):
            ChatAction(**payload, candidate_sha="c" * 40, description_sha256="wrong")
        self.assertEqual(ChatAction(**payload, candidate_sha="c" * 40, description_sha256="a" * 64).description_sha256,
                         "a" * 64)

    def comparison_for_changes(self):
        git(self.controller.repo, "add", "--all")
        git(self.controller.repo, "commit", "-m", "Diff preview fixture")
        candidate = git(self.controller.repo, "rev-parse", "HEAD")
        return self.controller.candidate_comparison({"base_sha": self.base, "candidate_sha": candidate})

    def test_large_diff_reports_truncation_and_preserves_the_first_hunk(self):
        (self.controller.repo / "a-approval.txt").write_text("Review this hunk\n")
        (self.controller.repo / "z-padding.txt").write_text(" " * 24000 + "tail\n")
        compared = self.comparison_for_changes()
        self.assertTrue(compared["truncated"])
        self.assertEqual(compared["changed_files"], ["a-approval.txt", "z-padding.txt"])
        self.assertIn("+Review this hunk", compared["diff"])
        self.assertLessEqual(len(compared["diff"]), 12000)
        self.assertNotIn("tail", compared["diff"])

    def test_large_changed_path_list_preserves_prefix_and_cannot_authorize_publication(self):
        protected = self.controller.repo / "deploy"
        protected.mkdir()
        (protected / "settings.txt").write_text("private config\n")
        for index in range(170):
            filename = f"z-{index:03}-{('x' * 104)}.txt"
            (self.controller.repo / filename).write_text("source\n")
        compared = self.comparison_for_changes()
        self.assertTrue(compared["truncated"])
        self.assertEqual(compared["changed_files"][0], "deploy/settings.txt")
        self.assertTrue(all((self.controller.repo / path).is_file() for path in compared["changed_files"]))
        scope = SimpleNamespace(protected=["deploy"])
        with self.assertRaisesRegex(RuntimeError, "too many changed paths"):
            FactoryLive.check_publish_scope(scope, self.controller.repo, self.base, compared["candidate_sha"])
