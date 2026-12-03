"""Run Send off and its recovery paths without an account or model service."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from factory import demo
from factory.accounts import AccountRoutes
from factory.chat import ChatFactory
from factory.engine import Conflict, Controller
from factory.omnigent_runner import OmnigentRunner


def configuration():
    broker = {"credential_directory": "/private/fake-route", "image": "sha256:" + "a" * 64,
              "network": "factory-account", "egress_proxy": "http://10.213.77.2:3128", "overage_disabled": True}
    return {"routes": [{"id": "codex", "label": "Fixture subscription", "agent_id": "agent", "kind": "subscription",
                        "workspace_id": "fake-workspace", "user_id": "fake-user", "codex_broker": broker},
                       {"id": "paid", "label": "Fixture gateway", "agent_id": "billed", "kind": "paid"}],
            "send_off_routing": {role: {"route": "codex", "model": "fixture-" + role}
                                 for role in ("planner", "builder", "reviewer", "repair")}}


class RoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = configuration()
        self.report = {"status": "connected", "observed_at": int(time.time()), "ordinary_usage_allowed": True,
                       "limits": [{"name": "primary", "used_percent": 12}], "limit_status": "reported"}
        self.engine = Controller(self.root)
        self.engine.demo_delay = 0
        self.configure()

    def configure(self):
        self.engine.accounts = AccountRoutes(self.config, broker_probe=lambda *_: self.report)

    def stage(self):
        chat = ChatFactory(self.engine, "conv_test")
        plan = {"title": "Totals", "goal": "Fix missing orders", "mode": "pr"}
        chat.stage(plan)
        project = chat.state()["projects"][0]
        return chat, project

    def send(self):
        chat, project = self.stage()
        chat.action("send", project["id"], 1)
        return chat.state()["projects"][0]["tasks"][0]["run"]["id"]

    def assert_state(self, run_id, state):
        self.assertEqual(self.engine.detail(run_id)["run"]["state"], state)

    def test_roles_and_one_durable_repair_then_operator(self):
        run_id = self.send()
        for _ in range(4):
            self.assertTrue(self.engine.step())
        self.assert_state(run_id, "build")
        self.engine = Controller(self.root)
        self.configure()
        for _ in range(3):
            self.assertTrue(self.engine.step())
        detail = self.engine.detail(run_id)
        self.assertEqual(detail["run"]["state"], "needs_you")
        self.assertEqual(detail["run"]["repair_round"], 1)
        self.assertEqual([event["data"]["model"] for event in detail["events"] if event["kind"] == "account_route"],
                         ["fixture-builder", "fixture-reviewer", "fixture-repair", "fixture-reviewer"])
        self.assertIn("used", detail["run"]["error"])
        # A manual retry may restart the normal builder, but cannot spend another repair round.
        self.engine.run_action(run_id, "retry")
        for _ in range(4):
            self.assertTrue(self.engine.step())
        self.assert_state(run_id, "needs_you")
        self.assertEqual(self.engine.detail(run_id)["run"]["repair_attempt"], 0)

    def test_non_reproducible_failure_stops_before_repair(self):
        run_id = self.send()
        for _ in range(3):
            self.assertTrue(self.engine.step())
        def passing(work, task, cancel):
            return [{**item, "code": 0} for item in original(work, task, cancel)]
        original = self.engine.demo_checks
        with patch.object(self.engine, "demo_checks", passing):
            self.assertTrue(self.engine.step())
        detail = self.engine.detail(run_id)
        self.assertIn("did not reproduce", detail["run"]["error"])
        self.assertIsNone(detail["run"]["repair_round"])

    def test_low_quota_resume_only_approved_route_and_no_fallback(self):
        run_id = self.send()
        self.engine.step()
        self.report["ordinary_usage_allowed"] = None
        self.engine.step()
        self.assert_state(run_id, "needs_you")
        with self.assertRaisesRegex(Conflict, "pins"):
            self.engine.resume_account(run_id, "paid", 123)
        with self.assertRaises(Conflict):
            self.engine.resume_account(run_id)
        self.report["ordinary_usage_allowed"] = True
        self.engine.resume_account(run_id)
        self.engine.step()
        self.assert_state(run_id, "verify")
        data = [event["data"] for event in self.engine.detail(run_id)["events"] if event["kind"] == "account_route"]
        self.assertEqual([item["model"] for item in data], ["fixture-builder"])

    def test_revision_pins_route_bindings_and_requires_reapproval(self):
        chat, project = self.stage()
        self.assertEqual(project["routing"]["roles"], self.config["send_off_routing"])
        self.assertNotIn("fake-workspace", str(project["routing"]))
        self.config["routes"][0]["user_id"] = "different"
        self.configure()
        with self.assertRaisesRegex(Conflict, "new plan revision"):
            chat.action("send", project["id"], 1)
        chat.stage({"title": "Totals", "goal": "Fix missing orders", "mode": "pr", "stack": False,
                    "max_rounds": 3, "max_minutes": 30, "issue_intake": False},
                   project_id=project["id"], revision=1)
        chat.action("send", project["id"], 2)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        self.config.pop("send_off_routing")
        self.configure()
        self.engine.step()
        self.assert_state(run_id, "needs_you")

    def test_model_choice_is_exact_and_rejects_paid_and_unknown_routes(self):
        for route in ("paid", "missing"):
            config = deepcopy(self.config)
            config["send_off_routing"]["repair"]["route"] = route
            with self.assertRaisesRegex(ValueError, "included"):
                AccountRoutes(config, broker_probe=lambda *_: {})
        account = self.engine.accounts.bind_role("planner")
        runner = object.__new__(OmnigentRunner)
        runner.subscription_split = runner.split_codex = True
        self.assertEqual(runner.subscription_marker(account)["model"], "fixture-planner")

    def test_planning_dispatches_the_pinned_model_only_after_account_admission(self):
        live = Mock(spec=["prepare", "plan", "repository"])
        live.prepare.return_value = self.engine.repository_receipt()["base_sha"]
        live.repository = "owner/repo"
        self.engine.live = live
        self.report["ordinary_usage_allowed"] = None
        with self.assertRaises(Conflict):
            self.engine.suggest({"profile": "default"})
        live.plan.assert_not_called()
        self.report["ordinary_usage_allowed"] = True
        self.engine.suggest({"profile": "default"})
        account = live.plan.call_args.kwargs["account"]
        self.assertEqual((account.route.id, account.model), ("codex", "fixture-planner"))

    def test_reviewer_can_request_repair_for_a_passing_candidate(self):
        chat = ChatFactory(self.engine, "conv_test")
        chat.stage({"title": "Names", "goal": "Fix names", "mode": "pr", "tasks": [demo.TASKS[1]]})
        project = chat.state()["projects"][0]
        chat.action("send", project["id"], 1)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        for _ in range(3):
            self.engine.step()
        with patch.object(demo, "critique", return_value={"verdict": "challenge", "finding": "Handle initials"}):
            self.engine.step()
        self.assertEqual(self.engine.detail(run_id)["run"]["repair_round"], 1)
