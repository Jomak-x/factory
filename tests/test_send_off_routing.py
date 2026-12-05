"""Run Send off and its recovery paths without an account or model service."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from factory import demo
from factory.accounts import AccountRoutes
from factory.app import ChatPlan
from factory.chat import ChatFactory
from factory.engine import Conflict, Controller
from factory.neon_budget import NeonBudget
from factory.omnigent_runner import OmnigentRunner
from factory.profiles import Profiles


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

    def stage(self, profile="default", chat_id="conv_test"):
        chat = ChatFactory(self.engine, chat_id)
        plan = {"title": "Totals", "goal": "Fix missing orders", "mode": "pr", "profile": profile}
        chat.stage(plan)
        project = chat.state()["projects"][0]
        return chat, project

    def send(self):
        chat, project = self.stage()
        chat.action("send", project["id"], 1)
        return chat.state()["projects"][0]["tasks"][0]["run"]["id"]

    def assert_state(self, run_id, state):
        self.assertEqual(self.engine.detail(run_id)["run"]["state"], state)

    def add_alternate_profile(self):
        backup = deepcopy(self.config["routes"][0])
        backup.update(id="alternate", workspace_id="other-workspace", user_id="other-user")
        backup["codex_broker"]["credential_directory"] = "/private/fake-alternate"
        self.config["routes"].append(backup)
        self.configure()
        self.engine.profiles = Profiles({"profiles": {"alternate": {
            "title": "Alternate subscription",
            "builder": {"route": "alternate", "model": "fixture-alternate"},
        }}})
        self.engine.accounts.validate_profile_routing(self.engine.profiles)

    def test_profile_only_overrides_its_approved_builder_and_quota_checkpoint(self):
        default_receipt = self.engine.routing_receipt("default")
        self.add_alternate_profile()
        primary_chat, primary = self.stage()
        alternate_chat, alternate = self.stage("alternate", "conv_other")
        self.assertEqual(primary["routing"], default_receipt)
        self.assertEqual(alternate["routing"]["roles"], {
            **primary["routing"]["roles"], "builder": {"route": "alternate", "model": "fixture-alternate"},
        })
        self.assertNotEqual(primary["routing"]["sha256"], alternate["routing"]["sha256"])
        self.assertNotIn("other-workspace", str(alternate["routing"]))
        primary_chat.action("send", primary["id"], 1)
        alternate_chat.action("send", alternate["id"], 1)
        primary_run = primary_chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        alternate_run = alternate_chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        alternate_allowed = False
        self.engine.accounts.broker_probe = lambda route, _: {
            **self.report, "ordinary_usage_allowed": route.id == "codex" or alternate_allowed,
        }
        for _ in range(12):
            if not self.engine.step():
                break
        self.assert_state(alternate_run, "needs_you")
        self.assertIn("fixture-builder", [
            event["data"]["model"] for event in self.engine.detail(primary_run)["events"]
            if event["kind"] == "account_route"
        ])
        with self.assertRaisesRegex(Conflict, "pins"):
            self.engine.resume_account(alternate_run, "codex")
        alternate_allowed = True
        self.engine.resume_account(alternate_run)
        self.assertTrue(self.engine.step())
        self.assert_state(alternate_run, "verify")
        self.assertEqual([
            (event["data"]["route_id"], event["data"]["model"])
            for event in self.engine.detail(alternate_run)["events"] if event["kind"] == "account_route"
        ], [("alternate", "fixture-alternate")])

    def test_send_off_account_is_saved_per_revision_and_probed_before_build(self):
        self.add_alternate_profile()
        chat, original = self.stage()
        plan = ChatPlan(
            title="Totals", goal="Fix missing orders", mode="pr", send_off_account="alternate",
        ).model_dump()
        chat.stage(plan, original["id"], original["revision"])
        project = chat.state()["projects"][0]
        self.assertEqual(project["chat_snapshot"]["send_off_account"], "alternate")
        self.assertEqual(project["routing"]["roles"]["builder"], {"route": "alternate", "model": "fixture-builder"})
        self.assertEqual(project["routing"]["roles"]["reviewer"]["route"], "codex")
        with self.assertRaisesRegex(Conflict, "current plan revision"):
            chat.action("send", project["id"], original["revision"])
        chat.action("send", project["id"], project["revision"])
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        self.assertTrue(self.engine.step())
        probes = []

        def exhausted(route, _):
            probes.append(route.id)
            return {**self.report, "ordinary_usage_allowed": False, "limit_status": "low"}

        self.engine.accounts.broker_probe = exhausted
        self.assertTrue(self.engine.step())
        self.assert_state(run_id, "needs_you")
        self.assertIn("alternate", probes)
        with self.assertRaisesRegex(Conflict, "pins"):
            self.engine.resume_account(run_id, "codex")

    def test_send_off_pins_a_named_account_without_role_routing(self):
        self.add_alternate_profile()
        self.config.pop("send_off_routing")
        self.engine.profiles = Profiles()
        self.configure()
        chat = ChatFactory(self.engine, "conv_test")
        chat.stage(ChatPlan(
            title="Totals", goal="Fix missing orders", mode="pr", send_off_account="alternate",
        ).model_dump())
        project = chat.state()["projects"][0]
        self.assertEqual(project["routing"]["account"], "alternate")
        chat.action("send", project["id"], project["revision"])
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        for _ in range(12):
            if not self.engine.step():
                break
        events = self.engine.detail(run_id)["events"]
        routes = [event["data"]["route_id"] for event in events if event["kind"] == "account_route"]
        self.assertGreaterEqual(len(routes), 2)
        self.assertEqual(set(routes), {"alternate"})

    def test_send_off_rejects_an_unconfigured_or_paid_account(self):
        chat = ChatFactory(self.engine, "conv_test")
        for route in ("missing", "paid"):
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, "configured Codex"):
                chat.stage({"title": "Totals", "goal": "Fix totals", "mode": "pr", "send_off_account": route})

    def test_neon_choice_is_capped_and_reviewer_uses_the_saved_codex_model(self):
        neon = {"route": "paid", "model": "neon/fixture"}
        reviewer = {"route": "codex", "model": "second-look"}
        self.config["routes"][1]["provider"] = "neon"
        self.config["send_off_neon_cap_cents"] = 5
        defaults = self.config["send_off_routing"]
        self.config["send_off_model_choices"] = {"builder": [defaults["builder"], neon],
                                                 "reviewer": [defaults["reviewer"], reviewer]}
        self.configure()
        budget = NeonBudget(self.root, {
            "worker_origin": "http://10.55.1.2:8783",
            "upstream_origin": "https://br-fixture-api.ai.us-east-2.neon.tech",
            "models": {"fixture": {"context_tokens": 1024, "output_tokens": 128,
                                   "input_microdollars_per_million": 1_000_000,
                                   "output_microdollars_per_million": 1_000_000}},
        })
        chat = ChatFactory(self.engine, "conv_test")
        plan = {"title": "Totals", "goal": "Fix totals", "mode": "pr",
                "send_off_models": {"builder": neon, "reviewer": reviewer}}
        with self.assertRaisesRegex(ValueError, "configure the capped gateway"):
            chat.stage({**plan, "neon_cap_cents": 5})
        self.engine.accounts.neon_budget = budget
        with self.assertRaisesRegex(ValueError, "Approve a Neon spend cap"):
            chat.stage({**plan, "neon_cap_cents": 6})
        with self.assertRaisesRegex(ValueError, "outside the Send off policy"):
            chat.stage({**plan, "send_off_models": {"reviewer": neon}, "neon_cap_cents": 5})
        chat.stage({**plan, "neon_cap_cents": 5})
        saved = chat.state()["projects"][0]
        self.assertEqual(saved["routing"]["neon_cap_cents"], 5)
        self.assertEqual(saved["neon_remaining_cents"], 5)
        self.assertEqual(saved["routing"]["roles"]["reviewer"], reviewer)
        chat.action("send", saved["id"], saved["revision"])
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        for _ in range(4):
            self.assertTrue(self.engine.step())
        self.assertEqual([(event["data"]["route_id"], event["data"]["model"])
                          for event in self.engine.detail(run_id)["events"] if event["kind"] == "account_route"],
                         [("paid", "neon/fixture"), ("codex", "second-look")])

    def configure_account_pool(self):
        self.add_alternate_profile()
        self.config["routes"][1]["provider"] = "neon"
        self.config["send_off_neon_cap_cents"] = 5
        defaults = self.config["send_off_routing"]
        self.config["send_off_model_choices"] = {
            role: [choice, {**choice, "route": "alternate"}]
            for role, choice in defaults.items() if role != "planner"
        }
        self.config["send_off_model_choices"]["builder"].append({"route": "paid", "model": "neon/fixture"})
        self.config["send_off_model_tiers"] = {"fixture-builder": "routine", "neon/fixture": "complex"}
        self.config["send_off_helpers"] = {"inspect": {"route": "codex", "model": "fast-inspector"}}
        self.configure()
        self.engine.accounts.neon_budget = NeonBudget(self.root, {
            "worker_origin": "http://10.55.1.2:8783",
            "upstream_origin": "https://br-fixture-api.ai.us-east-2.neon.tech",
            "models": {"fixture": {"context_tokens": 1024, "output_tokens": 128,
                                   "input_microdollars_per_million": 1_000_000,
                                   "output_microdollars_per_million": 1_000_000}},
        })

    def test_workloads_choose_different_models_from_the_same_approved_account_pool(self):
        self.configure_account_pool()
        for chat_id, title, expected in (
            ("conv_routine", "Fix an empty order label", ("codex", "fixture-builder", "routine", "alternate")),
            ("conv_complex", "Migrate the orders schema", ("paid", "neon/fixture", "complex", "codex")),
        ):
            with self.subTest(title=title):
                chat = ChatFactory(self.engine, chat_id)
                chat.stage({"title": title, "goal": "Preserve correct totals", "mode": "pr", "neon_cap_cents": 5,
                            "send_off_account_pool": ["paid", "codex", "alternate"],
                            "tasks": [{"key": "totals", "title": title, "description": title, "depends": []}]})
                draft = chat.state()["projects"][0]
                self.assertEqual(draft["routing"]["account_pool"], ["alternate", "codex", "paid"])
                self.assertFalse(draft["routing"]["roles"])
                chat.action("send", draft["id"], draft["revision"])
                run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
                routed = []
                for _ in range(8):
                    self.assertTrue(self.engine.step())
                    detail = self.engine.detail(run_id)
                    routed = [event["data"] for event in detail["events"] if event["kind"] == "account_route"]
                    if len(routed) == 2:
                        break
                self.assertEqual(len(routed), 2, detail["run"])
                builder, reviewer = routed
                self.assertEqual((builder["route_id"], builder["model"], builder["workload"], reviewer["route_id"]), expected)
                self.engine.project_action(draft["id"], "stop")

    def test_account_pool_limits_spend_fallbacks_and_helpers(self):
        self.configure_account_pool()
        with self.assertRaisesRegex(ValueError, "spend cap"):
            self.engine.plan_routing("default", {"send_off_account_pool": ["codex", "paid"]})
        with self.assertRaisesRegex(ValueError, "build, review, and repair"):
            self.engine.plan_routing("default", {"send_off_account_pool": ["paid"], "neon_cap_cents": 5})
        with self.assertRaisesRegex(ValueError, "outside|only accounts"):
            self.engine.plan_routing("default", {"send_off_account_pool": ["codex", "other"]})
        without_first = self.engine.plan_routing("default", {"send_off_account_pool": ["alternate"]})
        self.assertNotIn("helpers", without_first)
        self.assertEqual({choice["route"] for choices in without_first["candidates"].values() for choice in choices}, {"alternate"})

        self.engine.accounts.broker_probe = lambda route, _: {
            **self.report, "ordinary_usage_allowed": route.id != "codex",
        }
        receipt = self.engine.plan_routing("default", {"send_off_account_pool": ["codex", "alternate"]})
        context = {"project_id": "plan", "revision": 1, "run_id": "run"}
        account, tier = self.engine.accounts.bind_smart_role(receipt, "builder", {"title": "Fix label"}, **context)
        self.assertEqual((account.route.id, tier), ("alternate", "routine"))
        self.engine.accounts.broker_probe = lambda route, _: self.report
        account, _ = self.engine.accounts.bind_smart_role(receipt, "builder", {"title": "Fix label"},
            pinned={"route": "alternate", "model": "fixture-builder"}, **context)
        self.assertEqual(account.route.id, "alternate")

    def test_helper_routes_one_read_only_lookup_then_returns_to_the_same_build(self):
        self.config["send_off_helpers"] = {"inspect": {"route": "codex", "model": "fast-inspector"},
                                          "verify": {"route": "codex", "model": "independent-review"}}
        self.configure()
        run_id = self.send()
        self.assertTrue(self.engine.step())
        with self.engine.connect() as db:
            run = self.engine.row(db, "runs", run_id)
            project = self.engine.row(db, "projects", run["project_id"])
        task = project["tasks"][0]
        def requested(work, *_args, **_kwargs):
            (work / "retained.txt").write_text("builder progress")
            return {"reply": {"helper": {"kind": "verify", "question": "Which check covers empty orders?"}}}

        def child(work, _prompt, _cancel, account, role, **_kwargs):
            self.assertEqual((account.model, role), ("independent-review", "helper"))
            self.assertEqual((work / "retained.txt").read_text(), "builder progress")
            return {"findings": "Run the existing empty orders check."}, None

        def finish(work, _task, prompt, *_args, **_kwargs):
            self.assertIn("Run the existing empty orders check.", prompt)
            self.assertNotIn("optional_helper", prompt)
            self.assertEqual((work / "retained.txt").read_text(), "builder progress")
            return {"reply": {"helper": {"kind": "inspect", "question": "Try a second helper?"}}}

        with patch.object(self.engine, "live", Mock(omnigent=None)) as live:
            live.build.side_effect = requested
            live.read_only_model.side_effect = child
            self.engine.build(run, project, task)
            self.engine.build(run, project, task)
            live.build.side_effect = finish
            self.engine.build(run, project, task)
            live.read_only_model.assert_called_once()
        self.assert_state(run_id, "verify")

    def test_profile_builder_model_change_requires_fresh_approval(self):
        self.add_alternate_profile()
        chat, project = self.stage("alternate")
        self.engine.profiles.require("alternate")["builder"]["model"] = "fixture-second"
        with self.assertRaisesRegex(Conflict, "new plan revision"):
            chat.action("send", project["id"], 1)
        chat.stage({"title": "Totals", "goal": "Fix missing orders", "mode": "pr", "profile": "alternate",
                    "stack": False, "max_rounds": 3, "max_minutes": 30, "issue_intake": False},
                   project_id=project["id"], revision=1)
        chat.action("send", project["id"], 2)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        self.assertTrue(self.engine.step())
        self.engine.profiles.require("alternate")["builder"]["model"] = "fixture-third"
        with patch.object(self.engine.accounts, "broker_probe") as probe:
            self.assertTrue(self.engine.step())
            probe.assert_not_called()
        self.assert_state(run_id, "needs_you")

    def test_profile_builder_requires_pinned_included_route_and_distinct_repair_model(self):
        for route, model, message in (
            ("paid", "fixture-builder", "included"), ("missing", "fixture-builder", "included"),
            ("codex", "fixture-repair", "distinct"), ("codex", "modern model", "exact"),
        ):
            with self.subTest(route=route, model=model), self.assertRaisesRegex(ValueError, message):
                self.engine.accounts.validate_profile_routing(Profiles({"profiles": {"extra": {
                    "builder": {"route": route, "model": model},
                }}}))
        self.config.pop("send_off_routing")
        self.configure()
        with self.assertRaisesRegex(ValueError, "send_off_routing"):
            self.engine.accounts.validate_profile_routing(Profiles({"profiles": {"extra": {
                "builder": {"route": "codex", "model": "fixture-builder"},
            }}}))
        with self.assertRaisesRegex(ValueError, "exact route and model"):
            Profiles({"profiles": {"extra": {"builder": {"route": "codex", "model": None}}}})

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
