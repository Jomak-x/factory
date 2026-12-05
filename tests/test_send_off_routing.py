"""Run Send off and its recovery paths without an account or model service."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import time
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from factory import demo
from factory.accounts import AccountRoutes
from factory.app import Project, make_app
from factory.chat import ChatFactory
from factory.engine import Conflict, Controller
from factory.gitops import git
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
