import json
from pathlib import Path
import time
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from urllib.parse import parse_qs, unquote, urlsplit

from factory.accounts import AccountRoutes
from factory.board_workflow import BoardWorkflow
from factory.chat import ChatFactory
from factory.collaboration import Collaboration
from factory import demo
from factory.engine import Conflict, Controller
from factory.gitops import execute, git
from factory.live import FactoryLive, GitHubApp, GitHubError
from factory.profiles import Profiles
from factory.required_ci import check_receipt, combined_state, repeated_failed_check, required_checks


RULE = {"name": "Acceptance / suite", "app_id": 23}
HEAD = "3" * 40


def check_run(commit, **fields):
    return {"id": 42, "head_sha": commit, "name": RULE["name"], "app": {"id": RULE["app_id"]},
            "status": "completed", "conclusion": "success", **fields}


class RequiredCheckTests(TestCase):
    def test_ci_model_escalation_requires_independent_matching_failures(self):
        first_check = {**RULE, "state": "failed", "run_id": 42}
        first = {"commit": HEAD, "base_sha": "b" * 40, "ci": "failed", "ci_checks": [first_check]}
        second = {**first, "ci_checks": [{**first_check, "run_id": 43}]}
        self.assertEqual(repeated_failed_check(first, second), {**RULE, "run_ids": [42, 43]})
        for other in (first, {**second, "commit": "c" * 40}, {**second, "base_sha": "d" * 40},
                      {**second, "ci": "infra"}, {**second, "ci_checks": []},
                      {**second, "ci_checks": [{**second["ci_checks"][0], "app_id": 99}]},
                      {**second, "ci_checks": [{**second["ci_checks"][0], "state": "blocked"}]}):
            self.assertIsNone(repeated_failed_check(first, other))

    def test_classification(self):
        for fields, expected in [
            ({}, "passed"), ({"conclusion": "failure"}, "failed"),
            ({"status": "queued", "conclusion": None}, "pending"),
            ({"status": "in_progress", "conclusion": None}, "pending"),
            ({"status": "completed", "conclusion": None}, "infra"),
            ({"conclusion": "timed_out"}, "blocked"), ({"conclusion": "cancelled"}, "blocked"),
            ({"conclusion": "skipped"}, "blocked"), ({"conclusion": "neutral"}, "blocked"),
            ({"head_sha": "4" * 40}, "infra"), ({"app": {"id": 24}}, "missing"),
            ({"name": "Acceptance"}, "missing"), ({"conclusion": "unrecognized"}, "infra"),
        ]:
            with self.subTest(fields=fields):
                runs = [check_run(HEAD, **fields)]
                self.assertEqual(check_receipt(RULE, {"total_count": 1, "check_runs": runs}, HEAD)["state"], expected)
        for runs, total, expected in [([], 0, "missing"), ([check_run(HEAD)], 101, "infra"),
                                     ([check_run(HEAD)] * 2, 2, "infra")]:
            self.assertEqual(check_receipt(RULE, {"total_count": total, "check_runs": runs}, HEAD)["state"], expected)
        for state in ["missing", "pending", "infra", "blocked"]:
            self.assertEqual(combined_state([{"state": "failed"}, {"state": state}]), state)

    def test_operator_policy_validation(self):
        self.assertEqual(required_checks({}), [])
        self.assertEqual(required_checks({"required_ci_checks": [RULE]}), [RULE])
        for invalid in [[RULE, RULE], [{"name": "suite"}], [{**RULE, "app_id": True}],
                        [{**RULE, "name": "tab\there"}], [{**RULE, "shell": "false"}]]:
            with self.assertRaises(ValueError):
                required_checks({"required_ci_checks": invalid})


class LocalForge:
    owner = "fixture"
    repository = "fixture/orders"
    repo_api = "/repos/fixture/orders"
    pr = GitHubApp.pr

    def __init__(self, bare):
        self.bare = bare
        self.pull = None
        self.writes = []
        self.report = lambda commit: [check_run(commit)]
        self.after_read = None

    def token(self, purpose):
        return {"checkout": "read", "status": "read", "publish": "write", "reconcile": "read"}[purpose]

    def git_env(self, purpose):
        return {}

    def ref(self, name):
        try:
            return git(self.bare, "rev-parse", "--verify", f"refs/heads/{name}")
        except RuntimeError:
            raise GitHubError("GET", "/git/ref", 404) from None

    def raw(self):
        return {**self.pull, **{kind: {"ref": self.pull[kind], "sha": self.ref(self.pull[kind]),
                                      "repo": {"full_name": self.repository}} for kind in ("head", "base")}}

    def request(self, method, url, token, data=None):
        path = urlsplit(url).path.removeprefix(self.repo_api)
        if method == "GET":
            if path == "/pulls":
                return [self.raw()] if self.pull else []
            if path == "/pulls/1":
                return self.raw()
            if path.startswith("/git/ref/heads/"):
                return {"object": {"sha": self.ref(unquote(path.removeprefix("/git/ref/heads/")))}}
            if path.endswith("/check-runs"):
                commit = path.split("/")[2]
                assert token == "read"
                assert parse_qs(urlsplit(url).query) == {
                    "check_name": [RULE["name"]], "app_id": ["23"], "per_page": ["100"], "filter": ["latest"]}
                runs = self.report(commit)
                if self.after_read:
                    callback, self.after_read = self.after_read, None
                    callback()
                return {"total_count": len(runs), "check_runs": runs}
        if method in ("POST", "PATCH"):
            assert token == "write" and path in ("/pulls", "/pulls/1")
            self.writes.append(method)
            self.pull = {**(self.pull or {}), **data, "number": 1, "state": "open"}
            return self.raw()
        raise AssertionError((method, path))


class RequiredCILifecycleTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.controller = Controller(self.root / "runtime")
        self.base = git(self.controller.repo, "rev-parse", "HEAD")
        bare = self.root / "origin.git"
        git(self.root, "clone", "--bare", str(self.controller.repo), str(bare))
        self.forge = LocalForge(bare)
        live = FactoryLive.__new__(FactoryLive)
        live.repository, live.base_branch, live.remote = self.forge.repository, "main", str(bare)
        live.github, live.omnigent, live.protected, live.config = self.forge, None, [".github"], {}
        live.required_ci_checks, live.verify_checks, live.verifier_image = [RULE], [{"name": "local", "command": ["test"]}], "fixture"
        live.prepare = lambda: self.base
        self.build_prompts = []

        def build(work, task, prompt, interrupted, **kwargs):
            self.build_prompts.append(prompt)
            path = work / "orders.py"
            source = path.read_text()
            if "required_ci_failure" in prompt:
                source = source.replace("return 0 if items is None else len(items)", "return sum(items or [])")
            else:
                source = source.replace("return sum(items)", "return 0 if items is None else len(items)")
            path.write_text(source)
            return {}

        def verify(work, task, cancel):
            command = [sys.executable, "-I", "-c", "import runpy; assert runpy.run_path('orders.py')['total'](None) == 0"]
            code, output = execute(command, cwd=work, interrupted=cancel)
            return [{"name": "local", "command": command, "code": code, "output": output,
                     "expected_base_failure": "TypeError"}]

        live.build = build
        live.verify = verify
        live.critique = Mock(return_value={"verdict": "accept", "finding": "Checked"})
        self.live = self.controller.live = live
        self.controller.chat_fixture_model = True
        self.board = Collaboration(self.controller)
        self.workflow = BoardWorkflow(self.board)
        task = self.board.act("owner", "scope", "owner", {
            "action": "create", "title": "Fix orders", "description": "Keep orders working."}, operator=True)["task"]
        self.task_id = task["id"]
        staged = self.workflow.stage_task("owner", "scope", "owner", self.task_id)
        self.project_id = staged["project_id"]

    def approve(self):
        self.controller.project_action(self.project_id, "approve", 1)
        self.advance("awaiting_ci")
        self.assertEqual(self.thread()["task"]["role"], "reviewer")

    def thread(self):
        return self.board.state("owner", "scope", self.task_id)["thread"]

    def run_row(self):
        return self.controller.state()["projects"][0]["tasks"][0]["run"]

    def advance(self, state):
        for _ in range(15):
            if self.run_row()["state"] == state:
                return
            self.assertTrue(self.controller.step(), self.run_row())
            self.workflow.reconcile()
        self.fail(self.run_row())

    def sync(self):
        self.controller.merge_or_sync(self.run_row()["id"], "sync")
        self.workflow.reconcile()

    def fail_ci(self):
        self.forge.report = lambda commit: [check_run(commit, conclusion="failure")]

    def test_failed_ci_repairs_same_draft_reverifies_and_hands_back_exact_head(self):
        self.approve()
        old = self.run_row()

        def required_test(commit):
            with TemporaryDirectory(dir=self.root) as directory:
                work = Path(directory)
                (work / "orders.py").write_text(git(self.forge.bare, "show", f"{commit}:orders.py"))
                code, _ = execute([sys.executable, "-I", "-c",
                    "import runpy; assert runpy.run_path('orders.py')['total']([5, 6]) == 11"], cwd=work)
            return [check_run(commit, conclusion="failure" if code else "success")]

        self.forge.report = required_test
        self.sync()
        self.assertEqual(self.run_row()["state"], "build")
        self.assertEqual(self.thread()["task"]["role"], "builder")
        self.controller = Controller(self.root / "runtime", self.live)
        self.advance("awaiting_ci")
        current = self.run_row()
        self.assertNotEqual(old["candidate_sha"], current["candidate_sha"])
        self.assertEqual(old["base_sha"], current["base_sha"])
        self.assertEqual(self.forge.writes, ["POST", "PATCH"])
        self.assertIn(old["candidate_sha"], self.build_prompts[1])
        self.assertIn(RULE["name"], self.build_prompts[1])
        self.assertEqual(self.live.critique.call_count, 2)
        self.sync()
        self.sync()
        self.assertEqual(self.run_row()["state"], "draft")
        self.assertEqual(self.thread()["task"]["state"], "completed")
        events = self.controller.detail(current["id"])["events"]
        for kind in ("verification", "review", "ci_ready"):
            self.assertEqual([e["data"]["candidate_sha"] for e in events if e["kind"] == kind][-1], current["candidate_sha"])
        self.assertEqual(sum(e["kind"] == "ci_ready" for e in events), 1)
        self.assertEqual(len(self.build_prompts), 2)
        self.fail_ci()
        self.sync()
        self.assertEqual(self.run_row()["state"], "build")
        self.assertEqual(self.thread()["task"]["role"], "builder")

    def enable_model_routing(self):
        roles = {role: {"route": "codex", "model": f"test-{role}"} for role in ("planner", "reviewer", "builder", "repair")}
        route = {"id": "codex", "kind": "subscription", "label": "Fixture", "agent_id": "test",
                 "workspace_id": "workspace", "user_id": "user",
                 "codex_broker": {"credential_directory": "/fake-subscription", "image": "sha256:" + "a" * 64,
                                  "egress_proxy": "http://10.1.1.2:3128", "network": "test", "overage_disabled": True}}
        self.controller.accounts = AccountRoutes({"routes": [route], "send_off_routing": roles}, broker_probe=lambda *_: {
            "status": "connected", "observed_at": int(time.time()), "ordinary_usage_allowed": True,
            "limits": [{"name": "primary", "used_percent": 20}], "limit_status": "reported"})
        return roles

    def test_ci_uses_repair_model_only_on_a_second_exact_failed_check_run(self):
        self.enable_model_routing()
        chat = ChatFactory(self.controller, "conv_independent_failures")
        chat.stage({"title": "Fix orders", "goal": "Preserve totals", "mode": "pr", "tasks": demo.TASKS[:1]})
        plan = chat.state()["projects"][0]
        chat.action("send", plan["id"], plan["revision"])
        self.advance("awaiting_ci")
        self.fail_ci()
        self.sync()
        run = self.run_row()
        self.forge.report = lambda commit: [check_run(commit, id=43, conclusion="failure")]
        self.controller.step()
        self.assertEqual(self.run_row()["state"], "build")
        self.assertEqual(len(self.build_prompts), 1)
        self.controller = Controller(self.root / "runtime", self.live)
        self.enable_model_routing()
        self.advance("awaiting_ci")
        records = self.controller.detail(run["id"])["events"]
        saved = [e["data"] for e in records if e["kind"] == "ci_model_repair"]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["candidate_sha"], run["candidate_sha"])
        self.assertEqual(saved[0]["check_runs"], {**RULE, "run_ids": [42, 43]})
        self.assertEqual([e["data"]["model"] for e in records if e["kind"] == "account_route"],
                         ["test-builder", "test-reviewer", "test-repair", "test-reviewer"])
        self.sync()
        self.assertEqual(self.run_row()["state"], "needs_you")

    def test_prior_attempt_cannot_authorize_model_repair_of_reused_commit(self):
        self.enable_model_routing()
        chat = ChatFactory(self.controller, "conv_stale_repair")
        chat.stage({"title": "Fix orders", "goal": "Preserve totals", "mode": "pr", "tasks": demo.TASKS[:1]})
        plan = chat.state()["projects"][0]
        chat.action("send", plan["id"], plan["revision"])
        self.advance("awaiting_ci")
        self.fail_ci()
        self.sync()
        run = self.run_row()
        with self.controller.connect(True) as db:
            db.execute("UPDATE runs SET attempt=attempt+1 WHERE id=?", (run["id"],))
        self.forge.report = lambda commit: [check_run(commit, id=43, conclusion="failure")]
        self.controller.step()
        self.assertEqual(self.run_row()["state"], "needs_you")
        self.assertIn("this attempt", self.run_row()["error"])
        self.assertEqual(len(self.build_prompts), 1)
        self.assertIsNone(self.run_row()["repair_round"])

    def test_ci_repair_uses_approved_profile_checks_and_github_identity_after_restart(self):
        del self.live.verify
        self.live.repo_path = self.controller.repo
        self.live.verify_checks = [
            {"name": "Global", "command": ["/trusted/global"]},
            {"name": "Orders", "command": [sys.executable, "-I", "-c",
                "import runpy; assert runpy.run_path('orders.py')['total'](None) == 0"],
             "base_failure_contains": "TypeError"},
        ]
        check_calls = []

        def run_container(work, image, args, *, executable, interrupted):
            self.assertFalse((work / ".git").exists())
            self.assertEqual(executable, sys.executable)
            check_calls.append((work / "orders.py").read_text())
            return execute([executable, *args], cwd=work, interrupted=interrupted)

        self.live.run_container = run_container
        profiles = Profiles({"profiles": {"orders": {"checks": ["Orders"]}}})
        self.controller = Controller(self.root / "runtime", self.live, profiles=profiles)
        self.controller.chat_fixture_model = True
        roles = self.enable_model_routing()
        chat = ChatFactory(self.controller, "conv_profile_ci")
        chat.stage({"title": "Fix orders", "goal": "Preserve totals", "mode": "pr", "profile": "orders",
                    "tasks": demo.TASKS[:1]})
        staged = chat.state()["projects"][0]
        self.assertEqual(staged["routing"]["roles"], roles)
        self.assertEqual(staged["chat_snapshot"]["checks"], ["Orders"])
        self.assertEqual(staged["chat_snapshot"]["required_ci"], [RULE])
        chat.action("send", staged["id"], staged["revision"])
        self.advance("awaiting_ci")
        original = self.run_row()

        # Later operator configuration must not select a different verifier or GitHub check for the repair.
        self.live.verify_checks[0]["command"] = ["/trusted/global-v2"]
        self.live.required_ci_checks = [{**RULE, "app_id": 99}]
        self.controller = Controller(self.root / "runtime", self.live, profiles=profiles)
        self.enable_model_routing()
        with self.controller.connect(True) as db:
            self.controller.event(db, original["id"], "challenge", "Old review",
                                  candidate_sha=original["candidate_sha"], attempt=999, round=0, finding="stale-feedback")
        self.fail_ci()
        self.sync()
        self.advance("awaiting_ci")
        repaired = self.run_row()
        self.assertNotEqual(repaired["candidate_sha"], original["candidate_sha"])
        self.assertEqual(repaired["base_sha"], original["base_sha"])
        self.assertEqual(repaired["pr"]["number"], original["pr"]["number"])
        self.assertEqual(self.forge.writes, ["POST", "PATCH"])
        self.assertEqual(len(check_calls), 4)
        self.assertEqual(check_calls[0], check_calls[2])
        self.assertNotEqual(check_calls[1], check_calls[3])
        self.assertIn(original["candidate_sha"], self.build_prompts[1])
        self.assertEqual(self.live.critique.call_count, 2)

        self.forge.report = lambda commit: [check_run(commit, app={"id": 99})]
        self.sync()
        self.assertEqual(self.run_row()["state"], "awaiting_ci")
        self.forge.report = lambda commit: [check_run(commit)]
        self.sync()
        finished = self.run_row()
        self.assertEqual(finished["state"], "draft")
        self.assertEqual(finished["pr"]["commit"], repaired["candidate_sha"])
        self.assertEqual(finished["pr"]["ci_checks"], [{**RULE, "run_id": 42, "state": "passed"}])
        events = self.controller.detail(original["id"])["events"]
        self.assertEqual([e["data"]["model"] for e in events if e["kind"] == "account_route"],
                         ["test-builder", "test-reviewer", "test-builder", "test-reviewer"])
        self.assertEqual(json.loads(self.build_prompts[1])["feedback"], [])
        self.assertNotIn("stale-feedback", self.live.critique.call_args.args[2])

    def test_missing_pending_infra_and_neutral_withhold_handback(self):
        self.approve()
        for callback, state in [(lambda c: [], "missing"),
                                (lambda c: [check_run(c, status="queued", conclusion=None)], "pending"),
                                (Mock(side_effect=GitHubError("GET", "/checks", 503)), "infra"),
                                (lambda c: [check_run(c, conclusion="neutral")], "blocked")]:
            self.forge.report = callback
            self.sync()
            self.assertEqual((self.run_row()["state"], self.run_row()["pr"]["ci"]), ("awaiting_ci", state))
            self.assertEqual(self.run_row()["round"], 0)
            self.assertEqual(self.thread()["task"]["role"], "reviewer")
        self.assertEqual(len(self.build_prompts), 1)

    def test_moved_ref_during_check_read_invalidates_green(self):
        self.approve()
        head = self.run_row()["pr"]["head"]
        self.forge.after_read = lambda: git(self.forge.bare, "update-ref", f"refs/heads/{head}", self.base)
        self.sync()
        self.assertEqual((self.run_row()["state"], self.run_row()["pr"]["ci"]), ("needs_you", "stale"))
        self.assertEqual(self.forge.writes, ["POST"])

    def test_base_moves_after_scheduling_and_before_dispatch(self):
        self.approve()
        self.fail_ci()
        self.sync()
        git(self.forge.bare, "update-ref", "refs/heads/main", self.run_row()["candidate_sha"])
        self.advance("awaiting_ci")
        self.sync()
        self.assertEqual((self.run_row()["state"], self.run_row()["pr"]["ci"]), ("needs_you", "stale"))
        self.assertEqual(len(self.build_prompts), 1)

    def test_green_supersedes_failure_before_dispatch(self):
        self.approve()
        self.fail_ci()
        self.sync()
        self.forge.report = lambda commit: [check_run(commit)]
        self.advance("awaiting_ci")
        self.sync()
        self.assertEqual(self.run_row()["state"], "draft")
        self.assertEqual(len(self.build_prompts), 1)
        self.assertEqual(self.thread()["task"]["state"], "completed")

    def test_failed_ci_exhausts_approved_rounds(self):
        with self.controller.connect(True) as db:
            db.execute("UPDATE projects SET max_rounds=1 WHERE id=?", (self.project_id,))
        self.approve()
        self.fail_ci()
        self.sync()
        self.advance("awaiting_ci")
        self.sync()
        self.assertEqual(self.run_row()["state"], "needs_you")
        self.assertEqual(self.forge.writes, ["POST", "PATCH"])

    def test_pause_during_observation_cannot_admit_repair(self):
        self.approve()
        self.fail_ci()
        self.forge.after_read = lambda: self.controller.project_action(self.project_id, "pause")
        self.sync()
        self.assertEqual(self.run_row()["state"], "awaiting_ci")
        self.assertFalse(self.controller.step())
        self.controller.project_action(self.project_id, "resume")
        self.sync()
        self.assertEqual(self.run_row()["state"], "build")

    def test_branch_moves_during_repair_before_publish(self):
        self.approve()
        self.fail_ci()
        self.sync()
        self.advance("publish")
        head = self.run_row()["pr"]["head"]
        git(self.forge.bare, "update-ref", f"refs/heads/{head}", self.base)
        self.advance("needs_you")
        self.assertEqual(self.forge.writes, ["POST"])
        self.assertEqual(self.forge.ref(head), self.base)

    def test_budget_and_stop_cannot_admit_repairs(self):
        self.approve()
        self.fail_ci()
        with self.controller.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (self.project_id,))
        self.sync()
        self.assertEqual((self.run_row()["state"], self.run_row()["budget_stage"]), ("needs_you", "awaiting_ci"))
        self.controller.project_action(self.project_id, "renew", minutes=1)
        self.controller.project_action(self.project_id, "stop")
        self.sync()
        self.assertEqual(self.run_row()["state"], "awaiting_ci")
        self.assertFalse(self.controller.step())
        self.assertEqual(len(self.build_prompts), 1)

    def test_external_merge_before_ci_records_merge_without_ready_handback(self):
        self.approve()
        self.forge.pull.update(merged=True, state="closed", merge_commit_sha=self.run_row()["candidate_sha"])
        self.sync()
        self.assertEqual(self.run_row()["state"], "merged")
        self.assertNotEqual(self.run_row()["pr"]["ci"], "passed")
        self.assertFalse(any(e["kind"] == "ci_ready" for e in self.controller.detail(self.run_row()["id"])["events"]))

    def test_pinned_required_identity_survives_config_change(self):
        self.approve()
        self.live.required_ci_checks = []
        self.forge.report = lambda commit: [check_run(commit, app={"id": 99})]
        self.sync()
        self.assertEqual(self.run_row()["pr"]["ci"], "missing")
        self.assertEqual(self.run_row()["state"], "awaiting_ci")

    def test_rule_change_between_stage_and_approval_requires_fresh_snapshot(self):
        self.live.required_ci_checks = []
        with self.assertRaisesRegex(Conflict, "Save the plan"):
            self.controller.project_action(self.project_id, "approve", 1)
