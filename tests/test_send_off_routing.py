"""Run Send off and its recovery paths without an account or model service."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from factory import demo
from factory.accounts import AccountPause, AccountRoutes
from factory.app import ChatAction, ChatPlan, Project, make_app
from factory.chat import ChatFactory
from factory.engine import Conflict, Controller
from factory.gitops import git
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

    def configure_account_pool(self, maximum=5):
        self.add_alternate_profile()
        self.config["routes"][1]["provider"] = "neon"
        self.config["send_off_neon_cap_cents"] = maximum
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
        default = self.engine.plan_routing("default", {"send_off_account_pool": ["codex", "paid"]})
        self.assertEqual(default["neon_cap_cents"], 5)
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

    def test_reviewer_prefers_an_independent_model_only_with_a_matching_rating(self):
        self.configure_account_pool()
        budget = self.engine.accounts.neon_budget
        included = self.config["send_off_routing"]["builder"].copy()
        self.config["send_off_routing"]["reviewer"] = included
        self.config["send_off_model_choices"]["reviewer"] = [
            included, {"route": "paid", "model": "neon/fixture"},
        ]
        context = {"project_id": "plan", "revision": 1, "run_id": "run"}
        for rating, expected_route in (("routine", "paid"), (None, "codex"), ("complex", "codex")):
            with self.subTest(rating=rating):
                tiers = {"fixture-builder": "routine"}
                if rating is not None:
                    tiers["neon/fixture"] = rating
                self.config["send_off_model_tiers"] = tiers
                self.configure()
                self.engine.accounts.neon_budget = budget
                receipt = self.engine.plan_routing("default", {"send_off_account_pool": ["codex", "paid"]})
                account, workload = self.engine.accounts.bind_smart_role(
                    receipt, "reviewer", {"title": "Fix a label"},
                    builder_route="codex", builder_model="fixture-builder", **context,
                )
                self.assertEqual((account.route.id, workload), (expected_route, "routine"))

    def test_neon_review_routes_on_one_gateway_do_not_outweigh_price(self):
        self.configure_account_pool()
        self.config["routes"].append({**self.config["routes"][1], "id": "paid-alternate", "agent_id": "other-pi"})
        cheaper = {"route": "paid", "model": "neon/cheaper"}
        expensive = {"route": "paid-alternate", "model": "neon/expensive"}
        self.config["send_off_model_choices"]["reviewer"].extend((expensive, cheaper))
        self.config["send_off_model_tiers"].update({choice["model"]: "complex" for choice in (cheaper, expensive)})
        gateway = self.engine.accounts.neon_budget.config.model_dump()
        spec = gateway["models"]["fixture"]
        gateway["models"].update(cheaper=spec, expensive={**spec, "input_microdollars_per_million": 2_000_000})
        self.configure()
        self.engine.accounts.neon_budget = NeonBudget(self.root, gateway)
        receipt = self.engine.plan_routing("default", {"send_off_account_pool": ["codex", "paid", "paid-alternate"]})
        task = {"title": "Migrate the orders schema"}
        context = {"project_id": "plan", "revision": 1, "run_id": "run",
                   "builder_route": "paid", "builder_model": "neon/fixture"}

        account, _ = self.engine.accounts.bind_smart_role(receipt, "reviewer", task, **context)
        self.assertEqual((account.route.id, account.model), (cheaper["route"], cheaper["model"]))
        account, _ = self.engine.accounts.bind_smart_role(receipt, "reviewer", task, pinned=expensive, **context)
        self.assertEqual((account.route.id, account.model), (expensive["route"], expensive["model"]))

    def test_orbit_tool_keeps_the_approved_pool_model_overrides_and_cap(self):
        self.configure_account_pool()
        choice = {"route": "paid", "model": "neon/fixture"}
        with patch.dict("os.environ", {"FACTORY_PASSWORD": ""}):
            app = make_app(self.root / "pool-edit", config={}, worker=False)
        with TestClient(app) as client:
            app.state.service.accounts = self.engine.accounts
            path = "/api/factory-chat/conv_pool_edit"
            brief = {"title": "Fix totals", "goal": "Preserve valid totals", "tasks": [demo.TASKS[0]]}
            options = {"send_off_account_pool": ["codex", "paid"], "send_off_models": {"builder": choice},
                       "neon_cap_cents": 2}
            response = client.post(path, json={"action": "stage", "plan": {**brief, **options, "mode": "pr"}})
            self.assertEqual(response.status_code, 200, response.text)
            initial = response.json()
            self.assertIn(choice, initial["send_off_model_choices"]["builder"])
            draft, = initial["projects"]
            self.assertEqual(draft["routing"]["candidates"]["builder"], [choice])
            self.assertEqual(draft["routing"]["model_overrides"], options["send_off_models"])
            response = client.post(f"{path}/orbit-draft", json={
                "project_id": draft["id"], "revision": 1,
                "plan": {**brief, "title": "Protect valid order totals"},
            })
            self.assertEqual(response.status_code, 200, response.text)
            approved = client.post(path, json={"action": "queue", "project_id": draft["id"], "revision": 2})
            self.assertEqual(approved.status_code, 200, approved.text)
            saved, = approved.json()["projects"]
            self.assertEqual({key: saved[key] for key in options}, options)
            self.assertEqual(saved["routing"], draft["routing"])

    def test_orbit_default_pool_includes_profile_override_and_review_routes(self):
        self.add_alternate_profile()
        with patch.dict("os.environ", {"FACTORY_PASSWORD": ""}):
            app = make_app(self.root / "profile-pool", config={}, worker=False)
        with TestClient(app) as client:
            service = app.state.service
            service.live = SimpleNamespace(
                verify_checks=[], repository="fixture/orders", base_branch="demo-base",
                verifier_image="fixture", prepare=lambda: git(service.repo, "rev-parse", "HEAD"),
            )
            service.accounts = self.engine.accounts
            service.profiles.require("ponytail-pstack")["builder"] = {"route": "alternate", "model": "fixture-alternate"}
            route = "/api/factory-chat/conv_profile_pool"
            response = client.post(f"{route}/orbit-draft", json={
                "plan": {"title": "Fix totals", "goal": "Preserve valid totals", "tasks": [demo.TASKS[0]]},
            })
            self.assertEqual(response.status_code, 200, response.text)
            draft, = client.post(route, json={"action": "state"}).json()["projects"]
            self.assertCountEqual(draft["send_off_account_pool"], ["codex", "alternate"])
            self.assertEqual(draft["routing"]["candidates"]["builder"], [
                {"route": "alternate", "model": "fixture-alternate"},
            ])
            self.assertTrue(draft["routing"]["candidates"]["reviewer"])

    def test_neon_default_and_maximum_are_saved_with_the_send_off(self):
        self.configure_account_pool(maximum=10_000)
        chat = ChatFactory(self.engine, "conv_neon_standard_cap")
        plan = {"title": "Fix totals", "goal": "Preserve valid totals", "mode": "pr",
                "send_off_account_pool": ["codex", "paid"]}

        chat.stage(plan)
        settings = chat.state()
        self.assertEqual(settings["send_off_neon_default_cap_cents"], 1_000)
        self.assertEqual(settings["send_off_neon_cap_cents"], 10_000)
        self.assertEqual(settings["projects"][0]["routing"]["neon_cap_cents"], 1_000)

        maximum = self.engine.plan_routing("default", {**plan, "neon_cap_cents": 10_000})
        self.assertEqual(maximum["neon_cap_cents"], 10_000)
        with self.assertRaisesRegex(ValueError, "spend cap"):
            self.engine.plan_routing("default", {**plan, "neon_cap_cents": 10_001})

    def test_configured_neon_default_preserves_saved_caps(self):
        self.configure_account_pool(maximum=10_000)
        plan = {"title": "Fix totals", "goal": "Preserve valid totals", "mode": "pr",
                "send_off_account_pool": ["codex", "paid"]}
        old = ChatFactory(self.engine, "conv_old_neon")
        explicit = ChatFactory(self.engine, "conv_explicit_neon")
        approved = old.stage(plan)
        # Drafts staged before cap materialization omitted this field.
        with self.engine.connect(True) as db:
            db.execute("UPDATE projects SET chat_snapshot=json_remove(chat_snapshot, '$.neon_cap_cents') WHERE id=?",
                       (approved["id"],))
        old.action("queue", approved["id"], approved["revision"])
        saved = old.project(approved["id"])["routing"]
        draft = explicit.stage({**plan, "neon_cap_cents": 1_500})
        self.assertEqual(saved["neon_cap_cents"], 1_000)

        self.config["send_off_neon_default_cap_cents"] = 2_000
        budget = self.engine.accounts.neon_budget
        self.configure()
        self.engine.accounts.neon_budget = budget

        old.action("send", approved["id"], approved["revision"])
        old_project = old.project(approved["id"])
        self.assertEqual(old_project["status"], "active")
        self.assertEqual(self.engine.project_routing(old_project), saved)
        explicit.action("send", draft["id"], draft["revision"])
        self.assertEqual(explicit.project(draft["id"])["routing"]["neon_cap_cents"], 1_500)

        new = ChatFactory(self.engine, "conv_new_neon")
        implicit = new.stage(plan)
        new.action("send", implicit["id"], implicit["revision"])
        state = new.state()
        self.assertEqual(state["send_off_neon_default_cap_cents"], 2_000)
        self.assertEqual(state["send_off_neon_cap_cents"], 10_000)
        self.assertEqual(state["projects"][0]["approved_revision"], implicit["revision"])
        self.assertEqual(state["projects"][0]["routing"]["neon_cap_cents"], 2_000)
        self.assertEqual(state["projects"][0]["neon_remaining_cents"], 2_000)
        fixed = self.engine.plan_routing("default", {
            "send_off_models": {"builder": {"route": "paid", "model": "neon/fixture"}},
        })
        self.assertEqual(fixed["neon_cap_cents"], 2_000)

    def test_implicit_paid_cap_survives_rollback_and_orbit_draft_edits(self):
        self.configure_account_pool(maximum=10_000)
        self.engine.accounts.neon_default_cap_cents = 2_000
        with patch.dict("os.environ", {"FACTORY_PASSWORD": ""}):
            app = make_app(self.root / "rollback-draft", config={}, worker=False)
        with TestClient(app) as client:
            service = app.state.service
            service.accounts = self.engine.accounts
            chat = ChatFactory(service, "conv_rollback")
            route = "/api/factory-chat/conv_rollback"
            brief = {"title": "Fix totals", "goal": "Preserve valid totals", "tasks": [demo.TASKS[0]]}
            plan = {**brief, "mode": "pr", "send_off_account_pool": ["codex", "paid"]}
            staged = chat.stage(plan, request_id="rollback-fixture")
            project = chat.project(staged["id"])
            signed = project["routing"]
            self.assertEqual(signed["neon_cap_cents"], 2_000)

            # The previous decoder read only chat_snapshot and defaulted omitted caps to $10.
            service.accounts.neon_default_cap_cents = 1_000
            self.assertEqual(service.plan_routing(project["profile"], project["chat_snapshot"]), signed)
            self.assertEqual(chat.stage(plan, request_id="rollback-fixture"), staged)
            revised = client.post(f"{route}/orbit-draft", json={
                "project_id": project["id"], "revision": 1, "plan": {**brief, "title": "Protect valid totals"},
            })
            self.assertEqual(revised.status_code, 200, revised.text)
            chat.action("queue", project["id"], 2)
            project = chat.project(project["id"])
            self.assertEqual(project["approved_revision"], 2)
            self.assertEqual(project["chat_snapshot"]["neon_cap_cents"], 2_000)
            self.assertEqual(service.plan_routing(project["profile"], project["chat_snapshot"]), signed)
            self.assertEqual(project["routing"], signed)

    def test_configured_neon_default_must_be_a_whole_cent_within_the_ceiling(self):
        broker_probe = Mock()
        capped = {**self.config, "send_off_neon_cap_cents": 1_000}
        for cap in (None, True, 0, -1, 1001, 1000.0, "1000"):
            with self.subTest(cap=cap), self.assertRaisesRegex(ValueError, "default Neon cap"):
                AccountRoutes({**capped, "send_off_neon_default_cap_cents": cap}, broker_probe=broker_probe)
        with self.assertRaisesRegex(ValueError, "default Neon cap"):
            AccountRoutes({**self.config, "send_off_neon_default_cap_cents": 1}, broker_probe=broker_probe)
        for cap in (1, 1_000):
            with self.subTest(cap=cap):
                accounts = AccountRoutes({**capped, "send_off_neon_default_cap_cents": cap}, broker_probe=broker_probe)
                self.assertEqual(accounts.neon_default_cap_cents, cap)

    def test_explicit_neon_override_stops_before_dispatch_when_the_cap_is_spent(self):
        self.configure_account_pool()
        chat = ChatFactory(self.engine, "conv_capped_neon")
        project = chat.stage({
            "title": "Fix totals", "goal": "Preserve valid totals", "mode": "pr",
            "send_off_account_pool": ["codex", "paid"], "neon_cap_cents": 1,
            "send_off_models": {"builder": {"route": "paid", "model": "neon/fixture"}},
        })
        chat.action("send", project["id"], 1)
        budget = self.engine.accounts.neon_budget
        scope = f"{project['id']}:1"
        with budget.lease(scope, "neon/fixture", 1, time.time() + 30) as lease:
            while budget.affords(scope, "neon/fixture", 1):
                _, charge, maximum = budget.reserve(lease.key, "fixture", 128)
                budget.settle(scope, charge, "fixture", maximum, None, lease_key=lease.key)
        self.assertTrue(self.engine.step())
        self.assertTrue(self.engine.step())
        current, = chat.state()["projects"]
        self.assertEqual(current["neon_remaining_cents"], 0)
        run = current["tasks"][0]["run"]
        self.assertEqual(run["state"], "needs_you")
        self.assertIsNone(run["candidate_sha"])
        self.assertEqual([event["data"]["reason"] for event in run["events"] if event["kind"] == "account_pause"],
                         ["paid_cap"])
        self.assertFalse(any(event["kind"] == "account_route" for event in run["events"]))
        self.assertEqual(run["account_pause"]["action"], "restore_neon_gateway")
        self.assertNotIn("neon_extension", run["account_pause"])
        self.assertNotIn("neon_resume", run["account_pause"])
        overview = chat.control_status(project["id"])["send_offs"][0]["runs"][0]
        self.assertEqual(overview["account_pause"], run["account_pause"])
        with self.engine.connect(True) as db:
            for _ in range(30):
                self.engine.event(db, run["id"], "model_usage", "Reported fixture usage",
                                  usage={"input_tokens": 1}, credential="private-fixture-marker")
        history = chat.control_run(project["id"], run["id"], 0)
        self.assertEqual(history["account_pause"]["reason"], "paid_cap")
        self.assertEqual(len(history["events"]), 25)
        cursor = history["next_after_event"]
        self.assertIsInstance(cursor, int)
        self.assertTrue(all(event["idx"] > cursor for event in chat.control_run(
            project["id"], run["id"], cursor,
        )["events"]))
        self.assertNotIn("private-fixture-marker", json.dumps(history))
        with self.assertRaises(KeyError):
            ChatFactory(self.engine, "conv_unrelated").control_run(project["id"], run["id"], 0)
        with self.assertRaisesRegex(Conflict, "within its spend cap"):
            self.engine.resume_account(run["id"])

    def stage_neon_review_checkpoint(self, *, sibling=False):
        self.configure_account_pool()
        budget = self.engine.accounts.neon_budget
        self.config["routes"][2]["codex_broker"]["allow_prepaid_credits"] = True
        self.config["send_off_model_choices"]["reviewer"].extend([
            {"route": "paid", "model": "neon/fixture"}, {"route": "alternate", "model": "fixture-builder"},
        ])
        self.config["send_off_model_tiers"]["neon/fixture"] = "routine"
        self.configure()
        self.engine.accounts.neon_budget = budget
        chat = ChatFactory(self.engine, "conv_included_review")
        draft = chat.stage({"title": "Fix initials", "goal": "Preserve valid initials", "mode": "auto" if sibling else "pr",
                            "send_off_account_pool": ["codex", "paid", "alternate"],
                            "tasks": [demo.TASKS[1], demo.TASKS[0]] if sibling else [demo.TASKS[1]]})
        chat.action("send", draft["id"], draft["revision"])
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        for state in ("build", "verify", "review"):
            self.assertTrue(self.engine.step())
            self.assert_state(run_id, state)
        return chat, draft, run_id, budget

    def test_neon_review_resumes_on_an_exact_approved_included_reviewer(self):
        chat, draft, run_id, budget = self.stage_neon_review_checkpoint()
        with patch.object(self.engine, "review_finding", side_effect=AccountPause("paid_cap", {"id": "paid"})):
            self.assertTrue(self.engine.step())
        original = self.engine.run_record(run_id)["run"]
        with self.engine.connect() as db:
            project = self.engine.row(db, "projects", draft["id"])
            history = self.engine.account_history(db, original)
            checkpoint = history["account_pause"]["event_id"]
            verification_id = self.engine.review_checkpoint_verification(db, original)
            self.assertEqual(history["account_route"]["route_id"], "paid")
            self.assertEqual(history["account_route"]["role"], "reviewer")
            offer = self.engine.neon_checkpoint_offer(db, project, original, history["account_pause"])
            self.assertEqual(offer["increase_cents"], 0)
            db.execute("SAVEPOINT stale_verification")
            self.engine.event(db, run_id, "verification_started", "Saved candidate is being verified again")
            self.assertIsNone(self.engine.neon_checkpoint_offer(db, project, original, history["account_pause"]))
            db.execute("ROLLBACK TO stale_verification")
            db.execute("RELEASE stale_verification")
            choices = self.engine.reviewer_checkpoint_fallbacks(db, original, project, history)
            self.assertIn({"route_id": "alternate", "label": "Fixture subscription", "model": "fixture-reviewer"}, choices)
            self.assertNotIn("fixture-builder", {item["model"] for item in choices})
            for changed in ({"candidate_sha": "0" * 40}, {"worker_fence": "old"}, {"round": original["round"] + 1}):
                self.assertFalse(self.engine.reviewer_checkpoint_fallbacks(db, {**original, **changed}, project, history))
            mayhem = {**project, "mode": "mayhem"}
            self.assertFalse(self.engine.reviewer_checkpoint_fallbacks(db, original, mayhem, history))
            self.engine.set_mayhem(chat.chat_id, True)
            self.assertEqual(self.engine.reviewer_checkpoint_fallbacks(db, original, mayhem, history), choices)
            self.assertFalse(self.engine.reviewer_checkpoint_fallbacks(db, original, {**mayhem, "mayhem_exited": True}, history))
        with self.engine.connect(True) as db:
            route_event = history["account_route"]
            db.execute("UPDATE events SET data=json_set(data,'$.model','neon/unapproved') WHERE idx=?",
                       (route_event["event_id"],))
            self.assertFalse(self.engine.reviewer_checkpoint_fallbacks(db, original, project, history))
            db.execute("UPDATE events SET data=json_set(data,'$.model',?) WHERE idx=?",
                       (route_event["model"], route_event["event_id"]))

        request = {"action": "account_resume_review", "project_id": draft["id"], "run_id": run_id,
                   "revision": draft["revision"], "checkpoint_event_id": checkpoint,
                   "route_id": "alternate", "model": "fixture-reviewer"}
        ChatAction.model_validate(request)
        for wrong in ({"checkpoint_event_id": checkpoint - 1}, {"revision": draft["revision"] + 1},
                      {"model": "fixture-builder"}, {"route_id": "paid", "model": "neon/fixture"}):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(Conflict, "approved included reviewer"):
                chat.action(**(request | wrong))
        self.assert_state(run_id, "needs_you")
        chat.action("resume", draft["id"])
        chat.action("pause", draft["id"])
        chat.action(**request)
        self.assertEqual(chat.project(draft["id"])["status"], "paused")
        self.assertFalse(self.engine.step())
        chat.action("resume", draft["id"])

        self.engine = Controller(self.root)
        self.engine.demo_delay = 0
        self.configure()
        self.engine.accounts.neon_budget = budget
        with patch.object(self.engine, "review_finding", wraps=self.engine.review_finding) as review:
            self.assertTrue(self.engine.step())
        bound = review.call_args.args[3]
        self.assertEqual((bound.route.id, bound.model), ("alternate", "fixture-reviewer"))
        self.assertFalse(bound.route.broker.allow_prepaid_credits)
        self.assertIsNone(bound.neon_cap_cents)
        final = self.engine.run_record(run_id)
        self.assertEqual(final["project"]["routing"], project["routing"])
        for key in ("attempt", "round", "base_sha", "candidate_sha"):
            self.assertEqual(final["run"][key], original[key])
        self.assertEqual(final["run"]["state"], "publish")
        resumed, = [event["data"] for event in final["events"] if event["kind"] == "account_resume"]
        self.assertEqual((resumed["route_id"], resumed["model"], resumed["checkpoint_event_id"]),
                         ("alternate", "fixture-reviewer", checkpoint))
        self.assertEqual(sum(event["kind"] == "verification" for event in final["events"]), 1)
        self.assertEqual(verification_id, resumed["verification_event_id"])

    def test_neon_review_can_run_while_its_paid_sibling_remains_at_the_checkpoint(self):
        self.assert_included_review_runs_with_paused_sibling("paid_cap")

    def test_neon_review_can_run_while_its_gateway_sibling_remains_at_the_checkpoint(self):
        self.assert_included_review_runs_with_paused_sibling("neon_gateway")

    def assert_included_review_runs_with_paused_sibling(self, reason):
        chat, draft, run_id, budget = self.stage_neon_review_checkpoint(sibling=True)
        original = self.engine.run_record(run_id)["run"]
        with self.engine.connect(True) as db:
            sibling_id, = db.execute("SELECT id FROM runs WHERE project_id=? AND id!=?", (draft["id"], run_id)).fetchone()
            db.execute("UPDATE runs SET state='build',base_sha=?,base_branch=? WHERE id=?",
                       (original["base_sha"], original["base_branch"], sibling_id))
            sibling = self.engine.row(db, "runs", sibling_id)
        paid_pause = AccountPause(reason, self.engine.accounts.snapshot(self.engine.accounts.routes["paid"]))

        def sibling_pauses_before_reviewer(*args, **kwargs):
            self.engine.pause_account(sibling, paid_pause)
            raise paid_pause

        with patch.object(self.engine, "review_finding", side_effect=sibling_pauses_before_reviewer):
            self.assertTrue(self.engine.step())
        self.assert_state(run_id, "needs_you")
        self.assert_state(sibling_id, "needs_you")
        project = chat.project(draft["id"])
        self.assertEqual((project["status"], project["account_pause_owner"]), ("paused", sibling_id))
        with self.engine.connect(True) as db:
            pause = self.engine.account_history(db, original)["account_pause"]
            sibling_history = self.engine.account_history(db, sibling)
            sibling_event = sibling_history["account_pause"]["event_id"]
            db.execute("SAVEPOINT unrelated_hold")
            db.execute("UPDATE events SET data=json_set(data,'$.reason','quota','$.route_id','codex') WHERE idx=?",
                       (sibling_event,))
            self.engine.resume_checkpoint_project(db, original, project, pause, allow_paid_sibling=True)
            self.assertEqual(self.engine.row(db, "projects", draft["id"])["status"], "paused")
            db.execute("ROLLBACK TO unrelated_hold")
            db.execute("RELEASE unrelated_hold")
            db.execute("SAVEPOINT fenced_hold")
            db.execute("UPDATE runs SET worker_fence='fixture' WHERE id=?", (sibling_id,))
            self.engine.resume_checkpoint_project(db, original, project, pause, allow_paid_sibling=True)
            self.assertEqual(self.engine.row(db, "projects", draft["id"])["account_pause_owner"], sibling_id)
            db.execute("ROLLBACK TO fenced_hold")
            db.execute("RELEASE fenced_hold")
        budget_scope = f"{draft['id']}:{draft['revision']}"
        cap = project["routing"]["neon_cap_cents"]
        balance = budget.remaining(budget_scope, cap)

        chat.action("account_resume_review", draft["id"], draft["revision"], run_id,
                    checkpoint_event_id=pause["event_id"], route_id="alternate", model="fixture-reviewer")
        resumed_project = chat.project(draft["id"])
        self.assertEqual((resumed_project["status"], resumed_project["account_pause_owner"]), ("active", None))
        with patch.object(self.engine, "review_finding", wraps=self.engine.review_finding) as review:
            self.assertTrue(self.engine.step())
        self.assertEqual((review.call_args.args[3].route.id, review.call_args.args[3].model),
                         ("alternate", "fixture-reviewer"))
        self.assertIsNone(review.call_args.args[3].neon_cap_cents)
        self.assertEqual(budget.remaining(budget_scope, cap), balance)
        current = self.engine.run_record(run_id)["run"]
        for key in ("attempt", "round", "base_sha", "candidate_sha"):
            self.assertEqual(current[key], original[key])
        self.assertEqual(current["state"], "publish")
        self.assert_state(sibling_id, "needs_you")
        with self.engine.connect() as db:
            self.assertEqual(self.engine.account_history(db, sibling), sibling_history)

    def test_neon_review_can_select_an_included_reviewer_after_a_prebind_pause(self):
        chat, draft, run_id, budget = self.stage_neon_review_checkpoint()
        original_probe = self.engine.accounts.broker_probe
        self.engine.accounts.broker_probe = lambda *_: {**self.report, "ordinary_usage_allowed": False}
        with patch.object(budget, "gateway_health", return_value=(False, False, False)):
            self.assertTrue(self.engine.step())
        self.engine.accounts.broker_probe = original_probe
        with self.engine.connect() as db:
            run = self.engine.row(db, "runs", run_id)
            project = self.engine.row(db, "projects", draft["id"])
            history = self.engine.account_history(db, run)
            pause = history["account_pause"]
            self.assertEqual((pause["stage"], pause["reason"], pause["route_id"]), ("review", "neon_gateway", "paid"))
            self.assertEqual(history["account_route"]["role"], "builder")
            choices = self.engine.reviewer_checkpoint_fallbacks(db, run, project, history)
            self.assertIn({"route_id": "alternate", "label": "Fixture subscription", "model": "fixture-reviewer"}, choices)
            self.assertNotIn("fixture-builder", {choice["model"] for choice in choices})
        request = {"action": "account_resume_review", "project_id": draft["id"], "run_id": run_id,
                   "revision": draft["revision"], "checkpoint_event_id": pause["event_id"],
                   "route_id": "alternate", "model": "fixture-reviewer"}
        with self.assertRaisesRegex(Conflict, "approved included reviewer"):
            chat.action(**(request | {"checkpoint_event_id": pause["event_id"] - 1}))
        with self.assertRaisesRegex(Conflict, "approved included reviewer"):
            chat.action(**(request | {"model": "fixture-builder"}))
        chat.action(**request)
        self.assertTrue(self.engine.step())
        result = self.engine.run_record(run_id)
        self.assertEqual((result["run"]["state"], result["run"]["candidate_sha"]), ("publish", run["candidate_sha"]))

    def test_neon_review_rechecks_the_native_policy_after_probing_the_included_route(self):
        chat, draft, run_id, _ = self.stage_neon_review_checkpoint()
        with patch.object(self.engine, "review_finding", side_effect=AccountPause("paid_cap", {"id": "paid"})):
            self.assertTrue(self.engine.step())
        with self.engine.connect() as db:
            run = self.engine.row(db, "runs", run_id)
            pause = self.engine.account_history(db, run)["account_pause"]
            saved_scope = self.engine.row(db, "projects", draft["id"])["policy_scope"]
        scope = "native:original_review"
        bind = self.engine.accounts.bind_choice

        def resume(policy_scope=scope):
            return self.engine.resume_review_on_included_route(
                chat.chat_id, draft["id"], run_id, draft["revision"], pause["event_id"],
                "alternate", "fixture-reviewer", policy_scope=policy_scope,
            )

        def set_project_scope(value):
            with self.engine.connect(True) as db:
                db.execute("UPDATE projects SET policy_scope=? WHERE id=?", (value, draft["id"]))

        def rebind_project(*args, **kwargs):
            set_project_scope(scope)
            return bind(*args, **kwargs)

        with patch.object(self.engine.accounts, "bind_choice", side_effect=rebind_project) as probe:
            with self.assertRaisesRegex(Conflict, "Send off policy changed"):
                resume()
            probe.assert_called_once()
        with patch.object(self.engine.accounts, "bind_choice") as probe:
            with self.assertRaisesRegex(Conflict, "Send off policy changed"):
                resume("native:different_review")
            probe.assert_not_called()
        set_project_scope(saved_scope)

        def edit_native_policy(*args, **kwargs):
            self.engine.save_policy(scope, 0, {"max_minutes": 1})
            return bind(*args, **kwargs)

        with patch.object(self.engine.accounts, "bind_choice", side_effect=edit_native_policy) as probe:
            with self.assertRaisesRegex(Conflict, "Send off policy changed"):
                resume()
            probe.assert_called_once()
        with patch.object(self.engine.accounts, "bind_choice") as probe:
            with self.assertRaisesRegex(Conflict, "Send off policy changed"):
                resume()
            probe.assert_not_called()

        self.assert_state(run_id, "needs_you")
        self.assertFalse(any(event["kind"] == "account_resume" for event in self.engine.run_record(run_id)["events"]))
        self.engine.save_policy(scope, 1, {})
        resume()
        self.assert_state(run_id, "review")

    def test_failed_checks_resume_the_same_paid_reviewer_for_reproduction(self):
        self.check_failed_review_resume(draining=False)

    def test_exited_mayhem_resumes_only_the_funded_admitted_reviewer(self):
        self.check_failed_review_resume(draining=True)

    def check_failed_review_resume(self, *, draining):
        self.configure_account_pool(maximum=3_000 if draining else 5)
        budget = self.engine.accounts.neon_budget
        self.config["send_off_model_choices"]["reviewer"].append({"route": "paid", "model": "neon/fixture"})
        self.config["send_off_model_tiers"]["neon/fixture"] = "routine"
        self.configure()
        self.engine.accounts.neon_budget = budget
        if draining:
            capability = patch.object(budget, "gateway_health", return_value=(True, False, True))
            capability.start()
            self.addCleanup(capability.stop)
        chat = ChatFactory(self.engine, "conv_failed_review")
        if draining:
            self.engine.set_mayhem(chat.chat_id, True)
        project = chat.stage({"title": "Fix initials", "goal": "Correct initials", "mode": "mayhem" if draining else "pr",
                              "neon_cap_cents": 5, "send_off_account_pool": ["codex", "paid", "alternate"], "tasks": [demo.TASKS[1]]})
        chat.action("start_mayhem" if draining else "send", project["id"], project["revision"])
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        original = self.engine.demo_checks
        def failing(*args, **kwargs):
            return [{**item, "code": 1, "output": "fixture failure"} for item in original(*args, **kwargs)]
        with patch.object(self.engine, "demo_checks", side_effect=failing):
            for expected in ("build", "verify", "review"):
                self.assertTrue(self.engine.step())
                self.assert_state(run_id, expected)
            with patch.object(self.engine, "review_finding", side_effect=AccountPause("paid_cap", {"id": "paid"})):
                self.assertTrue(self.engine.step())
            if draining:
                scope = f"{project['id']}:1"
                with budget.lease(scope, "neon/fixture", 5, time.time() + 60) as lease:
                    while budget.affords(scope, "neon/fixture", 5):
                        _, charge, maximum = budget.reserve(lease.key, "fixture", 128)
                        budget.settle(scope, charge, "fixture", maximum, None, lease_key=lease.key)
                with self.engine.connect() as db:
                    run = self.engine.row(db, "runs", run_id)
                    pause = self.engine.account_history(db, run)["account_pause"]
                self.engine.resume_account(run_id, "paid", 2_005, previous_cap_cents=5, model="neon/fixture",
                                           chat_id=chat.chat_id, revision=1, checkpoint_event_id=pause["event_id"])
                with budget.lease(scope, "neon/fixture", 2_005, time.time() + 60, original_cap_cents=5) as raised:
                    budget.reserve(raised.key, "fixture", 128)
                with patch.object(self.engine, "review_finding", side_effect=AccountPause("paid_cap", {"id": "paid"})):
                    self.assertTrue(self.engine.step())
                self.engine.set_mayhem(chat.chat_id, False)
            with self.engine.connect() as db:
                run = self.engine.row(db, "runs", run_id)
                project = self.engine.row(db, "projects", project["id"])
                history = self.engine.account_history(db, run)
                pause = history["account_pause"]
                self.assertEqual(bool(project["mayhem_exited"]), draining)
                self.assertEqual(project["status"], "complete" if draining else "paused")
                self.assertIs(pause["checks_passed"], False)
                self.assertEqual(self.engine.reviewer_checkpoint_fallbacks(db, run, project, history), [])
                offer = self.engine.neon_checkpoint_offer(db, project, run, pause)
                self.assertIsNotNone(offer)
                self.assertEqual((offer["model"], offer["increase_cents"]), ("neon/fixture", 0))
                self.assertEqual(offer["active_cap_cents"], 2_005 if draining else 5)
                if draining:
                    self.assertEqual(budget.remaining(scope, 5), 0)
                    with patch.object(budget, "gateway_health", return_value=(True, False, False)):
                        self.assertIsNone(self.engine.neon_checkpoint_offer(db, project, run, pause))
                        with patch.object(type(budget.config.models["fixture"]), "price", return_value=21_000_000):
                            self.assertIsNone(self.engine.neon_checkpoint_offer(
                                db, project, run, pause, display_health=self.engine.accounts.neon_health,
                            ))
                with patch.object(budget, "balance_snapshot", return_value=Mock(cap_requirements=lambda spec: (10_000_000, 1))):
                    self.assertTrue(self.engine.neon_checkpoint_offer(db, project, run, pause)["waiting_for_funds"])
            with self.assertRaises(Conflict):
                self.engine.resume_account(run_id, "paid", model="stale-model", chat_id=chat.chat_id,
                                           revision=project["revision"], checkpoint_event_id=pause["event_id"])
            self.engine.resume_account(run_id, "paid", model=offer["model"], chat_id=chat.chat_id, revision=project["revision"],
                                       checkpoint_event_id=pause["event_id"])
            self.assert_state(run_id, "review")
            with patch.object(self.engine, "review_finding", return_value={"verdict": "accept"}) as review:
                self.assertTrue(self.engine.step())
            review.assert_called_once()
            continued_run, _, _, account = review.call_args.args[:4]
            self.assertEqual((account.route.id, account.route.provider, account.model), ("paid", "neon", "neon/fixture"))
            self.assertEqual(account.budget_scope, f"{project['id']}:{project['revision']}")
            expected_caps = (2_005, 5) if draining else (5, None)
            self.assertEqual((account.neon_cap_cents, account.original_neon_cap_cents), expected_caps)
            for key in ("attempt", "round", "base_sha", "candidate_sha"):
                self.assertEqual(continued_run[key], run[key])
            events = self.engine.detail(run_id)["events"]
            self.assertTrue(any(event["kind"] == "check_reproduction_started" for event in events))
            self.assertFalse(any(event["kind"] == "draft" for event in events))
            self.assertNotIn(self.engine.detail(run_id)["run"]["state"], {"publish", "ready_to_publish"})

    def test_recovered_gateway_waits_for_an_eligible_model_before_offering_to_spend(self):
        self.configure_account_pool(maximum=3_000)
        config = self.engine.accounts.neon_budget.config.model_dump()
        config["models"]["small"] = {**config["models"]["fixture"], "input_microdollars_per_million": 6_000_000}
        config["models"]["fixture"]["input_microdollars_per_million"] = 20_000_000
        self.config["send_off_model_choices"]["builder"].append({"route": "paid", "model": "neon/small"})
        self.configure()
        budget = self.engine.accounts.neon_budget = NeonBudget(self.root, config)
        chat = ChatFactory(self.engine, "conv_gateway_recovery")
        project = chat.stage({"title": "Migrate orders schema", "goal": "Preserve orders", "mode": "pr",
                              "neon_cap_cents": 1, "send_off_account_pool": ["paid", "codex"],
                              "tasks": [{**demo.TASKS[0], "title": "Migrate the orders schema"}]})
        chat.action("send", project["id"], 1)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        self.report["ordinary_usage_allowed"] = False
        with patch.object(budget, "gateway_health", return_value=(False, False, False)):
            self.engine.step()
            self.engine.step()
            with self.engine.connect() as db:
                run = self.engine.row(db, "runs", run_id)
                project = self.engine.row(db, "projects", project["id"])
                pause = self.engine.account_history(db, run)["account_pause"]
                self.assertEqual(pause["reason"], "neon_gateway")
                self.assertIsNone(self.engine.neon_checkpoint_offer(db, project, run, pause))
        def offer():
            with self.engine.connect() as db:
                return self.engine.neon_checkpoint_offer(db, project, run, pause)
        scope = f"{project['id']}:1"
        with patch.object(budget, "gateway_health", return_value=(True, False, True)), budget.lease(
                scope, "neon/small", 1, time.time() + 60) as sibling:
            self.assertEqual(offer()["increase_cents"], 0)
            _, charge, maximum = budget.reserve(sibling.key, "small", 128)
            waiting = offer()
            self.assertTrue(waiting["waiting_for_funds"])
            self.assertEqual(waiting["model"], "neon/small")
            self.assertNotIn("approved_cap_cents", waiting)
            with self.assertRaises(Conflict):
                self.engine.resume_account(run_id, "paid", model=waiting["model"], chat_id=chat.chat_id,
                                           revision=1, checkpoint_event_id=pause["event_id"])
            self.assert_state(run_id, "needs_you")
            budget.settle(scope, charge, "small", maximum, {"prompt_tokens": 1, "completion_tokens": 1},
                          lease_key=sibling.key)
            funded = offer()
            self.assertEqual((funded["model"], funded["increase_cents"]), ("neon/small", 0))
            _, charge, maximum = budget.reserve(sibling.key, "small", 128)
            budget.settle(scope, charge, "small", maximum, {"prompt_tokens": 1024, "completion_tokens": 128},
                          lease_key=sibling.key)
            grant = offer()
            self.assertEqual((grant["model"], grant["increase_cents"]), ("neon/fixture", 2_000))
            self.engine.resume_account(run_id, "paid", grant["approved_cap_cents"], previous_cap_cents=1,
                                       model=grant["model"], chat_id=chat.chat_id, revision=1,
                                       checkpoint_event_id=pause["event_id"])
            self.assert_state(run_id, "build")

    def test_two_quote_passes_share_one_snapshot_when_pending_only_fits_at_the_ceiling(self):
        self.configure_account_pool(maximum=12)
        config = self.engine.accounts.neon_budget.config.model_dump()
        spec = config["models"]["fixture"]
        config["models"]["sibling"] = {**spec, "input_microdollars_per_million": 6_000_000}
        spec.update(context_tokens=1_000_000, input_microdollars_per_million=200_000,
                    output_microdollars_per_million=1)
        config["models"]["second"] = {**spec, "input_microdollars_per_million": 115_000}
        self.config["send_off_model_choices"]["builder"].append({"route": "paid", "model": "neon/second"})
        self.configure()
        budget = self.engine.accounts.neon_budget = NeonBudget(self.root, config)
        chat = ChatFactory(self.engine, "conv_pending_ceiling")
        project = chat.stage({"title": "Migrate orders", "goal": "Preserve orders", "mode": "pr",
                              "tasks": [{**demo.TASKS[0], "title": "Migrate the orders schema"}],
                              "neon_cap_cents": 10, "send_off_account_pool": ["paid", "codex"]})
        chat.action("send", project["id"], 1)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        self.report["ordinary_usage_allowed"] = False
        with patch.object(budget, "gateway_health", return_value=(True, False, True)), self.engine.connect() as db:
            self.engine.step()
            self.engine.step()
            run = self.engine.row(db, "runs", run_id)
            project = self.engine.row(db, "projects", project["id"])
            pause = self.engine.account_history(db, run)["account_pause"]
            self.assertEqual(pause["reason"], "paid_cap")
            scope = f"{project['id']}:1"
            with budget.lease(scope, "neon/sibling", 10, time.time() + 60) as sibling:
                _, charge, maximum = budget.reserve(sibling.key, "sibling", 128)
                def offer():
                    return self.engine.neon_checkpoint_offer(db, project, run, pause)
                first = offer()
                self.assertTrue(first["waiting_for_funds"])
                self.assertTrue(first["wait_requires_increase"])
                self.assertEqual(first["model"], "neon/second")
                read = budget.balance_snapshot
                def settle_after_read(*args, **kwargs):
                    balance = read(*args, **kwargs)
                    budget.settle(scope, charge, "sibling", maximum, {"prompt_tokens": 1, "completion_tokens": 1},
                                  lease_key=sibling.key)
                    return balance
                with patch.object(budget, "balance_snapshot", side_effect=settle_after_read) as snapshot:
                    self.assertEqual(offer(), first)
                    snapshot.assert_called_once_with(scope, original_cap_cents=10)
                refreshed = offer()
                self.assertEqual((refreshed["model"], refreshed["approved_cap_cents"], refreshed["increase_cents"]),
                                 ("neon/second", 12, 2))

    def test_offline_gateway_still_allows_an_unstarted_builder_to_retry_an_included_account(self):
        self.configure_account_pool()
        budget = self.engine.accounts.neon_budget
        chat = ChatFactory(self.engine, "conv_offline_retry")
        draft = chat.stage({"title": "Migrate schema", "goal": "Preserve orders", "mode": "pr",
                            "tasks": [{**demo.TASKS[0], "title": "Migrate the orders schema"}],
                            "send_off_account_pool": ["paid", "codex"]})
        chat.action("send", draft["id"], 1)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        self.report["ordinary_usage_allowed"] = False
        with patch.object(budget, "gateway_health", return_value=(False, False, False)):
            self.engine.step()
            self.engine.step()
            self.report["ordinary_usage_allowed"] = True
            with self.engine.connect(True) as db:
                run = self.engine.row(db, "runs", run_id)
                project = self.engine.row(db, "projects", draft["id"])
                pause = self.engine.account_history(db, run)["account_pause"]
                self.assertEqual(pause["reason"], "neon_gateway")
                self.assertTrue(self.engine.can_retry_undispatched_builder(db, project, run, pause))
                self.assertIsNone(run["session_url"])
                self.assertIsNone(run["candidate_sha"])
                db.execute("SAVEPOINT pinned")
                self.engine.event(db, run_id, "account_route", "Builder route pinned before admission",
                                  attempt=run["attempt"], round=run["round"], role="builder", stage="build",
                                  route_id="paid", model="neon/fixture", base_sha=run["base_sha"], candidate_sha=None)
                self.assertFalse(self.engine.can_retry_undispatched_builder(db, project, run, pause))
                db.execute("ROLLBACK TO pinned")
                db.execute("RELEASE pinned")
            self.engine.resume_account(run_id, chat_id=chat.chat_id)
            self.assert_state(run_id, "build")
            self.engine.step()
            self.assertEqual([e["data"]["route_id"] for e in self.engine.detail(run_id)["events"]
                              if e["kind"] == "account_route"], ["codex"])

    def test_grant_stays_on_the_same_checkpoint_if_a_sibling_spends_before_resume(self):
        self.check_racing_grant(spend_after_read=2)

    def test_grant_survives_a_sibling_reservation_before_final_validation_at_ceiling(self):
        self.check_racing_grant(spend_after_read=1)

    def check_racing_grant(self, spend_after_read):
        self.configure_account_pool(maximum=2_001)
        config = self.engine.accounts.neon_budget.config.model_dump()
        config["models"]["small"] = {**config["models"]["fixture"], "input_microdollars_per_million": 6_000_000}
        config["models"]["fixture"].update(context_tokens=1_000_000, input_microdollars_per_million=20_005_000,
                                           output_microdollars_per_million=1)
        budget = self.engine.accounts.neon_budget = NeonBudget(self.root, config)
        chat = ChatFactory(self.engine, "conv_grant_race")
        plan = {"title": "Fix totals", "goal": "Correct totals", "mode": "pr", "neon_cap_cents": 1,
                "send_off_account_pool": ["paid", "codex"],
                "send_off_models": {"builder": {"route": "paid", "model": "neon/fixture"}}}
        project = chat.stage(plan)
        chat.action("send", project["id"], 1)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        self.engine.step()
        self.engine.step()
        with self.engine.connect() as db:
            run = self.engine.row(db, "runs", run_id)
            pause = self.engine.account_history(db, run)["account_pause"]
        self.assertEqual(pause["reason"], "paid_cap")
        scope = f"{project['id']}:1"
        lookup = self.engine.neon_checkpoint_offer
        readings = []
        with patch.object(budget, "gateway_health", return_value=(True, False, True)), budget.lease(
                scope, "neon/small", 1, time.time() + 60) as sibling:
            def spend_after_final_quote(*args):
                offer = lookup(*args)
                readings.append(offer)
                if len(readings) == spend_after_read:
                    budget.reserve(sibling.key, "small", 128)
                return offer
            request = {"route_id": "paid", "model": "neon/fixture", "chat_id": chat.chat_id,
                       "revision": 1, "checkpoint_event_id": pause["event_id"]}
            with patch.object(self.engine, "neon_checkpoint_offer", side_effect=spend_after_final_quote):
                self.engine.resume_account(run_id, **request, previous_cap_cents=1, approved_cap_cents=2_001)
            self.assert_state(run_id, "needs_you")
            with self.engine.connect() as db:
                saved = self.engine.row(db, "projects", project["id"])
                self.assertEqual(self.engine.effective_neon_cap(db, saved), 2_001)
                self.assertEqual(self.engine.account_history(db, run)["account_pause"], pause)
                waiting = self.engine.neon_checkpoint_offer(db, saved, run, pause)
                self.assertTrue(waiting["waiting_for_funds"])
                self.assertNotIn("approved_cap_cents", waiting)
                self.assertEqual(waiting["active_cap_cents"], 2_001)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='account_budget_grant'",
                                            (run_id,)).fetchone()[0], 1)
                self.assertNotIn("account_resume", self.engine.account_history(db, run))
            with self.assertRaises(Conflict):
                self.engine.resume_account(run_id, **request, previous_cap_cents=1, approved_cap_cents=2_001)
            budget.settle(scope, 6272, "small", 128, {"prompt_tokens": 1, "completion_tokens": 1}, lease_key=sibling.key)
            self.engine.resume_account(run_id, **request)
            self.assert_state(run_id, "build")

    def test_unqualified_resume_retries_the_unstarted_smart_builder(self):
        self.configure_account_pool(maximum=2_001)
        budget = self.engine.accounts.neon_budget
        chat = ChatFactory(self.engine, "conv_prebind_builder")
        draft = chat.stage({"title": "Migrate the orders schema", "goal": "Migrate the schema", "mode": "auto",
                            "tasks": [{**task, "title": "Migrate the orders schema"} for task in demo.TASKS[:2]],
                            "neon_cap_cents": 1, "send_off_account_pool": ["codex", "paid"]})
        chat.action("send", draft["id"], 1)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        scope = f"{draft['id']}:1"
        with budget.lease(scope, "neon/fixture", 1, time.time() + 60) as lease:
            while budget.affords(scope, "neon/fixture", 1):
                _, charge, maximum = budget.reserve(lease.key, "fixture", 128)
                budget.settle(scope, charge, "fixture", maximum, None, lease_key=lease.key)
        self.report["ordinary_usage_allowed"] = False
        self.engine.step()
        self.engine.step()
        self.assert_state(run_id, "needs_you")
        # The other builder was already preparing when this one paused the queue.
        with self.engine.connect(True) as db:
            owner = self.engine.row(db, "runs", run_id)
            sibling_id = db.execute("SELECT id FROM runs WHERE project_id=? AND id!=?",
                                    (draft["id"], run_id)).fetchone()[0]
            db.execute("UPDATE runs SET state='build',base_sha=? WHERE id=?", (owner["base_sha"], sibling_id))
            sibling = self.engine.row(db, "runs", sibling_id)
        self.engine.pause_account(sibling, AccountPause("paid_cap", {"id": "paid"}))
        run_id = sibling_id
        self.report["ordinary_usage_allowed"] = True
        with self.engine.connect(True) as db:
            run = self.engine.row(db, "runs", run_id)
            project = self.engine.row(db, "projects", draft["id"])
            pause = self.engine.account_history(db, run)["account_pause"]
            self.assertEqual(project["account_pause_owner"], owner["id"])
            self.assertFalse(pause["project_paused"])
            self.assertTrue(self.engine.can_retry_undispatched_builder(db, project, run, pause))
            db.execute("SAVEPOINT retained")
            self.engine.event(db, run_id, "account_route", "Earlier admission", attempt=run["attempt"], role="builder")
            self.assertFalse(self.engine.can_retry_undispatched_builder(db, project, run, pause))
            db.execute("ROLLBACK TO retained")
        with patch.object(budget, "gateway_health", return_value=(False, False, False)) as health:
            checkpoint = chat.control_run(draft["id"], run_id, 0)["account_pause"]
            health.assert_called_once_with()
            self.assertEqual(checkpoint["action"], "restore_neon_gateway")
            self.assertTrue(checkpoint["retry_approved_pool"])
        checkpoint = chat.control_run(draft["id"], run_id, 0)["account_pause"]
        self.assertEqual(checkpoint["action"], "restore_neon_gateway")
        self.assertTrue(checkpoint["retry_approved_pool"])
        self.assertNotIn("neon_extension", checkpoint)
        with self.engine.connect(True) as db:
            self.engine.event(db, owner["id"], "account_budget_grant", "Saved shared increase",
                              route_id="paid", model="neon/fixture", role="builder", attempt=owner["attempt"],
                              round=owner["round"], budget_revision=1, routing_sha256=project["routing"]["sha256"],
                              previous_cap_cents=1, approved_cap_cents=2_001)
        checkpoint = chat.control_run(draft["id"], run_id, 0)["account_pause"]
        self.assertEqual(checkpoint["action"], "restore_neon_gateway")
        self.assertTrue(checkpoint["retry_approved_pool"])
        chat.action("account_resume", draft["id"], run_id=run_id, route_id=None, approved_cap_cents=None)
        self.assert_state(run_id, "build")
        self.assertEqual(chat.project(draft["id"])["status"], "active")
        self.engine.step()
        self.assertEqual([e["data"]["route_id"] for e in self.engine.detail(run_id)["events"]
                          if e["kind"] == "account_route"], ["codex"])

    def test_checkpoint_extension_preserves_revision_and_reservations_across_siblings(self):
        self.configure_account_pool(maximum=6_001)
        owner = "conv_budget_owner"
        chat = ChatFactory(self.engine, owner)
        choice = {"route": "paid", "model": "neon/fixture"}
        project = chat.stage({
            "title": "Fix totals", "goal": "Preserve valid totals", "mode": "auto",
            "send_off_account_pool": ["codex", "paid"], "neon_cap_cents": 1,
            "send_off_models": {"builder": choice}, "tasks": demo.TASKS[:2],
        })
        chat.action("send", project["id"], 1)
        project = chat.project(project["id"])
        original = deepcopy(project["routing"])
        scope = f"{project['id']}:1"
        budget = self.engine.accounts.neon_budget
        capability = patch.object(budget, "gateway_health", return_value=(True, False, True))
        capability.start()
        self.addCleanup(capability.stop)
        with budget.lease(scope, choice["model"], 1, time.time() + 90) as old_lease:
            while budget.affords(scope, choice["model"], 1):
                _, charge, maximum = budget.reserve(old_lease.key, "fixture", 128)
                budget.settle(scope, charge, "fixture", maximum, {"prompt_tokens": 1024, "completion_tokens": 128},
                              lease_key=old_lease.key)
            remaining = budget.remaining(scope, 1)
            with self.engine.connect(True) as db:
                db.execute("UPDATE runs SET state='build',base_sha=? WHERE project_id=?",
                           (git(self.engine.repo, "rev-parse", "HEAD"), project["id"]))
                runs = [self.engine.row(db, "runs", item[0]) for item in db.execute(
                    "SELECT id FROM runs WHERE project_id=? ORDER BY id", (project["id"],))]
            self.assertEqual(len(runs), 2)
            route = self.engine.accounts.routes["paid"]
            for run in runs:
                self.engine.pause_account(run, AccountPause("paid_cap", self.engine.accounts.snapshot(route)))
            with self.engine.connect() as db:
                checkpoints = {r["id"]: self.engine.account_history(db, r)["account_pause"]["event_id"] for r in runs}

            with patch.object(budget, "gateway_health", return_value=(True, False, True)) as health:
                state = chat.state()
                health.assert_called_once_with()
                self.assertEqual([task["run"]["account_pause"]["action"] for task in state["projects"][0]["tasks"]],
                                 ["approve_neon_extension", "approve_neon_extension"])
                self.assertEqual(next(route for route in state["accounts"]["accounts"] if route["id"] == "paid")["status"],
                                 "connected")
                health.reset_mock()
                chat.control_status()
                health.assert_called_once_with()

            with patch.object(budget, "gateway_health", return_value=(True, False, False)) as health:
                state = chat.state()
                health.assert_called_once_with()
                self.assertEqual(state["projects"][0]["neon_effective_cap_cents"], 1)
                for task in state["projects"][0]["tasks"]:
                    checkpoint = task["run"]["account_pause"]
                    self.assertEqual(checkpoint["action"], "restore_neon_gateway")
                    self.assertNotIn("neon_extension", checkpoint)
                with patch.object(type(budget.config.models["fixture"]), "price", return_value=100_000_000):
                    checkpoint = chat.control_run(project["id"], runs[0]["id"], 0)["account_pause"]
                    self.assertEqual(checkpoint["action"], "approve_new_plan")

            with self.engine.connect() as db:
                paused_project = self.engine.row(db, "projects", project["id"])
                paused_run = self.engine.row(db, "runs", runs[0]["id"])
                pause = self.engine.account_history(db, paused_run)["account_pause"]
                self.assertFalse(self.engine.can_extend_neon_cap(db, {**paused_project, "mode": "mayhem"}, paused_run, pause))
            with self.engine.connect(True) as db:
                db.execute("UPDATE projects SET account_pause_owner=NULL WHERE id=?", (project["id"],))
                legacy = self.engine.row(db, "projects", project["id"])
                self.engine.resume_checkpoint_project(db, paused_run, legacy, pause, allow_paid_sibling=True)
                self.assertEqual(self.engine.row(db, "projects", project["id"])["status"], "paused")
                db.execute("UPDATE projects SET account_pause_owner=? WHERE id=?", (runs[0]["id"], project["id"]))
            with self.engine.connect(True) as db:
                model = budget.config.models["fixture"]
                with patch.object(type(model), "price", return_value=25_000_000):
                    expensive = self.engine.neon_checkpoint_offer(db, paused_project, paused_run, pause)
                    self.assertEqual(expensive["approved_cap_cents"], 2_501)
                with patch.object(type(model), "price", return_value=100_000_000):
                    self.assertIsNone(self.engine.neon_checkpoint_offer(db, paused_project, paused_run, pause))
                db.execute("SAVEPOINT missing_workspace")
                db.execute("UPDATE events SET data=json_set(data,'$.workspace_sha',?) WHERE idx=?",
                           ("a" * 40, pause["event_id"]))
                missing_workspace = self.engine.account_history(db, paused_run)["account_pause"]
                self.assertIsNone(self.engine.neon_checkpoint_offer(db, paused_project, paused_run, missing_workspace))
                db.execute("ROLLBACK TO missing_workspace")
                db.execute("RELEASE missing_workspace")
            self.engine.set_mayhem(owner, True)
            with self.engine.connect() as db:
                mayhem_project = {**paused_project, "mode": "mayhem"}
                self.assertTrue(self.engine.can_extend_neon_cap(db, mayhem_project, paused_run, pause))
                self.assertFalse(self.engine.can_extend_neon_cap(db, {**mayhem_project, "mayhem_exited": 1}, paused_run, pause))
            self.engine.project_action(project["id"], "resume")
            self.engine.project_action(project["id"], "pause")
            with self.engine.connect(True) as db:
                manually_paused = self.engine.row(db, "projects", project["id"])
                for run in runs:
                    checkpoint = self.engine.account_history(db, run)["account_pause"]
                    self.engine.resume_checkpoint_project(db, run, manually_paused, checkpoint, allow_paid_sibling=True)
                self.assertEqual(self.engine.row(db, "projects", project["id"])["status"], "paused")
            self.engine.project_action(project["id"], "resume")

            # A later account-triggered pause again owns the project, even if the
            # other sibling wins the single increase.
            with self.engine.connect(True) as db:
                db.execute("UPDATE runs SET state='build' WHERE id=?", (runs[0]["id"],))
            self.engine.pause_account(runs[0], AccountPause("paid_cap", self.engine.accounts.snapshot(route)))
            with self.engine.connect() as db:
                checkpoints[runs[0]["id"]] = self.engine.account_history(db, runs[0])["account_pause"]["event_id"]

            def approve(run, **overrides):
                args = {"model": choice["model"], "policy_scope": "native:owner", "previous_cap_cents": 1, "route_id": "paid", "approved_cap_cents": 2_001, "chat_id": owner,
                        "revision": 1, "checkpoint_event_id": checkpoints[run["id"]]}
                return self.engine.resume_account(run["id"], **{**args, **overrides})

            with self.engine.connect(True) as db:
                db.execute("UPDATE projects SET policy_scope=? WHERE id=?", ("native:owner", project["id"]))
            lookup = self.engine.neon_checkpoint_offer
            def move_scope(*args):
                offer = lookup(*args)
                with self.engine.connect(True) as writer:
                    writer.execute("UPDATE projects SET policy_scope=? WHERE id=?", ("native:moved", project["id"]))
                return offer
            with patch.object(self.engine, "neon_checkpoint_offer", side_effect=move_scope), self.assertRaises(Conflict):
                approve(runs[0])
            with self.engine.connect(True) as db:
                db.execute("UPDATE projects SET policy_scope=? WHERE id=?", ("native:owner", project["id"]))
            with patch.object(budget, "gateway_health", return_value=(True, False, False)):
                with self.assertRaises(Conflict):
                    approve(runs[0])
            with patch.object(self.engine, "approval_context_changed", side_effect=[False, True]):
                with self.assertRaises(Conflict):
                    approve(runs[0])
            with self.engine.connect() as db:
                self.assertEqual(self.engine.effective_neon_cap(db, project), 1)
            for changes in ({"model": None}, {"model": "neon/wrong"}, {"policy_scope": "native:moved"},
                            {"previous_cap_cents": 5}, {"chat_id": "conv_other"}, {"route_id": "codex"}, {"revision": 2},
                            {"approved_cap_cents": 1}, {"approved_cap_cents": 2_002},
                            {"checkpoint_event_id": checkpoints[runs[1]["id"]]}):
                with self.subTest(changes=changes), self.assertRaises(Conflict):
                    approve(runs[0], **changes)
            with self.engine.connect(True) as db:
                db.execute("UPDATE runs SET worker_fence='unconfirmed' WHERE id=?", (runs[1]["id"],))
            with self.assertRaises(Conflict):
                approve(runs[0])
            with self.engine.connect(True) as db:
                db.execute("UPDATE runs SET worker_fence=NULL WHERE id=?", (runs[1]["id"],))

            gate = Barrier(2)
            def race(run):
                gate.wait(5)
                try:
                    approve(run)
                    return run
                except Conflict:
                    return None
            with ThreadPoolExecutor(2) as pool:
                winners = [run for run in pool.map(race, runs) if run]
            winner, = winners
            with self.assertRaises(Conflict):
                approve(winner)
            with self.engine.connect() as db:
                saved = self.engine.row(db, "projects", project["id"])
                self.assertEqual(saved["routing"], original)
                self.assertEqual(saved["status"], "active")
                self.assertEqual(self.engine.effective_neon_cap(db, saved), 2_001)
                current = self.engine.row(db, "runs", winner["id"])
                self.assertEqual(current["state"], "build")
                for key in ("attempt", "round", "base_sha", "candidate_sha", "repair_round"):
                    self.assertEqual(current[key], winner[key])
                grant, = db.execute("""SELECT events.run_id,events.data FROM events JOIN runs ON runs.id=events.run_id
                    WHERE runs.project_id=? AND events.kind='account_budget_grant'""", (project["id"],)).fetchall()
                self.assertEqual(grant["run_id"], winner["id"])
                receipt = json.loads(grant["data"])
                self.assertEqual((receipt["budget_revision"], receipt["checkpoint_event_id"]),
                                 (saved["approved_revision"], checkpoints[winner["id"]]))
                self.assertEqual((receipt["previous_cap_cents"], receipt["approved_cap_cents"]), (1, 2_001))
                self.assertEqual((receipt["routing_sha256"], receipt["model"]), (original["sha256"], choice["model"]))
            sibling, = [r for r in runs if r != winner]
            with self.engine.connect() as db:
                other = self.engine.row(db, "runs", sibling["id"])
                other_pause = self.engine.account_history(db, other)["account_pause"]
                funded = self.engine.neon_checkpoint_offer(db, saved, other, other_pause)
                self.assertEqual((funded["increase_cents"], funded["approved_cap_cents"]), (0, 2_001))
            with patch.object(budget, "gateway_health", return_value=(True, False, False)) as health:
                checkpoint = chat.control_run(project["id"], sibling["id"], 0)["account_pause"]
                health.assert_called_once_with()
                self.assertEqual(checkpoint["action"], "restore_neon_gateway")
                self.assertNotIn("neon_resume", checkpoint)
                self.assertNotIn("neon_extension", checkpoint)
                with self.assertRaises(Conflict):
                    self.engine.resume_account(sibling["id"], "paid", model=funded["model"], policy_scope="native:owner",
                                               chat_id=owner, revision=1, checkpoint_event_id=other_pause["event_id"])
                with patch.object(type(budget.config.models["fixture"]), "price", return_value=100_000_000):
                    self.assertEqual(chat.control_run(project["id"], sibling["id"], 0)["account_pause"]["action"],
                                     "approve_new_plan")
            price_without_hold = budget.remaining(scope, 2_001)
            with budget.lease(scope, funded["model"], 2_001, time.time() + 30, original_cap_cents=1) as in_flight:
                _, charge, maximum = budget.reserve(in_flight.key, "fixture", 128)
                with (patch.object(budget, "gateway_health", return_value=(True, False, False)),
                      patch.object(type(budget.config.models["fixture"]), "price", return_value=price_without_hold)):
                    checkpoint = chat.control_run(project["id"], sibling["id"], 0)["account_pause"]
                    self.assertEqual(checkpoint["action"], "restore_neon_gateway")
                    self.assertNotIn("neon_resume", checkpoint)
                    self.assertNotIn("neon_extension", checkpoint)
                budget.settle(scope, charge, "fixture", maximum, {"prompt_tokens": 1, "completion_tokens": 1},
                              lease_key=in_flight.key)
            remaining -= budget.config.models["fixture"].price(1, 1)
            self.assertEqual(budget.remaining(scope, 1), remaining)
            self.engine.resume_account(other["id"], "paid", model=funded["model"], policy_scope="native:owner", chat_id=owner, revision=1,
                                       checkpoint_event_id=other_pause["event_id"])
            with self.engine.connect() as db:
                self.assertTrue(self.engine.account_history(db, other)["account_resume"]["funded_checkpoint"])
                self.assertEqual(self.engine.effective_neon_cap(db, saved), 2_001)
            account = self.engine.account_binding(current)
            self.assertEqual(account.budget_scope, scope)
            self.assertEqual((account.neon_cap_cents, account.original_neon_cap_cents), (2_001, 1))
            self.assertEqual(budget.remaining(scope, 2_001), remaining + 2_000 * 10_000)
            with self.assertRaisesRegex(ValueError, "cannot cover"):
                budget.reserve(old_lease.key, "fixture", 128)
            with budget.lease(scope, account.model, account.neon_cap_cents, time.time() + 30,
                              **OmnigentRunner.neon_grant(account)) as approved:
                budget.reserve(approved.key, "fixture", 128)
            self.assertLess(budget.remaining(scope, 2_001), remaining + 2_000 * 10_000)

    def test_adding_workload_policy_keeps_the_legacy_approved_account_receipt(self):
        chat = ChatFactory(self.engine, "conv_original_receipt")
        project = chat.stage({"title": "Fix totals", "goal": "Preserve valid totals", "mode": "pr",
                              "model_accounts": ["codex"]})
        saved, = chat.state()["projects"]
        chat.action("queue", project["id"], 1)
        self.configure_account_pool()
        self.assertTrue(self.engine.routing_is_current(chat.project(project["id"])))
        chat.action("send", project["id"], 1)
        run, active, *_ = self.engine.next_run()
        self.assertEqual(active["routing"], saved["routing"])
        self.assertEqual(self.engine.account_binding(run).route.id, saved["routing"]["roles"]["builder"]["route"])

    def test_helper_routes_one_read_only_lookup_then_returns_to_the_same_build(self):
        self.config["send_off_helpers"] = {"inspect": {"route": "codex", "model": "fast-inspector"},
                                          "verify": {"route": "codex", "model": "independent-review"}}
        self.configure()
        chat = ChatFactory(self.engine, "conv_helper")
        project = chat.stage({"title": "Fix totals", "goal": "Preserve order totals", "mode": "pr",
                              "send_off_account_pool": ["codex"]})
        chat.action("send", project["id"], project["revision"])
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        self.assertTrue(self.engine.step())
        with self.engine.connect() as db:
            run = self.engine.row(db, "runs", run_id)
            project = self.engine.row(db, "projects", run["project_id"])
        task = project["tasks"][0]
        def requested(work, *_args, **_kwargs):
            (work / "retained.txt").write_text("builder progress")
            return {"reply": {"helper": {"kind": "verify", "question": "Which check covers empty orders?"}}}

        def child(work, prompt, _cancel, account, role, **_kwargs):
            self.assertEqual((account.model, role), ("independent-review", "helper"))
            workspace_sha = git(work, "rev-parse", "HEAD")
            self.assertNotEqual(workspace_sha, run["base_sha"])
            self.assertIn(f'"workspace_sha": "{workspace_sha}"', prompt)
            self.assertEqual((work / "retained.txt").read_text(), "builder progress")
            return {"findings": "Run the existing empty orders check."}, None

        def finish(work, _task, prompt, *_args, **_kwargs):
            self.assertIn(f'"base_sha": "{run["base_sha"]}"', prompt)
            self.assertIn(f'"workspace_sha": "{git(work, "rev-parse", "HEAD")}"', prompt)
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

    def test_managed_review_handoff_pins_builder_and_reviewer_after_restart(self):
        run_id = self.send()
        with patch.object(Controller, "keeps_worker_context", return_value=True):
            for _ in range(4):
                self.assertTrue(self.engine.step())
            self.assert_state(run_id, "build")
            self.engine = Controller(self.root)
            self.configure()
            for _ in range(3):
                self.assertTrue(self.engine.step())
        detail = self.engine.detail(run_id)
        self.assertEqual([event["data"]["model"] for event in detail["events"] if event["kind"] == "account_route"],
                         ["fixture-builder", "fixture-reviewer", "fixture-builder", "fixture-reviewer"])
        self.assertTrue(any("returned the candidate for one approved repair round" in event["message"]
                            for event in detail["events"]))

    def test_split_context_leaves_approved_pi_builder_repair_route_intact(self):
        self.configure_account_pool()
        chat = ChatFactory(self.engine, "conv_neon_continuity")
        chat.stage({"title": "Migrate the order schema", "goal": "Protect totals", "mode": "pr",
                    "send_off_account_pool": ["paid", "codex"], "neon_cap_cents": 5,
                    "tasks": [{"key": "totals", "title": "Migrate the order schema",
                               "description": "Preserve empty order totals.", "depends": []}]})
        project, = chat.state()["projects"]
        chat.action("send", project["id"], 1)
        run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
        with patch.object(Controller, "keeps_worker_context", return_value=True):
            for _ in range(5):
                self.assertTrue(self.engine.step())
        routes = [(event["data"]["role"], event["data"]["route_id"], event["data"]["model"])
                  for event in self.engine.detail(run_id)["events"] if event["kind"] == "account_route"]
        self.assertEqual(routes, [("builder", "paid", "neon/fixture"), ("reviewer", "codex", "fixture-reviewer"),
                                  ("repair", "codex", "fixture-repair")])

    def test_chat_receipt_keeps_the_worker_model_after_newer_events(self):
        run_id = self.send()
        with self.engine.connect(True) as db:
            self.engine.event(db, run_id, "session", "Worker started", url="/c/worker-one",
                              role="builder", model="fixture-builder", round=0, attempt=1)
            self.engine.event(db, run_id, "session", "Reviewer started", url="/c/worker-two",
                              role="reviewer", model="fixture-reviewer", round=0, attempt=1)
            for _ in range(9):
                self.engine.event(db, run_id, "note", "Later activity")
        project, = ChatFactory(self.engine, "conv_test").state()["projects"]
        events = project["tasks"][0]["run"]["events"]
        self.assertEqual([event["data"] for event in events if event["kind"] == "session"], [
            {"role": "builder", "url": "/c/worker-one", "model": "fixture-builder", "round": 0, "attempt": 1},
            {"role": "reviewer", "url": "/c/worker-two", "model": "fixture-reviewer", "round": 0, "attempt": 1},
        ])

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

    def test_selected_model_account_pins_only_the_execution_roles(self):
        alternate = deepcopy(self.config["routes"][0])
        alternate.update(id="codex-alt", label="Second subscription", agent_id="alternate-agent",
                         workspace_id="alternate-workspace", user_id="alternate-user")
        alternate["codex_broker"].update(credential_directory="/private/fake-alternate",
                                          network="factory-alternate", egress_proxy="http://10.213.78.2:3128")
        self.config["routes"].append(alternate)
        self.configure()
        chat = ChatFactory(self.engine, "conv_orbit")
        plan = {"title": "Totals", "goal": "Fix missing orders", "mode": "pr", "model_account": "codex-alt"}
        project = chat.stage(plan)
        draft = chat.state()["projects"][0]
        self.assertEqual(draft["routing"]["roles"]["planner"]["route"], "codex")
        self.assertEqual({draft["routing"]["roles"][role]["route"] for role in ("builder", "reviewer", "repair")},
                         {"codex-alt"})
        self.assertEqual(draft["model_account"], "codex-alt")
        with self.assertRaisesRegex(ValueError, "included Codex"):
            chat.stage({**plan, "model_account": "paid"}, project["id"], 1)
        chat.action("send", project["id"], 1)
        with self.engine.connect() as db:
            run_id = chat.state()["projects"][0]["tasks"][0]["run"]["id"]
            run = self.engine.row(db, "runs", run_id)
        self.assertEqual(self.engine.account_binding(run).route.id, "codex-alt")

    def test_model_pool_persists_pins_when_releasing_queued_work(self):
        self.add_alternate_profile()
        backup = deepcopy(self.config["routes"][0])
        backup.update(id="backup", workspace_id="backup-workspace", user_id="backup-user")
        backup["codex_broker"]["credential_directory"] = "/private/fake-backup"
        self.config["routes"].append(backup)
        self.configure()
        chat = ChatFactory(self.engine, "conv_pool")
        plan = {"title": "Totals", "goal": "Fix missing orders", "mode": "pr",
                "model_accounts": ["alternate", "backup"]}
        with self.assertRaisesRegex(ValueError, "distinct"):
            chat.stage({**plan, "model_accounts": ["alternate", "alternate"]})
        with self.assertRaisesRegex(ValueError, "included Codex"):
            chat.stage({**plan, "model_accounts": ["paid"]})
        with self.assertRaisesRegex(ValueError, "or a pool"):
            chat.stage({**plan, "model_account": "codex"})
        project_id = chat.stage(plan)["id"]
        chat.action("queue", project_id, 1)
        project = chat.state()["projects"][0]
        self.assertEqual(project["model_accounts"], ["alternate", "backup"])
        roles = project["routing"]["roles"]
        self.assertEqual(roles["builder"]["route"], "alternate")
        self.assertEqual(roles["reviewer"]["route"], "backup")
        self.assertEqual(roles["planner"]["route"], "codex")

        self.config["routes"][-1]["user_id"] = "switched-backup-user"
        self.configure()
        with self.assertRaisesRegex(Conflict, "new plan revision"):
            chat.action("send", project_id, 1)
        self.assertTrue(self.engine.step())
        self.assertIsNone(self.engine.next_run())
        blocked = chat.state()["projects"][0]
        self.assertEqual(blocked["status"], "queue_blocked")
        self.assertIn("Routing or skills changed", blocked["queue_error"])
        self.assertFalse(self.engine.step())
        self.config["routes"][-1]["user_id"] = "backup-user"
        self.configure()
        with ThreadPoolExecutor(max_workers=2) as requests:
            actions = [requests.submit(chat.action, "send", project_id, 1) for _ in range(2)]
            for action in actions:
                action.result()
        run, released, *_ = self.engine.next_run()
        self.assertEqual(released["routing"], project["routing"])
        self.assertIsNone(released["queue_error"])
        with self.engine.connect() as db:
            count = db.execute("SELECT COUNT(*) FROM runs WHERE project_id=?", (project_id,)).fetchone()[0]
        self.assertEqual(count, 1)
        self.engine.parallel_builds = True
        self.assertEqual(self.engine.parallel_builder_route(run, released).id, "alternate")
        self.assertEqual(self.engine.account_binding(run).route.id, "alternate")

    def test_orbit_agent_edit_preserves_the_selected_model_accounts(self):
        self.add_alternate_profile()
        with patch.dict("os.environ", {"FACTORY_PASSWORD": ""}):
            app = make_app(self.root / "api", config={}, worker=False)
        with TestClient(app) as client:
            app.state.service.accounts = self.engine.accounts
            path = "/api/factory-chat/conv_model_pool"
            plan = {"title": "Totals", "goal": "Fix missing totals", "tasks": [demo.TASKS[0]]}
            response = client.post(path, json={"action": "stage", "plan": {
                **plan, "mode": "pr", "model_accounts": ["alternate", "codex"],
            }})
            self.assertEqual(response.status_code, 200, response.text)
            draft = response.json()["projects"][0]
            revision = {"project_id": draft["id"], "revision": 1}
            edited = client.post(f"{path}/orbit-draft", json={
                **revision, "plan": {**plan, "title": "Keep valid totals"},
            })
            self.assertEqual(edited.status_code, 200, edited.text)
            staged = client.post(path, json={"action": "state"}).json()["projects"][0]
            self.assertEqual(staged["model_accounts"], ["alternate", "codex"])
            self.assertEqual(staged["routing"], draft["routing"])
            revision["revision"] = 2
            self.assertEqual(client.post(path, json={"action": "queue", **revision}).status_code, 200)
            self.assertEqual(client.post(f"{path}/orbit-draft", json={**revision, "plan": plan}).status_code, 409)

    def test_orbit_drafts_keep_independent_revisions_and_retry_ids(self):
        chat = ChatFactory(self.engine, "conv_many_drafts")
        plan = Project(title="Totals", goal="Fix missing totals", mode="pr", tasks=[demo.TASKS[0]]).model_dump()
        with ThreadPoolExecutor(max_workers=4) as requests:
            same = [requests.submit(chat.stage, plan, request_id="a" * 16) for _ in range(2)]
            independent = [requests.submit(chat.stage, {**plan, "title": f"Totals {index}"},
                                           request_id=f"{index + 1:016x}") for index in range(11)]
            first, repeated = (request.result() for request in same)
            others = [request.result() for request in independent]
        self.assertEqual(first, repeated)
        self.assertEqual(len(chat.editable_drafts()), 12)
        second = others[0]
        with ThreadPoolExecutor(max_workers=3) as requests:
            changes = [
                requests.submit(chat.stage, {**plan, "goal": goal}, draft["id"], 1)
                for draft, goal in ((first, "Cover zero totals"), (first, "Cover empty totals"),
                                    (second, "Cover positive totals"))
            ]
            self.assertEqual(changes[2].result()["revision"], 2)
            conflicts = 0
            for change in changes[:2]:
                try:
                    self.assertEqual(change.result()["revision"], 2)
                except Conflict:
                    conflicts += 1
        self.assertEqual(conflicts, 1)
        self.assertEqual(chat.editable_drafts(first["id"])[0]["revision"], 2)
        self.assertEqual(chat.editable_drafts(second["id"])[0]["goal"], "Cover positive totals")
        self.assertEqual(chat.editable_drafts(others[1]["id"])[0]["revision"], 1)

    def test_delete_draft_is_chat_scoped_and_cannot_be_recreated_by_a_stage_retry(self):
        root = self.root / "delete-draft"
        with patch.dict("os.environ", {"FACTORY_PASSWORD": ""}):
            app = make_app(root, config={}, worker=False)
        chat_path = "/api/factory-chat/conv_delete_draft"
        plan = {"title": "Totals", "goal": "Fix missing totals", "mode": "pr"}
        stage = {"action": "stage", "plan": plan, "request_id": "a" * 16}
        with TestClient(app) as client:
            draft = client.post(chat_path, json=stage).json()["draft_receipt"]
            second = client.post(chat_path, json={**stage, "request_id": "b" * 16}).json()["draft_receipt"]
            project_id = draft["id"]
            target = {"project_id": project_id, "revision": 1}
            deletion = {"action": "delete_draft", **target}
            updated = client.post(chat_path, json={"action": "stage", "plan": {**plan, "goal": "Check totals"}, **target})
            self.assertEqual(updated.json()["draft_receipt"]["revision"], 2)
            self.assertEqual(client.post(chat_path, json=deletion).status_code, 409)
            self.assertEqual(client.post("/api/factory-chat/conv_other", json={**deletion, "revision": 2}).status_code, 404)
            self.assertEqual(client.post(f"{chat_path}/orbit-draft", json=deletion).status_code, 422)
            ref = f"refs/factory/plans/{project_id}/"
            self.assertEqual(len(git(app.state.service.repo, "for-each-ref", ref).splitlines()), 2)

            removed = client.post(chat_path, json={**deletion, "revision": 2})
            self.assertEqual(removed.status_code, 200, removed.text)
            self.assertEqual([project["id"] for project in removed.json()["projects"]], [second["id"]])
            self.assertEqual(git(app.state.service.repo, "for-each-ref", ref), "")
            self.assertTrue(git(app.state.service.repo, "for-each-ref", f"refs/factory/plans/{second['id']}/"))
            with app.state.service.connect() as db:
                self.assertIsNone(db.execute("SELECT id FROM projects WHERE id=?", (project_id,)).fetchone())
                request, = db.execute("SELECT source_session,request_id FROM deleted_draft_requests")
                self.assertEqual(tuple(request), ("conv_delete_draft", stage["request_id"]))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(client.post(chat_path, json=stage).status_code, 409)
            self.assertEqual(client.post(chat_path, json={**deletion, "revision": 2}).status_code, 404)

        with TestClient(app) as client:
            self.assertEqual(client.post(chat_path, json=stage).status_code, 409)
            replacement = client.post(chat_path, json={**stage, "request_id": "c" * 16})
            self.assertEqual(replacement.status_code, 200, replacement.text)
            self.assertNotEqual(replacement.json()["draft_receipt"]["id"], project_id)

    def test_delete_draft_preserves_queued_running_review_and_plan_only_approvals(self):
        self.engine.accounts = AccountRoutes()
        chat = ChatFactory(self.engine, "conv_protected_drafts")
        plan = {"title": "Totals", "goal": "Fix missing totals", "mode": "pr"}
        project = chat.stage(plan)["id"]
        chat.action("queue", project, 1)
        with self.assertRaisesRegex(Conflict, "Only unsent"):
            chat.action("delete_draft", project, 1)
        chat.action("send", project, 1)
        self.assertTrue(self.engine.step())
        with self.assertRaisesRegex(Conflict, "Only unsent"):
            chat.action("delete_draft", project, 1)
        for _ in range(20):
            if not self.engine.step():
                break
        published, = chat.state()["projects"]
        self.assertEqual(published["tasks"][0]["run"]["state"], "draft")
        with self.assertRaisesRegex(Conflict, "Only unsent"):
            chat.action("delete_draft", project, 1)
        approved_plan = chat.stage({**plan, "mode": "plan"})["id"]
        chat.action("send", approved_plan, 1)
        self.assertEqual(chat.project(approved_plan)["status"], "planning")
        with self.assertRaisesRegex(Conflict, "Only unsent"):
            chat.action("delete_draft", approved_plan, 1)

    def test_delete_and_send_of_one_draft_cannot_both_succeed(self):
        chat = ChatFactory(self.engine, "conv_racing_draft")
        plan = {"title": "Totals", "goal": "Fix missing totals", "mode": "pr"}
        project = chat.stage(plan)["id"]
        start = Barrier(2)

        def submit(action):
            start.wait(timeout=5)
            try:
                chat.action(action, project, 1)
            except (KeyError, Conflict):
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as requests:
            sent, deleted = requests.map(submit, ("send", "delete_draft"))
        self.assertNotEqual(sent, deleted)
        state = chat.state()["projects"]
        if sent:
            self.assertEqual(state[0]["approved_revision"], 1)
            self.assertIsNotNone(state[0]["tasks"][0]["run"])
        else:
            self.assertEqual(state, [])
            self.assertIsNone(self.engine.next_run())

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
        live = Mock(spec=["prepare", "plan", "repository", "base_branch"])
        live.prepare.return_value = self.engine.repository_receipt()["base_sha"]
        live.repository = "owner/repo"
        live.base_branch = "trunk"
        self.engine.live = live
        self.report["ordinary_usage_allowed"] = None
        with self.assertRaises(Conflict):
            self.engine.suggest({"profile": "default"})
        live.plan.assert_not_called()
        self.report["ordinary_usage_allowed"] = True
        self.engine.suggest({"profile": "default"})
        self.assertIn('"base_branch": "trunk"', live.plan.call_args.args[2])
        self.assertIn(f'"workspace_sha": "{live.prepare.return_value}"', live.plan.call_args.args[2])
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
