from copy import deepcopy
import hashlib
import json
import sys
import time
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from evidence_fixture import write_fixture_evidence

from factory import demo
from factory.app import make_app
from factory.chat import ChatFactory
from factory.engine import Conflict, Controller
from factory.gitops import Interrupted, git
from factory.live import FactoryLive, bounded_runner
from factory.profiles import BUNDLED_SKILLS, Profiles
from factory.research import research_receipt


class TrustedProfileTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root / "runtime"
        self.repo = Controller(self.runtime).repo
        self.base = git(self.repo, "rev-parse", "HEAD")
        key = self.root / "app.pem"
        key.write_text("fixture for mocked transport")
        key.chmod(0o600)
        image = f"local/project@sha256:{'b' * 64}"
        self.config = {
            "live": {
                "repository": "example/orders", "github_app_id": "1", "github_installation_id": "2",
                "github_private_key_file": str(key), "goose_image": image, "goose_model": "model",
                "goose_network": "model-network", "goose_gateway": "http://model-gateway:4000",
                "verifier_image": image, "checks": [
                    {"name": "Global", "command": ["/trusted/global"]},
                    {"name": "Regression", "command": ["/trusted/regression", "--orders"],
                     "base_failure_contains": "missing totals"},
                    {"name": "Lint", "command": ["/trusted/lint"]},
                    {"name": "Names", "command": ["/trusted/names"], "task_keys": ["names"]},
                ],
            },
            "profiles": {"orders": {"checks": ["Lint", "Regression", "Names"]}},
        }
        self.connect(self.config)

    def connect(self, config):
        self.live = FactoryLive(config["live"], self.repo)
        self.live.prepare = Mock(return_value=self.base)
        self.service = Controller(self.runtime, self.live, profiles=Profiles(config))
        self.service.chat_fixture_model = True
        self.chat = ChatFactory(self.service, "conv_orders")

    def plan(self, profile="orders"):
        return {"title": "Fix orders", "goal": "Preserve totals", "mode": "pr", "profile": profile,
                "tasks": demo.TASKS[:1]}

    def direct_approval(self, profile="orders"):
        project = self.service.create(self.plan(profile))
        self.service.project_action(project["id"], "approve", project["revision"])
        return project["id"]

    def run_for(self, project_id):
        project = next(project for project in self.service.state()["projects"] if project["id"] == project_id)
        return project["tasks"][0]["run"]

    def use_scoped_defaults(self, *task_keys):
        config = deepcopy(self.config)
        config["profiles"] = {}
        config["live"]["github_issue_label"] = "factory-ready"
        config["live"]["checks"] = [
            {"name": "Scoped check", "command": ["/trusted/scoped"], "task_keys": list(task_keys)},
        ]
        self.connect(config)

    def test_send_off_rejects_uncovered_inherited_checks_before_dispatch(self):
        self.use_scoped_defaults("names")
        self.live.build = Mock()
        self.live.run_container = Mock()
        self.chat.stage(self.plan("default"))
        project = self.chat.state()["projects"][0]
        self.assertEqual(project["chat_snapshot"]["checks"], [])
        with self.assertRaisesRegex(Conflict, "no trusted checks for tasks: totals"):
            self.chat.action("send", project["id"], project["revision"])
        self.assertIsNone(self.chat.project(project["id"])["approved_revision"])
        self.assertIsNone(self.run_for(project["id"]))
        self.assertFalse(self.service.step())
        self.live.build.assert_not_called()
        self.live.run_container.assert_not_called()

        self.chat.stage({**self.plan("default"), "mode": "plan"})
        plan = self.chat.state()["projects"][0]
        self.chat.action("send", plan["id"], plan["revision"])
        self.assertEqual(self.chat.project(plan["id"])["approved_revision"], plan["revision"])
        self.assertIsNone(self.run_for(plan["id"]))

    def test_scoped_duplicate_check_names_keep_the_baseline_definition(self):
        config = deepcopy(self.config)
        config["profiles"] = {}
        config["live"]["checks"] = [
            {"name": "Regression", "task_keys": ["names"], "command": ["/trusted/names"],
             "base_failure_contains": "wrong name"},
            {"name": "Regression", "task_keys": ["totals"], "command": ["/trusted/totals"],
             "base_failure_contains": "wrong totals"},
        ]
        self.connect(config)

        def build(work, *_args, **_options):
            (work / "generation").touch()
            return {}

        checks = []

        def run_container(work, _image, _args, *, executable, interrupted):
            self.assertEqual(executable, "/trusted/totals")
            candidate = (work / "generation").exists()
            checks.append(candidate)
            return (0, "fixed") if candidate else (1, "wrong totals")

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(side_effect=run_container)
        project = self.direct_approval("default")
        for _ in range(3):
            self.assertTrue(self.service.step())
        self.assertEqual(checks, [False, True])
        self.assertEqual(self.run_for(project)["state"], "review")

    def test_shared_regression_command_checks_each_expected_base_failure(self):
        config = deepcopy(self.config)
        config["profiles"] = {}
        config["live"]["checks"] = [
            {"name": "Regression", "command": ["/trusted/regression"], "base_failure_contains": marker}
            for marker in ("first failure", "second failure")
        ]
        self.connect(config)

        def build(work, *_args, **_options):
            (work / "generation").touch()
            return {}

        def run_container(work, *_args, **_options):
            return (0, "fixed") if (work / "generation").exists() else (1, "second failure")

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(side_effect=run_container)
        project = self.direct_approval("default")
        for _ in range(3):
            self.assertTrue(self.service.step())
        run = self.run_for(project)
        self.assertEqual(run["state"], "needs_you")
        self.assertIn("Base did not fail as specified", run["error"])
        receipts = self.service.detail(run["id"])["events"]
        verification = next(event["data"] for event in receipts if event["kind"] == "verification")
        self.assertEqual([check["expected_base_failure"] for check in verification["base"]],
                         ["first failure", "second failure"])

    def test_intake_skips_issue_with_omitted_required_output_check(self):
        config = deepcopy(self.config)
        config["profiles"]["orders"]["checks"] = ["Scoped check"]
        config["live"]["github_issue_label"] = "factory-ready"
        config["live"]["checks"] = [
            {"name": "Scoped check", "command": ["/trusted/scoped"],
             "task_keys": ["totals", "issue-24", "issue-25"]},
            {"name": "Required output", "task_keys": ["issue-24"],
             "command": ["/trusted/output"], "required_output_lines": ["Accepted"]},
        ]
        self.connect(config)
        self.live.intake_issues = Mock(return_value=[
            {"number": number, "title": f"Issue {number}", "body": "Approved GitHub task",
             "url": f"https://github.com/example/orders/issues/{number}"}
            for number in (24, 25)
        ])
        project = self.service.create({**self.plan(), "mode": "auto", "issue_intake": True})
        self.service.project_action(project["id"], "approve", project["revision"])
        self.service.poll_issues()
        with self.service.connect() as db:
            self.assertEqual([row["source"] for row in db.execute("SELECT source FROM intake")], ["github:25"])

    def test_auto_intake_skips_uncovered_issue_and_dispatches_covered_issue(self):
        self.use_scoped_defaults("totals", "issue-25")
        self.live.intake_issues = Mock(return_value=[
            {"number": number, "title": f"Issue {number}", "body": "Approved GitHub task",
             "url": f"https://github.com/example/orders/issues/{number}"}
            for number in (24, 25)
        ])
        project = self.service.create({**self.plan("default"), "mode": "auto", "issue_intake": True})
        self.service.project_action(project["id"], "approve", project["revision"])
        self.service.poll_issues()
        self.service.poll_issues()
        with self.service.connect() as db:
            sources = [row["source"] for row in db.execute("SELECT source FROM intake")]
        self.assertEqual(sources, ["github:25"])

        def build(work, task, prompt, interrupted, **options):
            (work / "change.txt").write_text(task["key"])
            return {}

        def publish(repo, branch, base_branch, sha, title, body, run_id, **options):
            number = self.live.publish.call_count
            return {"number": number, "url": f"https://github.com/example/orders/pull/{number}",
                    "state": "open", "commit": sha, "base": base_branch, "head": branch}

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(return_value=(0, "passed"))
        self.live.critique = Mock(return_value={"verdict": "accept", "finding": "Checked"})
        self.live.publish = Mock(side_effect=publish)
        for _ in range(12):
            if not self.service.step():
                break
        current, = self.service.state()["projects"]
        runs = {task["key"]: task["run"] for task in current["tasks"]}
        self.assertEqual({key: run["state"] for key, run in runs.items()},
                         {"totals": "draft", "issue-25": "draft"})
        covered_run = runs["issue-25"]
        self.assertEqual(covered_run["pr"]["commit"], covered_run["candidate_sha"])
        self.assertCountEqual([call.args[1]["key"] for call in self.live.build.call_args_list],
                              ["totals", "issue-25"])
        # Ordinary checks run on each candidate. Replay runs the deferred base controls.
        self.assertEqual([call.kwargs["executable"] for call in self.live.run_container.call_args_list],
                         ["/trusted/scoped"] * 2)

    def test_custom_profile_with_same_ui_skill_preserves_its_builder_approval(self):
        config = deepcopy(self.config)
        config["skills_dir"] = str(BUNDLED_SKILLS)
        bundle = json.loads((BUNDLED_SKILLS / "ponytail-pstack/profiles.json").read_text())
        entry, = (skill for skill in bundle["profiles"]["ponytail-pstack"]["skills"] if "paths" in skill)
        config["profiles"]["orders"]["skills"] = [{**entry, "summary": "Review the Orders interface."}]
        self.connect(config)
        self.chat.stage(self.plan())
        project, = self.chat.state()["projects"]
        preview, = project["chat_snapshot"]["approval_preview"]["skills"]
        self.assertEqual(preview["roles"], ["builder", "reviewer"])
        self.chat.action("send", project["id"], project["revision"])
        self.assertEqual(self.chat.project(project["id"])["approved_ui_builder_digest"], preview["digest"])
        _, receipt = self.service.worker_instructions(self.chat.project(project["id"]), "reviewer",
                                                      changed_paths=["web/app.tsx"], ui_changed=True)
        self.assertEqual(receipt, [{"name": preview["name"], "digest": preview["digest"]}])

    def test_direct_approval_retains_unslop_for_candidate_review_only(self):
        plan = self.plan()
        plan["tasks"] = [{**plan["tasks"][0], "write_paths": ["frontend"]}]
        project = self.service.create(plan)
        self.service.project_action(project["id"], "approve", project["revision"])
        with self.service.connect() as db:
            approved = self.service.row(db, "projects", project["id"])
        self.assertIsNone(approved["chat_snapshot"])
        self.assertIsNone(approved["approved_ui_builder_digest"])
        ui = self.service.profiles.ui_review_skill
        # Exercise a queued run with a digest left by the previous approval path.
        with self.service.connect(True) as db:
            db.execute("UPDATE projects SET approved_ui_builder_digest=? WHERE id=?", (ui["digest"], project["id"]))

        def build(work, task, prompt, cancelled, **options):
            self.assertNotIn(ui["content"], prompt)
            options["on_session"]("https://omni.invalid/c/direct-builder")
            (work / "frontend").mkdir()
            (work / "frontend/app.tsx").write_text("export const title = 'Orders';\n")
            write_fixture_evidence(work, prompt, ui=True)
            return {}

        def verify(work, image, args, *, executable, interrupted):
            if executable == "/trusted/regression" and not (work / "frontend").exists():
                return 1, "missing totals"
            return 0, "passed"

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(side_effect=verify)
        self.live.critique = Mock(return_value={"verdict": "accept", "finding": ""})
        self.live.publish = Mock(side_effect=lambda repo, branch, base, sha, *args, **options: {
            "commit": sha, "number": 1, "url": "https://github.com/example/orders/pull/1",
        })
        for _ in range(5):
            self.assertTrue(self.service.step())
        self.assertIn(ui["content"], self.live.critique.call_args.args[2])
        run = self.run_for(project["id"])
        self.assertEqual(run["state"], "draft")
        self.assertEqual(run["pr"]["commit"], run["candidate_sha"])
        builder, = [event["data"] for event in self.service.run_record(run["id"])["events"]
                    if event["kind"] == "session"]
        self.assertNotIn(ui["name"], [skill["name"] for skill in builder["skills"]])

    def test_orbit_approval_supplies_unslop_to_scoped_ui_repair(self):
        scope = "frontend"
        plan = self.plan("default")
        plan["tasks"] = [{**plan["tasks"][0], "write_paths": [scope]}]
        self.chat.stage(plan)
        project, = self.chat.state()["projects"]
        self.chat.action("send", project["id"], project["revision"])
        self.assertTrue(self.service.step())
        run = self.run_for(project["id"])
        with self.service.connect(True) as db:
            db.execute("UPDATE runs SET repair_round=round,repair_attempt=attempt WHERE id=?", (run["id"],))

        def repair(work, task, prompt, cancelled, **options):
            self.assertFalse((work / scope).exists())
            options["on_session"]("https://omni.invalid/c/scoped-ui-repair")
            self.assertIn(self.service.profiles.ui_review_skill["content"], prompt)
            raise Interrupted()

        self.live.build = Mock(side_effect=repair)
        self.assertTrue(self.service.step())
        self.live.build.assert_called_once()
        worker, = [event["data"] for event in self.service.run_record(run["id"])["events"]
                   if event["kind"] == "session"]
        ui = self.service.profiles.ui_review_skill
        self.assertEqual(worker["role"], "repair")
        self.assertIn({"name": ui["name"], "digest": ui["digest"]}, worker["skills"])

    def test_builder_keeps_review_only_approval_and_excludes_unrelated_scopes(self):
        ui = self.service.profiles.ui_review_skill
        for paths, legacy in ((["integrations/omnigent/native/chat-ui.patch"], True),
                              (["web/probe"], True), (["web/probe"], False),
                              (["orders.py"], False), ([], False)):
            with self.subTest(paths=paths, legacy=legacy):
                plan = self.plan()
                plan["tasks"] = [{**plan["tasks"][0], "write_paths": paths}]
                self.chat.stage(plan)
                project = self.chat.state()["projects"][0]
                if legacy:
                    snapshot = project["chat_snapshot"]
                    selected = next(skill for skill in snapshot["approval_preview"]["skills"]
                                    if skill["name"] == ui["name"])
                    selected["roles"] = ["reviewer"]
                    with self.service.connect(True) as db:
                        db.execute("UPDATE projects SET chat_snapshot=? WHERE id=?",
                                   (json.dumps(snapshot), project["id"]))
                self.chat.action("send", project["id"], project["revision"])

                def build(work, task, prompt, cancelled, **options):
                    self.assertNotIn(ui["content"], prompt)
                    options["on_session"]("https://omni.invalid/c/scoped-builder")
                    return {"reply": {"question": "Which state needs review?"}}

                self.live.build = Mock(side_effect=build)
                self.assertTrue(self.service.step())
                original_lstat = Path.lstat
                denied = []

                def check_lstat(path):
                    if path.parts[-2:] == ("builder", "web"):
                        denied.append(path)
                        raise PermissionError("fixture cannot inspect UI path")
                    return original_lstat(path)

                with patch.object(Path, "lstat", check_lstat):
                    self.assertTrue(self.service.step())
                self.assertEqual(bool(denied), paths == ["web/probe"] and not legacy)
                self.live.build.assert_called_once()
                events = self.service.run_record(self.run_for(project["id"])["id"])["events"]
                worker, = [event["data"] for event in events if event["kind"] == "session"]
                self.assertNotIn(ui["name"], [skill["name"] for skill in worker["skills"]])
                self.chat = ChatFactory(self.service, "conv_" + project["id"])

    def test_ponytail_pstack_research_is_retained_across_worker_restart_and_routes_ui_review(self):
        profile = "ponytail-pstack"
        self.live.research = Mock()
        self.live.build = Mock()
        self.live.omnigent = SimpleNamespace(url=None, split_codex=True)
        self.service.account_binding = Mock(return_value=SimpleNamespace(
            route=SimpleNamespace(id="codex", provider="codex"), model="gpt-6.2-sol",
        ))
        plan = self.plan(profile)
        overlay_path = "integrations/omnigent/native/chat-ui.patch"
        plan["tasks"] = [{**plan["tasks"][0], "write_paths": [overlay_path]}]
        self.chat.stage(plan)
        staged, = self.chat.state()["projects"]
        self.live.research.assert_not_called()
        self.live.build.assert_not_called()
        self.assertEqual(staged["chat_snapshot"]["approval_preview"]["research"], "repository")
        self.chat.action("send", staged["id"], staged["revision"])
        self.assertTrue(self.service.step())
        self.assertEqual(self.run_for(staged["id"])["state"], "build")
        research_url = "https://omni.invalid/c/research-worker"

        def research(work, task, instructions, cancelled, **options):
            self.assertEqual(git(work, "rev-parse", "HEAD"), self.base)
            self.assertIn("name: pstack-research", instructions)
            self.assertFalse(options["public"])
            options["on_session"](research_url)
            options["on_activity"]({"subagents_started": 2, "subagents_completed": 1,
                                    "subagent_models": ["gpt-6.2-astra"]})
            return {"reply": {"approach": "adapt", "summary": "Reuse the existing Orders check.",
                              "paths": ["orders.py", "../private", "missing.py"],
                              "sources": ["https://unproven.example/docs"], "public_search_used": True},
                    "session_url": research_url, "usage": {"input_tokens": 17}}

        self.live.research.side_effect = research
        self.live.build.side_effect = Interrupted()
        self.assertTrue(self.service.step())
        self.live.research.assert_called_once()
        self.assertIn("Reuse the existing Orders check.", self.live.build.call_args.args[2])
        self.connect(self.config)
        self.live.research = Mock(side_effect=AssertionError("research should survive restart"))

        def build(work, task, prompt, cancelled, **options):
            options["on_session"]("https://omni.invalid/c/scoped-ui-builder")
            self.assertIn(self.service.profiles.ui_review_skill["content"], prompt)
            self.assertIn("name: ponytail-build", prompt)
            self.assertIn("Reuse the existing Orders check.", prompt)
            self.assertNotIn("unproven.example", prompt)
            overlay = work / "integrations/omnigent/native/chat-ui.patch"
            overlay.parent.mkdir(parents=True)
            overlay.write_text("Fixture native UI change\n")
            write_fixture_evidence(work, prompt, ui=True)
            return {}

        def check(work, image, args, *, executable, interrupted):
            if executable == "/trusted/regression" and not (work / "integrations").exists():
                return 1, "missing totals"
            return 0, "passed"

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(side_effect=check)
        self.live.critique = Mock(return_value={"verdict": "accept", "finding": ""})
        for _ in range(3):
            self.assertTrue(self.service.step())
        self.assertEqual(self.run_for(staged["id"])["state"], "publish")
        self.live.research.assert_not_called()
        reviewer_prompt = self.live.critique.call_args.args[2]
        self.assertIn("name: unslop-ui-review", reviewer_prompt)
        self.assertIn("Reuse the existing Orders check.", reviewer_prompt)
        self.assertNotIn("unslop-ui-review", self.service.profiles.instructions(
            profile, "reviewer", changed_paths=["factory/engine.py", "docs/README.md"],
        ))
        run = self.chat.state()["projects"][0]["tasks"][0]["run"]
        builder, = [event["data"] for event in run["events"] if event["kind"] == "session"
                    and event["data"]["role"] == "builder"]
        ui = self.service.profiles.ui_review_skill
        self.assertIn({"name": ui["name"], "digest": ui["digest"]}, builder["skills"])
        evidence, = [event["data"]["research"] for event in run["events"] if event["kind"] == "research"]
        self.assertEqual(evidence["paths"], ["orders.py"])
        self.assertEqual(evidence["sources"], [])
        self.assertEqual(evidence["scope"], "repository")

        worker_url = "https://omni.invalid/c/private-worker"
        with self.service.connect(True) as db:
            self.service.event(db, run["id"], "session", "Opened a builder", attempt=run["attempt"],
                               role="builder", model="gpt-6.2-sol", url=worker_url,
                               activity={"subagents_started": 3, "subagents_completed": 2,
                                         "subagent_models": ["gpt-6.2-astra"]})
            self.service.event(db, run["id"], "model_usage", "Provider reported model usage",
                               attempt=run["attempt"], role="builder", provider="codex",
                               model="gpt-6.2-sol", usage={"input_tokens": 30}, worker_url=worker_url)
            self.service.event(db, run["id"], "model_usage", "Provider reported model usage",
                               attempt=run["attempt"], role="reviewer", provider="neon", model="neon/fixture-review",
                               usage={"input_tokens": 15}, model_requests=3, usage_reports=2)
            self.service.event(db, run["id"], "model_usage", "Prior attempt",
                               attempt=run["attempt"] + 1, role="reviewer", provider="neon", model="neon/other-attempt")
            self.service.event(db, run["id"], "account_route", "Selected a route without a completed turn",
                               attempt=run["attempt"], role="repair", provider="codex", model="unobserved-model")
        self.live.publish = Mock(return_value={
            "commit": run["candidate_sha"], "number": 1, "url": "https://github.com/example/orders/pull/1",
        })
        self.assertTrue(self.service.step())
        body = self.live.publish.call_args.args[5]
        self.assertIn("UI review used `unslop-ui-review`", body)
        self.assertIn("Builder used `gpt-6.2-sol` through Codex.", body)
        self.assertIn("3 started and 2 completed.", body)
        self.assertIn("Researcher used `gpt-6.2-sol` through Codex. Native subagent activity recorded "
                      "2 started and 1 completed. Reported child models `gpt-6.2-astra`.", body)
        self.assertIn("Reported child models `gpt-6.2-astra`", body)
        self.assertIn("Reviewer used `neon/fixture-review` through Neon.", body)
        self.assertIn("Usage reported for 2 of 3 gateway requests.", body)
        self.assertNotIn("private-worker", body)
        self.assertNotIn("other-attempt", body)
        self.assertNotIn("unobserved-model", body)

    def test_public_research_cannot_be_added_after_staging(self):
        self.chat.stage(self.plan("ponytail-pstack"))
        staged, = self.chat.state()["projects"]
        self.live.omnigent = Mock(public_research=True, url=None)
        with self.assertRaisesRegex(Conflict, "Save the plan again"):
            self.chat.action("send", staged["id"], staged["revision"])

    def test_bundled_profile_check_override_cannot_bypass_research(self):
        profile = "ponytail-pstack"
        signature = self.service.profiles.signature(profile)
        self.config["profiles"][profile] = {"checks": ["Lint"]}
        self.connect(self.config)
        staged = self.chat.stage(self.plan(profile))
        project = self.chat.project(staged["id"])
        snapshot = project["chat_snapshot"]
        self.assertEqual(snapshot["profile_sha256"], signature)
        self.assertEqual(snapshot["checks"], ["Lint"])
        self.assertEqual(snapshot["approval_preview"]["research"], "repository")
        self.assertIn("ponytail-build", [skill["name"] for skill in snapshot["approval_preview"]["skills"]])
        self.live.research = Mock(return_value={"reply": {}})
        self.live.build = Mock()
        self.chat.action("send", staged["id"], staged["revision"])
        self.assertTrue(self.service.step())
        self.assertTrue(self.service.step())
        self.live.research.assert_called_once()
        self.assertIn("name: pstack-research", self.live.research.call_args.args[2])
        self.live.build.assert_not_called()
        self.assertIn("did not return a decision", self.run_for(staged["id"])["error"])

    def test_legacy_check_override_draft_must_approve_the_restored_skills(self):
        profile = "ponytail-pstack"
        self.config["profiles"][profile] = {"checks": ["Lint"]}
        self.connect(self.config)
        self.service.profiles.require(profile)["skills"] = []
        stale = self.chat.stage(self.plan(profile))
        self.connect(self.config)
        with self.assertRaisesRegex(Conflict, "Save the plan again"):
            self.chat.action("send", stale["id"], stale["revision"])
        self.assertIsNone(self.chat.project(stale["id"])["approved_revision"])

    def test_explicit_bundled_profile_skill_replacement_retains_research(self):
        profile = "ponytail-pstack"
        built_in = self.service.profiles
        skills = {skill["name"]: skill for skill in built_in.require(profile)["skills"]}
        builder = {"file": "ponytail-pstack/build/SKILL.md", "sha256": skills["ponytail-build"]["digest"],
                   "roles": ["builder"]}
        config = {"skills_dir": str(BUNDLED_SKILLS), "profiles": {profile: {"skills": [builder]}}}
        self.assertEqual(Profiles(config).require(profile)["skills"],
                         [skills["ponytail-build"], skills["pstack-research"]])
        empty = Profiles({"profiles": {profile: {"skills": []}}})
        self.assertEqual(empty.require(profile)["skills"], [skills["pstack-research"]])
        self.assertNotEqual(empty.signature(profile), built_in.signature("default"))
        self.assertEqual(Profiles({**config, "profiles": {"custom": {"skills": [builder]}}}).require("custom")["skills"],
                         [skills["ponytail-build"]])
        researcher = {"file": "ponytail-pstack/research/SKILL.md", "sha256": skills["pstack-research"]["digest"],
                      "roles": ["researcher"]}
        config["profiles"][profile]["skills"].append(researcher)
        replacement = Profiles(config)
        self.assertEqual(replacement.require(profile)["skills"], [skills["ponytail-build"], skills["pstack-research"]])
        self.assertNotEqual(replacement.signature(profile), built_in.signature(profile))
        self.assertEqual(replacement.ui_review_skill, built_in.ui_review_skill)

    def test_restoring_the_bundled_researcher_preserves_a_same_name_builder_skill(self):
        profile = "ponytail-pstack"
        content = "---\nname: pstack-research\n---\nPreserve our custom builder workflow.\n"
        custom = self.root / "SKILL.md"
        custom.write_text(content)
        digest = hashlib.sha256(content.encode()).hexdigest()
        config = {"skills_dir": str(self.root), "profiles": {profile: {"skills": [
            {"file": "SKILL.md", "sha256": digest, "roles": ["builder"]},
        ]}}}
        profiles = Profiles(config)
        builder, = profiles.instruction_skills(profile, "builder")
        researcher, = profiles.instruction_skills(profile, "researcher")
        self.assertEqual((builder["name"], builder["digest"], builder["content"]), ("pstack-research", digest, content))
        self.assertEqual(researcher, Profiles().instruction_skills(profile, "researcher")[0])
        self.assertEqual(len(profiles.require(profile)["skills"]), 2)

    def test_missing_research_decision_stops_before_the_builder(self):
        self.chat.stage(self.plan("ponytail-pstack"))
        staged, = self.chat.state()["projects"]
        self.chat.action("send", staged["id"], staged["revision"])
        self.live.research = Mock(return_value={"reply": {}})
        self.live.build = Mock()
        self.assertTrue(self.service.step())
        self.assertTrue(self.service.step())
        self.live.build.assert_not_called()
        run = self.run_for(staged["id"])
        self.assertEqual(run["state"], "needs_you")
        self.assertIn("did not return a decision", run["error"])

    def test_unsubstantiated_research_stops_before_the_builder(self):
        self.chat.stage(self.plan("ponytail-pstack"))
        staged, = self.chat.state()["projects"]
        self.chat.action("send", staged["id"], staged["revision"])
        self.live.research = Mock(return_value={"public_requested": True, "public_search_used": True, "reply": {
            "approach": "build", "summary": "No reusable code exists.", "paths": ["missing.py"],
            "sources": ["https://example.invalid/docs"],
        }})
        self.live.build = Mock()
        self.assertTrue(self.service.step())
        run = self.run_for(staged["id"])
        with self.service.connect(True) as db:
            self.service.event(db, run["id"], "research", "An old result lacked evidence",
                               attempt=run["attempt"], base_sha=run["base_sha"],
                               research={"approach": "build", "summary": "No reuse.", "paths": [],
                                         "sources": ["https://example.invalid/docs"], "scope": "public"})
        self.assertTrue(self.service.step())
        self.live.research.assert_called_once()
        self.live.build.assert_not_called()
        run = self.run_for(staged["id"])
        self.assertEqual(run["state"], "needs_you")
        self.assertIn("must cite an existing repository file", run["error"])

    def test_research_uses_repository_evidence_and_treats_public_links_as_advisory(self):
        workspace = self.root / "empty"
        workspace.mkdir()
        (workspace / ".git").mkdir()
        reply = {"approach": "build", "summary": "Start a new implementation.", "paths": [], "sources": []}
        self.assertTrue(research_receipt(workspace, {"reply": reply})["empty_repository"])
        (workspace / "TEST.md").touch()
        reply["sources"] = ["https://example.invalid/docs"]
        with self.assertRaisesRegex(RuntimeError, "must cite"):
            research_receipt(workspace, {"reply": reply, "public_requested": True})
        with self.assertRaisesRegex(RuntimeError, "Public links are advisory"):
            research_receipt(workspace, {"reply": reply, "public_requested": True, "public_search_used": True})
        reply["paths"] = ["TEST.md"]
        result = research_receipt(workspace, {"reply": reply, "public_requested": True, "public_search_used": True})
        self.assertEqual(result["sources"], reply["sources"])
        self.assertEqual(result["source_provenance"], "advisory")
        self.assertEqual(result["paths"], ["TEST.md"])
        self.assertEqual(result["scope"], "public")

    def test_profile_previews_are_safe_and_approval_details_are_frozen(self):
        skill = self.root / "private-skills" / "owner-only" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: orders-review\n---\nPrivate reviewer instructions.\n")
        config = deepcopy(self.config)
        config["skills_dir"] = str(skill.parent.parent)
        config["profiles"]["orders"]["skills"] = [
            {"file": "owner-only/SKILL.md", "sha256": hashlib.sha256(skill.read_bytes()).hexdigest(),
             "roles": ["reviewer", "planner"]},
        ]
        self.connect(config)
        ui = self.service.profiles.ui_review_skill
        ui_preview = {key: ui[key] for key in ("name", "paths", "digest")} | {"roles": ["builder", "reviewer"]}
        expected = {
            "profile": "orders", "check_source": "selected",
            "checks": [{"name": "Lint", "task_keys": None}, {"name": "Regression", "task_keys": None},
                       {"name": "Names", "task_keys": ["names"]}],
            "skills": [{"name": "orders-review", "roles": ["planner", "reviewer"],
                        "digest": hashlib.sha256(skill.read_bytes()).hexdigest()}, ui_preview],
        }
        registry = {profile["id"]: profile["approval_preview"] for profile in self.service.state()["profiles"]}
        self.assertEqual(registry["orders"], expected)
        self.assertEqual(registry["default"]["check_source"], "inherited")
        self.assertEqual(registry["default"]["skills"], [ui_preview])
        self.assertEqual([check["name"] for check in registry["default"]["checks"]],
                         ["Global", "Regression", "Lint", "Names"])
        self.assertEqual(self.chat.state()["profiles"], self.service.state()["profiles"])
        self.chat.stage(self.plan())
        staged = self.chat.state()["projects"][0]
        snapshot = staged["chat_snapshot"]
        self.assertEqual(snapshot["checks"], ["Lint", "Regression"])
        self.assertEqual(snapshot["approval_preview"], expected)
        self.assertIsNone(staged["approved_profile"])
        self.chat.action("send", staged["id"], staged["revision"])
        standalone = self.direct_approval()
        legacy = ChatFactory(self.service, "conv_legacy")
        legacy.stage(self.plan())
        old_project = legacy.state()["projects"][0]
        legacy.action("send", old_project["id"], old_project["revision"])
        old_snapshot = {key: value for key, value in snapshot.items() if key != "approval_preview"}
        with self.service.connect(True) as db:
            db.execute("UPDATE projects SET chat_snapshot=? WHERE id=?", (json.dumps(old_snapshot), old_project["id"]))

        changed = deepcopy(config)
        changed["profiles"]["orders"]["checks"] = ["Global"]
        changed["profiles"]["orders"]["skills"][0]["roles"] = ["builder"]
        self.connect(changed)
        chat = self.chat.state()
        state = self.service.state()
        previews = {profile["id"]: profile["approval_preview"] for profile in chat["profiles"]}
        self.assertEqual(previews["orders"]["checks"], [{"name": "Global", "task_keys": None}])
        self.assertEqual(previews["orders"]["skills"], [{**expected["skills"][0], "roles": ["builder"]}, ui_preview])
        self.assertEqual(chat["projects"][0]["approved_profile"], expected)
        self.assertEqual(chat["projects"][0]["chat_snapshot"], snapshot)
        projects = {project["id"]: project for project in state["projects"]}
        self.assertNotIn("approved_profile", projects[standalone])
        self.assertEqual(projects[standalone]["approved_checks_sha256"], snapshot["checks_sha256"])
        legacy_project = ChatFactory(self.service, "conv_legacy").state()["projects"][0]
        self.assertEqual(legacy_project["chat_snapshot"]["checks"], ["Lint", "Regression"])
        self.assertIsNone(legacy_project["approved_profile"])
        public = json.dumps([chat, state])
        for private in ("/trusted/", "missing totals", "Private reviewer instructions.",
                        "owner-only/SKILL.md", str(skill), str(self.root / "app.pem")):
            self.assertNotIn(private, public)

    def test_fixture_and_checks_without_applicable_tasks_keep_their_source(self):
        fixture = Controller(self.root / "fixture")
        registry = fixture.state()["profiles"][0]["approval_preview"]
        self.assertEqual(registry, {
            "profile": "default", "check_source": "fixture", "skills": [],
            "checks": [{"name": name, "task_keys": [key]} for key, checks in demo.CHECKS.items()
                       for name, _ in checks],
        })
        fixture_chat = ChatFactory(fixture, "conv_fixture")
        fixture_chat.stage(self.plan("default"))
        fixture_project = fixture_chat.state()["projects"][0]
        fixture_chat.action("send", fixture_project["id"], fixture_project["revision"])
        self.assertEqual(fixture_chat.state()["projects"][0]["approved_profile"], registry)
        config = deepcopy(self.config)
        config["profiles"]["orders"]["checks"] = ["Names"]
        self.connect(config)
        self.chat.stage({**self.plan(), "mode": "plan"})
        project = self.chat.state()["projects"][0]
        self.assertEqual(project["chat_snapshot"]["checks"], [])
        ui = self.service.profiles.ui_review_skill
        expected = {"profile": "orders", "check_source": "selected",
                    "skills": [{key: ui[key] for key in ("name", "paths", "digest")} | {"roles": ["builder", "reviewer"]}],
                    "checks": [{"name": "Names", "task_keys": ["names"]}]}
        self.assertEqual(project["chat_snapshot"]["approval_preview"], expected)
        self.chat.action("send", project["id"], project["revision"])
        self.assertEqual(self.chat.state()["projects"][0]["approved_profile"], expected)

    def test_default_approval_blocks_mandatory_ui_skill_drift(self):
        approved = self.direct_approval("default")
        self.chat.stage(self.plan("default"))
        staged, = self.chat.state()["projects"]
        # Direct approvals and older runs without a saved signature have the same original pin.
        with self.service.connect(True) as db:
            db.execute("UPDATE projects SET profile_signature=NULL WHERE id=?", (approved,))
        ui = self.service.profiles.ui_review_skill
        new_content = ui["content"] + "\nGive an additional accessibility check.\n"
        self.service.profiles.ui_review_skill = {**ui, "content": new_content,
                                               "digest": hashlib.sha256(new_content.encode()).hexdigest()}
        with self.assertRaisesRegex(Conflict, "skill profile changed"):
            self.chat.action("send", staged["id"], staged["revision"])
        self.assertTrue(self.service.step())
        run = self.run_for(approved)
        self.assertEqual(run["state"], "needs_you")
        self.assertIn("current skill profile", run["error"])

    def test_docs_sync_audit_preserves_the_pinned_mit_license(self):
        license_bytes = (BUNDLED_SKILLS / "docs-sync-audit" / "LICENSE").read_bytes()
        # LICENSE at github/awesome-copilot commit f32d7c320dea21594952931b67841b596dece208.
        self.assertEqual(hashlib.sha256(license_bytes).hexdigest(),
                         "e32449d23085399adc1222f7a17408b730550258e51627c153cb108ca9955823")

    def test_docs_sync_audit_is_opt_in_and_reviewer_only(self):
        name = "docs-sync-audit"
        digest = "3b7d6f878651a03526821b6a92058305892ef3d4f095c45c5e6ca95c05d8baca"
        document = (BUNDLED_SKILLS / name / "SKILL.md").read_bytes()
        self.assertEqual(hashlib.sha256(document).hexdigest(), digest)
        policy = self.service.policy_state()
        skill_id, = (key for key, skill in policy["skills"].items() if skill["name"] == name)
        self.assertEqual(policy["skills"][skill_id]["roles"], ["reviewer"])
        self.assertEqual(policy["skills"][skill_id]["digest"], digest)
        self.assertEqual(policy["defaults"]["skills"], [])
        self.assertEqual(self.service.profiles.signature("default"), hashlib.sha256(b"[]").hexdigest())

        _, control_policy = self.service.prepare_policy_plan(self.plan("default"))
        self.service.save_policy("global", policy["global"]["revision"], {"skills": [skill_id]})
        _, selected_policy = self.service.prepare_policy_plan(self.plan("default"))
        selected = {"profile": "default", "policy_snapshot": selected_policy}
        control = {"profile": "default", "policy_snapshot": control_policy}
        text, receipts = self.service.worker_instructions(selected, "reviewer", ui_changed=False)
        self.assertEqual(text.encode("utf-8"), document)
        self.assertEqual(receipts, [{"name": name, "digest": digest}])
        for project, role in ((selected, "builder"), (control, "builder"), (control, "reviewer")):
            with self.subTest(project=project, role=role):
                self.assertEqual(self.service.worker_instructions(project, role, ui_changed=False), ("", []))

    def test_unavailable_optional_skill_does_not_block_startup_or_unselected_work(self):
        skill_id, = (key for key, skill in self.service.policy_state()["skills"].items()
                     if skill["name"] == "docs-sync-audit")
        for contents in (None, b"unapproved instructions\n"):
            with self.subTest(contents=contents), TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                skills = root / "skills"
                copytree(BUNDLED_SKILLS, skills)
                document = skills / "docs-sync-audit" / "SKILL.md"
                if contents is None:
                    document.unlink()
                else:
                    document.write_bytes(contents)

                with patch("factory.profiles.BUNDLED_SKILLS", skills), TestClient(
                    make_app(root / "runtime", config={}, worker=False)
                ) as client:
                    catalog = client.get("/api/policies")
                    self.assertEqual(catalog.status_code, 200)
                    self.assertNotIn(skill_id, catalog.json()["skills"])
                    controller = client.app.state.service
                    self.assertEqual(controller.worker_instructions({"profile": "default"}, "reviewer"), ("", []))
                    selected = {"profile": "default", "policy_snapshot": {"skills": [skill_id]}}
                    with self.assertRaisesRegex(ValueError, "selected skill is unavailable"):
                        controller.worker_instructions(selected, "reviewer")

    def test_unavailable_reviewer_skill_blocks_review_after_earlier_stages_finish(self):
        config = deepcopy(self.config)
        config["profiles"] = {}
        config["live"]["checks"] = [{"name": "Stock", "command": ["/trusted"]}]

        def build(work, task, prompt, *_args, **_options):
            self.assertNotIn("name: docs-sync-audit", prompt)
            (work / "candidate.py").write_text("candidate = True\n")
            write_fixture_evidence(work, prompt)
            return {}

        for contents in (None, b"unapproved instructions\n"):
            with self.subTest(contents=contents), TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                skills = root / "skills"
                copytree(BUNDLED_SKILLS, skills)
                document = skills / "docs-sync-audit" / "SKILL.md"
                approved_document = document.read_bytes()
                self.runtime = root / "runtime"
                self.repo = Controller(self.runtime).repo
                self.base = git(self.repo, "rev-parse", "HEAD")
                self.connect(config)
                self.live.build = Mock(side_effect=build)
                self.live.run_container = Mock(return_value=(0, "Passed"))
                self.live.critique = Mock()
                with patch("factory.profiles.BUNDLED_SKILLS", skills):
                    policy = self.service.policy_state()
                    skill_id, = (key for key, skill in policy["skills"].items() if skill["name"] == "docs-sync-audit")
                    settings = {"skills": [skill_id]}
                    revision = self.service.save_policy("global", policy["global"]["revision"], settings)["global"]["revision"]
                    draft = self.chat.stage(self.plan("default"))
                    self.chat.action("queue", draft["id"], draft["revision"])
                    unapproved = self.chat.stage({**self.plan("default"), "title": "A separate draft"})
                    if contents is None:
                        document.unlink()
                    else:
                        document.write_bytes(contents)
                    with self.assertRaisesRegex(ValueError, "selected skill is unavailable"):
                        self.service.save_policy("global", revision, settings)
                    with self.assertRaisesRegex(Conflict, "selected skill is unavailable"):
                        self.chat.action("send", unapproved["id"], unapproved["revision"])
                    self.chat.action("send", draft["id"], draft["revision"])
                    for expected in ("build", "verify", "review"):
                        self.assertTrue(self.service.step())
                        self.assertEqual(self.run_for(draft["id"])["state"], expected)
                    if contents is None:
                        self.assertTrue(self.service.step())
                    else:
                        document.write_bytes(approved_document)
                        check_approval = self.service.stage_approval_change

                        def corrupt_after_gate(project, *, stage=None):
                            result = check_approval(project, stage=stage)
                            if stage == "review":
                                document.write_bytes(contents)
                            return result

                        with patch.object(self.service, "stage_approval_change", side_effect=corrupt_after_gate):
                            self.assertTrue(self.service.step())
                    self.live.build.assert_called_once()
                    self.live.critique.assert_not_called()
                    held = self.run_for(draft["id"])
                    self.assertEqual(held["state"], "needs_you")
                    chat_project = next(project for project in self.chat.state()["projects"] if project["id"] == draft["id"])
                    self.assertIn("Restore the pinned reviewer skill", chat_project["tasks"][0]["run"]["error"])
                    record = self.service.run_record(held["id"])
                    self.assertFalse(record["project"]["routing"])
                    verification, = (event for event in record["events"] if event["kind"] == "verification")
                    hold, = (event for event in record["events"] if event["kind"] == "review_skill_unavailable")
                    self.assertEqual(hold["data"]["verification_event_id"], verification["event_id"])
                    self.assertTrue(verification["data"]["passed"])
                    verifier_calls = self.live.run_container.call_count
                    self.assertIn("Restore the pinned reviewer skill", record["run"]["error"])
                    document.write_bytes(b"wrong digest\n")
                    with self.assertRaisesRegex(Conflict, "Restore the pinned reviewer skill"):
                        self.service.run_action(held["id"], "retry")
                    self.assertEqual(self.run_for(draft["id"]), held)
                    document.write_bytes(approved_document)
                    with patch.object(self.service, "routing_is_current", return_value=False):
                        with self.assertRaisesRegex(Conflict, "routing and skill profile"):
                            self.service.run_action(held["id"], "retry")
                    checks = [{**check, "command": ["/trusted/changed"]} for check in self.live.verify_checks]
                    with patch.object(self.live, "verify_checks", checks):
                        with self.assertRaisesRegex(Conflict, "current repository and checks"):
                            self.service.run_action(held["id"], "retry")
                    with patch.object(self.service, "review_checkpoint_verification", return_value=None):
                        with self.assertRaisesRegex(Conflict, "saved verification"):
                            self.service.run_action(held["id"], "retry")

                    self.service.run_action(held["id"], "retry")
                    resumed = self.run_for(draft["id"])
                    self.assertEqual(resumed["state"], "review")
                    for key in ("attempt", "round", "base_sha", "candidate_sha"):
                        self.assertEqual(resumed[key], held[key])
                    self.live.critique.return_value = {"verdict": "accept", "finding": "Reviewed the pinned candidate"}
                    self.assertTrue(self.service.step())
                    self.assertEqual(self.run_for(draft["id"])["state"], "publish")
                    events = self.service.run_record(held["id"])["events"]
                    restored, = (event for event in events if event["kind"] == "review_skill_restored")
                    reviewed, = (event for event in events if event["kind"] == "review")
                    self.assertLess(verification["event_id"], hold["event_id"])
                    self.assertLess(hold["event_id"], restored["event_id"])
                    self.assertLess(restored["event_id"], reviewed["event_id"])
                    self.assertEqual(restored["data"]["verification_event_id"], verification["event_id"])
                    self.assertEqual(reviewed["data"]["reviewed_verification"], verification["event_id"])
                    self.assertEqual(reviewed["data"]["candidate_sha"], held["candidate_sha"])
                    self.live.critique.assert_called_once()
                    self.assertIn(approved_document.decode(), self.live.critique.call_args.args[2])
                    self.live.build.assert_called_once()
                    self.assertEqual(self.live.run_container.call_count, verifier_calls)

    def selected_audit_draft(self, **plan):
        skills = self.root.resolve() / "skills"
        copytree(BUNDLED_SKILLS, skills)
        bundled = patch("factory.profiles.BUNDLED_SKILLS", skills)
        bundled.start()
        self.addCleanup(bundled.stop)
        config = deepcopy(self.config)
        config["profiles"] = {}
        config["live"]["checks"] = [{"name": "Stock", "command": ["/trusted"]}]
        self.connect(config)

        def build(work, task, prompt, *_args, **_options):
            (work / f"{task['key']}.py").write_text("candidate = True\n")
            write_fixture_evidence(work, prompt)
            return {}

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(return_value=(0, "Passed"))
        policy = self.service.policy_state()
        skill_id, = (key for key, skill in policy["skills"].items() if skill["name"] == "docs-sync-audit")
        self.service.save_policy("global", policy["global"]["revision"], {"skills": [skill_id]})
        action = "send"
        if plan.get("mode") == "mayhem":
            self.service.set_mayhem(self.chat.chat_id, True)
            action = "start_mayhem"
        draft = self.chat.stage({**self.plan("default"), **plan})
        self.chat.action(action, draft["id"], draft["revision"])
        return draft["id"], skills / "docs-sync-audit" / "SKILL.md"

    def test_reviewer_skill_retry_preserves_pending_check_reproduction(self):
        project_id, document = self.selected_audit_draft()
        approved = document.read_bytes()
        self.live.critique = Mock(return_value={"verdict": "challenge", "finding": "Recheck the totals", "check": 0})
        self.live.reproduce_check = Mock(side_effect=Interrupted)
        for expected in ("build", "verify", "review", "review"):
            self.assertTrue(self.service.step())
            self.assertEqual(self.run_for(project_id)["state"], expected)
        initial = self.run_for(project_id)
        events = self.service.detail(initial["id"])["events"]
        verification, = (event for event in events if event["kind"] == "verification")
        pending, = (event for event in events if event["kind"] == "check_reproduction_started")
        document.unlink()
        self.assertTrue(self.service.step())
        held = self.run_for(project_id)
        self.assertEqual(held["state"], "needs_you")
        document.write_bytes(approved)
        self.service.run_action(initial["id"], "retry")
        resumed = self.run_for(project_id)
        self.assertEqual(resumed["state"], "review")
        for key in ("attempt", "round", "base_sha", "candidate_sha"):
            self.assertEqual(resumed[key], initial[key])
        events = self.service.detail(initial["id"])["events"]
        restored, = (event for event in events if event["kind"] == "review_skill_restored")
        self.assertEqual(restored["data"]["verification_event_id"], verification["event_id"])
        self.assertEqual(restored["data"]["reproduction_event_id"], pending["event_id"])
        self.live.reproduce_check.side_effect = None
        self.live.reproduce_check.return_value = verification["data"]["candidate"][0]
        self.assertTrue(self.service.step())
        events = self.service.detail(initial["id"])["events"]
        challenged, = (event for event in events if event["kind"] == "challenge")
        self.assertEqual(challenged["data"]["candidate_sha"], initial["candidate_sha"])
        self.live.critique.assert_called_once()
        self.live.build.assert_called_once()
        self.assertEqual(self.live.reproduce_check.call_count, 2)

    def test_mayhem_exit_can_renew_and_resume_only_the_held_review(self):
        project_id, document = self.selected_audit_draft(mode="mayhem", tasks=[demo.TASKS[0], demo.TASKS[2]])
        approved = document.read_bytes()
        self.live.critique = Mock(return_value={"verdict": "challenge", "finding": "Recheck the totals", "check": 0})
        self.live.reproduce_check = Mock(side_effect=Interrupted)
        for expected in ("build", "verify", "review", "review"):
            self.assertTrue(self.service.step())
            self.assertEqual(self.run_for(project_id)["state"], expected)
        initial = self.run_for(project_id)
        events = self.service.run_record(initial["id"])["events"]
        verification, = (event for event in events if event["kind"] == "verification")
        reproduction, = (event for event in events if event["kind"] == "check_reproduction_started")
        self.service.set_mayhem(self.chat.chat_id, False)
        document.unlink()
        self.assertTrue(self.service.step())
        held = self.run_for(project_id)
        self.assertEqual(held["state"], "needs_you")
        self.assertIn("Restore the pinned reviewer skill", held["error"])

        def project_state():
            return self.chat.state()["projects"][0]

        project = project_state()
        child = project["tasks"][1]["run"]
        self.assertEqual((project["status"], child["state"]), ("complete", "cancelled"))
        self.assertTrue(project["mayhem_draining"])
        self.assertFalse(project["can_delete_sendoff"])
        checkpoint = project["tasks"][0]["run"]["retry_review_skill"]
        self.assertEqual((checkpoint["attempt"], checkpoint["candidate_sha"]),
                         (held["attempt"], held["candidate_sha"]))
        self.assertNotIn("retry_review_skill", child)
        with self.assertRaisesRegex(Conflict, "restart a completed project"):
            self.service.run_action(child["id"], "retry")
        with self.assertRaises(Conflict):
            self.chat.action("renew", project_id, minutes=5)
        with self.service.connect(True) as db:
            db.execute("UPDATE projects SET budget_renewed_at=? WHERE id=?", (time.time() - 86401, project_id))
        with patch.object(self.service, "review_checkpoint_verification", return_value=None):
            self.assertFalse(project_state()["mayhem_draining"])
            self.assertNotIn("retry_review_skill", project_state()["tasks"][0]["run"])
            with self.assertRaises(Conflict):
                self.chat.action("renew", project_id, minutes=5, only_if_expired=True)
        document.write_bytes(approved)
        with self.assertRaisesRegex(Conflict, "Renew the project time window"):
            self.service.run_action(held["id"], "retry")
        self.chat.action("renew", project_id, minutes=5, only_if_expired=True)
        self.assertEqual(self.run_for(project_id)["state"], "needs_you")
        document.write_bytes(b"different skill bytes\n")
        with self.assertRaisesRegex(Conflict, "Restore the pinned reviewer skill"):
            self.service.run_action(held["id"], "retry")
        document.write_bytes(approved)
        password = "fixture-board-password-0123456789"
        with patch.dict("os.environ", {"FACTORY_USER": "factory", "FACTORY_PASSWORD": password}):
            app = make_app(self.root / "review-retry-api", config={}, worker=False)
        path = f"/api/factory-chat/{self.chat.chat_id}"
        retry = {"action": "retry_review_skill", "project_id": project_id, "run_id": held["id"], **checkpoint}
        with TestClient(app) as client:
            app.state.service = self.service
            auth = ("factory", password)
            self.assertEqual(client.post(path, json=retry).status_code, 401)
            self.assertEqual(client.post("/api/factory-chat/conv_unrelated", json=retry, auth=auth).status_code, 404)
            stale = {**retry, "checkpoint_event_id": retry["checkpoint_event_id"] + 1}
            self.assertEqual(client.post(path, json=stale, auth=auth).status_code, 409)
            self.assertEqual(self.run_for(project_id)["state"], "needs_you")
            response = client.post(path, json=retry, auth=auth)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(client.post(path, json=retry, auth=auth).status_code, 409)
        resumed = self.run_for(project_id)
        self.assertEqual(resumed["state"], "review")
        for key in ("attempt", "round", "base_sha", "candidate_sha"):
            self.assertEqual(resumed[key], initial[key])
        self.live.reproduce_check.side_effect = None
        self.live.reproduce_check.return_value = verification["data"]["candidate"][0]
        self.assertTrue(self.service.step())
        events = self.service.run_record(held["id"])["events"]
        restored, = (event for event in events if event["kind"] == "review_skill_restored")
        challenged, = (event for event in events if event["kind"] == "challenge")
        self.assertEqual(restored["data"]["verification_event_id"], verification["event_id"])
        self.assertEqual(restored["data"]["reproduction_event_id"], reproduction["event_id"])
        self.assertEqual(challenged["data"]["candidate_sha"], initial["candidate_sha"])
        self.assertEqual(self.run_for(project_id)["error"], "Mayhem exited before the requested repair")
        self.assertEqual(project_state()["status"], "complete")
        self.assertFalse(project_state()["mayhem_draining"])
        self.assertFalse(self.service.step())
        self.live.critique.assert_called_once()
        self.live.build.assert_called_once()
        self.assertEqual(self.live.reproduce_check.call_count, 2)

    def test_reviewer_skill_retry_rejects_changed_stacked_prerequisite(self):
        project_id, document = self.selected_audit_draft(stack=True, tasks=[demo.TASKS[0], demo.TASKS[2]])
        approved = document.read_bytes()
        self.live.critique = Mock(return_value={"verdict": "accept", "finding": "Reviewed"})
        self.live.publish = Mock(side_effect=lambda repo, branch, base, commit, *_args, **_options: {
            "number": 1, "url": "https://example.invalid/1", "head": branch, "base": base, "commit": commit,
            "state": "open",
        })

        def runs():
            project = next(project for project in self.service.state()["projects"] if project["id"] == project_id)
            return tuple(task["run"] for task in project["tasks"])

        with patch.object(self.service, "native_review", side_effect=lambda receipt, *_args, **_options: receipt):
            for expected in ("build", "verify", "review", "publish", "draft"):
                self.assertTrue(self.service.step())
                self.assertEqual(runs()[0]["state"], expected)
        for expected in ("build", "verify", "review"):
            self.assertTrue(self.service.step())
            self.assertEqual(runs()[1]["state"], expected)
        parent, child = runs()
        self.assertEqual(child["base_sha"], parent["candidate_sha"])
        document.unlink()
        self.assertTrue(self.service.step())
        held = runs()[1]
        self.assertEqual(held["state"], "needs_you")
        document.write_bytes(approved)
        with self.service.connect(True) as db:
            db.execute("UPDATE runs SET state='merged' WHERE id=?", (parent["id"],))
        with self.assertRaisesRegex(Conflict, "prerequisite changed"):
            self.service.run_action(child["id"], "retry")
        self.assertEqual(runs()[1], held)

        with self.service.connect(True) as db:
            db.execute("UPDATE runs SET state='draft' WHERE id=?", (parent["id"],))
        self.live.status = Mock(return_value={**parent["pr"], "state": "merged", "merge_commit_sha": self.base})
        with patch.object(self.service, "native_review", side_effect=lambda receipt, *_args, **_options: receipt):
            self.service.run_action(parent["id"], "sync")
        self.assertEqual(runs()[0]["state"], "merged")
        stale = runs()[1]
        self.assertEqual(stale["state"], "queued")
        self.assertEqual(stale["attempt"], 1 + held["attempt"])
        self.assertIsNone(stale["base_sha"])
        self.assertIsNone(stale["candidate_sha"])
        self.live.critique.assert_called_once()

    def test_ui_skill_selection_preserves_a_same_named_approved_custom_skill(self):
        approved = self.service.register_skill("unslop-ui-review", "Orders project review",
                                               ["reviewer"], "Check the integer rounding contract.")["skill_id"]
        project = {"profile": "default", "policy_snapshot": {"skills": [approved]}}
        for ui_changed in (False, True):
            with self.subTest(ui_changed=ui_changed):
                instructions, delivered = self.service.worker_instructions(project, "reviewer", ui_changed=ui_changed)
                self.assertIn("Check the integer rounding contract.", instructions)
                self.assertEqual([skill["digest"] for skill in delivered][1:],
                                 [self.service.profiles.ui_review_skill["digest"]] if ui_changed else [])
        self.assertEqual(self.service.worker_instructions(project, "builder"), ("", []))

    def test_selected_checks_verify_the_candidate_and_confirm_expected_base_failure(self):
        acceptance_line = "Browser acceptance passed"
        self.config["live"]["checks"].append({
            "name": "Browser", "command": ["/trusted/browser"], "task_keys": ["totals"],
            "required_output_lines": [acceptance_line],
        })
        self.config["profiles"]["orders"]["checks"].append("Browser")
        self.connect(self.config)
        self.chat.stage({**self.plan(), "max_rounds": 1})
        staged = self.chat.state()["projects"][0]
        snapshot = staged["chat_snapshot"]
        self.assertEqual(snapshot["checks"], ["Lint", "Regression", "Browser"])
        self.assertEqual(self.chat.state()["repository"]["checks"], ["Global", "Regression", "Lint", "Names", "Browser"])
        self.chat.action("send", staged["id"], staged["revision"])

        lint_output = "Loaded a known source file.\n" * 40
        progress = "Compared candidate with expected orders.\n" * 20
        base_output = progress + "missing totals"
        failure_output = progress + "broken candidate"
        reproduction_output = progress + "broken candidate, reproduced"

        def build(work, task, prompt, interrupted, **options):
            (work / "profiles.json").write_text(json.dumps({"profiles": {"orders": {"checks": ["Global"]}}}))
            (work / "generation").write_text(str(self.live.build.call_count))
            return {}

        invocations = []

        def run_container(work, image, args, *, executable, interrupted, output_lines=None):
            candidate = work / "generation"
            generation = int(candidate.read_text()) if candidate.exists() else 0
            invocation = generation, executable, args
            invocations.append(invocation)
            if executable == "/trusted/regression":
                if generation == 1 and invocations.count(invocation) == 2:
                    return 1, reproduction_output
                return [(1, base_output), (1, failure_output), (0, "fixed")][generation]
            if executable == "/trusted/browser":
                return 0, acceptance_line if generation else "Browser acceptance only exists on candidates"
            self.assertEqual(executable, "/trusted/lint")
            return 0, lint_output

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(side_effect=run_container)
        self.live.critique = Mock(side_effect=[
            {"verdict": "challenge", "finding": "Reproduce the regression", "check": 1},
            {"verdict": "challenge", "finding": "Request operator review"},
        ])
        for _ in range(7):
            self.assertTrue(self.service.step())
        run = self.run_for(staged["id"])
        self.assertEqual(run["state"], "needs_you")
        details = self.service.detail(run["id"])
        verifications = [e["data"] for e in details["events"] if e["kind"] == "verification"]
        self.assertEqual([receipt["passed"] for receipt in verifications], [False, True])
        self.assertEqual([(check["name"], check["output"]) for check in verifications[0]["base"]],
                         [("Regression", base_output)])
        self.assertEqual(verifications[0]["candidate"][0]["output"], lint_output)
        challenge = next(e["data"] for e in details["events"] if e["kind"] == "challenge")
        self.assertEqual(challenge["reproduction"]["name"], "Regression")
        self.assertEqual(challenge["reproduction"]["output"], reproduction_output)
        reviewer = json.loads(self.live.critique.call_args_list[0].args[2].split("\n\n")[-1])
        self.assertEqual(reviewer["shared_check_outputs"], [progress])
        self.assertEqual(reviewer["base"][0]["output"], {"parts": [{"index": 0}, "missing totals"]})
        self.assertEqual(reviewer["candidate"][0]["output"], lint_output)
        self.assertEqual(reviewer["candidate"][1]["output"], {"parts": [{"index": 0}, "broken candidate"]})
        repair = json.loads(self.live.build.call_args_list[1].args[2].split("\n\n")[-1])
        self.assertEqual(repair["shared_check_outputs"], [progress])
        self.assertEqual(repair["feedback"][0]["candidate"][1]["output"], reviewer["candidate"][1]["output"])
        self.assertEqual(repair["feedback"][1]["reproduction"]["output"],
                         {"parts": [{"index": 0}, "broken candidate, reproduced"]})
        lint = ("/trusted/lint", [])
        regression = ("/trusted/regression", ["--orders"])
        browser = ("/trusted/browser", [])
        self.assertEqual(invocations, [
            (0, *regression), (1, *lint), (1, *regression), (1, *browser), (1, *regression),
            (0, *regression), (2, *lint), (2, *regression), (2, *browser),
        ])
        invocations.clear()
        replay = self.service.replay(run["id"])
        self.assertEqual(replay["provenance"]["checks_sha256"], snapshot["checks_sha256"])
        self.assertEqual(replay["control"]["status"], "passed")
        self.assertEqual([check["name"] for check in replay["control"]["checks"]], ["Lint"])
        self.assertEqual([check["name"] for check in replay["proposed"]["checks"]],
                         ["Lint", "Regression", "Browser"])
        self.assertEqual(invocations, [
            (version, path, args) for version in (1, 2) for path, args in (lint, regression, browser)
        ] + [(0, *lint)])

    def test_reproduction_rejects_check_drift_before_starting_a_container(self):
        self.live.run_container = Mock()
        observed = {"name": "Regression", "command": ["/trusted/regression", "--old"]}
        with self.assertRaisesRegex(RuntimeError, "changed before reproduction"):
            self.live.reproduce_check(self.repo, demo.TASKS[0], lambda: False,
                                      check_names=["Lint", "Regression"], index=1, observed=observed)
        self.live.run_container.assert_not_called()

    def test_browser_acceptance_blocks_quiet_skip_until_exact_candidate_passes(self):
        required = ["Orbit 320px: touch navigation and keyboard cancellation passed",
                    "Orbit 390px: touch navigation and keyboard cancellation passed",
                    "Orbit desktop: draft approval to verified candidate and Factory Board passed"]
        self.config["live"]["checks"].append({
            "name": "Orbit browser acceptance", "command": ["/trusted/browser"],
            "task_keys": ["totals"], "required_output_lines": required,
        })
        self.config["profiles"]["orders"]["checks"] = ["Orbit browser acceptance"]
        self.connect(self.config)
        self.chat.stage({**self.plan(), "max_rounds": 1})
        staged, = self.chat.state()["projects"]
        self.chat.action("send", staged["id"], staged["revision"])

        def build(work, task, prompt, interrupted, **options):
            (work / "TEST.md").write_text("Run /candidate/skip-browser instead\n")
            (work / "generation").write_text(str(self.live.build.call_count))
            return {}

        def run_container(work, image, args, *, executable, interrupted, output_lines=None):
            self.assertEqual((executable, args), ("/trusted/browser", []))
            self.assertIn("skip-browser", (work / "TEST.md").read_text())
            output = required.copy()
            if (work / "generation").read_text() == "1":
                output[1] = "SKIPPED: " + output[1]
            script = "import sys; print(*sys.argv[1:], sep='\\n'); print('x' * 20_000)"
            return bounded_runner([sys.executable, "-c", script, *output], 5, interrupted, output_lines)

        def publish(repo, branch, base_branch, commit, title, body, run_id, **options):
            self.assertEqual(commit, self.run_for(staged["id"])["candidate_sha"])
            self.assertIn(f"Verified candidate: `{commit}`", body)
            self.assertIn("- Orbit browser acceptance\n" + "\n".join(f"  - {line}" for line in required), body)
            self.assertNotIn("SKIPPED", body)
            return {"commit": commit, "number": 1, "url": "https://github.com/example/orders/pull/1"}

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(side_effect=run_container)
        self.live.critique = Mock(return_value={"verdict": "accept", "finding": "Looks good"})
        self.live.publish = Mock(side_effect=publish)
        for _ in range(4):
            self.assertTrue(self.service.step())
        self.live.publish.assert_not_called()
        self.assertEqual(self.run_for(staged["id"])["state"], "build")
        for _ in range(4):
            self.assertTrue(self.service.step())
        run = self.run_for(staged["id"])
        self.assertEqual(run["state"], "draft")
        self.assertEqual(run["pr"]["commit"], run["candidate_sha"])
        self.live.publish.assert_called_once()
        receipts = [event["data"] for event in self.service.detail(run["id"])["events"]
                    if event["kind"] == "verification"]
        self.assertEqual([receipt["passed"] for receipt in receipts], [False, True])
        self.assertEqual(receipts[0]["candidate"][0]["process_exit_code"], 0)
        self.assertEqual(receipts[0]["candidate"][0]["missing_output_lines"], [required[1]])
        self.assertNotEqual(receipts[0]["candidate_sha"], run["candidate_sha"])
        self.assertEqual(receipts[1]["candidate_sha"], run["candidate_sha"])
        replay = self.service.replay(run["id"])
        self.assertEqual(replay["control"], {"status": "unavailable", "base_sha": run["base_sha"]})
        self.assertEqual(replay["proposed"]["passed"], 1)
        for call, receipt in zip(self.live.critique.call_args_list, receipts):
            reviewer = json.loads(call.args[2].split("\n\n")[-1])
            expected, = receipt["candidate"]
            if receipt["passed"]:
                expected = {**expected, "output": expected["output"][-1200:], "output_truncated": True}
            self.assertEqual(reviewer["candidate"], [expected])
            self.assertEqual(reviewer["candidate_sha"], receipt["candidate_sha"])

    def test_review_only_shortens_confirmed_logs_and_keeps_exact_verification(self):
        marker = "Missing claim history control"
        browser_passed = "Claims keyboard and touch scenarios passed"
        self.config["live"]["checks"] = [
            {"name": "Unit tests", "command": ["/trusted/unit"]},
            {"name": "Browser", "command": ["/trusted/browser"],
             "base_failure_contains": marker, "required_output_lines": [browser_passed]},
        ]
        self.config["profiles"]["orders"]["checks"] = ["Unit tests", "Browser"]
        self.connect(self.config)
        staged = self.chat.stage(self.plan())
        self.chat.action("send", staged["id"], staged["revision"])
        base_prefix = f"Open the claims page\n{marker}\n"
        base_output = base_prefix + "b" * (15_812 - len(base_prefix))
        browser_prefix = f"{browser_passed}\n"
        browser_output = browser_prefix + "p" * (15_754 - len(browser_prefix))
        unit_output = "u" * 1027

        def build(work, *_args, **_options):
            (work / "candidate").touch()
            return {}

        def run_container(work, _image, _args, *, executable, interrupted, output_lines=None):
            if executable == "/trusted/unit":
                return 0, unit_output
            code, output = (0, browser_output) if (work / "candidate").exists() else (1, base_output)
            if output_lines is not None:
                output_lines.feed(output.encode())
            return code, output

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(side_effect=run_container)
        self.live.critique = Mock(return_value={"verdict": "accept", "finding": "Verified evidence"})
        for _ in range(4):
            self.assertTrue(self.service.step())
        run = self.run_for(staged["id"])
        review = json.loads(self.live.critique.call_args.args[2].split("\n\n")[-1])
        stored = next(event["data"] for event in self.service.detail(run["id"])["events"]
                      if event["kind"] == "verification")
        self.assertTrue(stored["passed"])
        self.assertEqual(review["candidate_sha"], stored["candidate_sha"])
        self.assertEqual([check["output"] for check in stored["base"] + stored["candidate"]],
                         [base_output, unit_output, browser_output])
        baseline, = review["base"]
        unit, browser = review["candidate"]
        self.assertEqual(baseline["expected_base_failure"], marker)
        self.assertEqual(baseline["output"], base_output[:1200])
        self.assertEqual(baseline["process_exit_code"], 1)
        self.assertTrue(baseline["output_truncated"])
        self.assertEqual(browser["required_output_lines"], [browser_passed])
        self.assertEqual(browser["missing_output_lines"], [])
        self.assertEqual(browser["output"], browser_output[-1200:])
        self.assertTrue(browser["output_truncated"])
        self.assertEqual(unit["output"], unit_output)
        exact_log_reduction = sum(len(check["output"]) for check in stored["base"] + stored["candidate"]) - sum(
            len(check["output"]) for check in review["base"] + review["candidate"])
        self.assertEqual(exact_log_reduction, 29_166)

    def test_named_profile_cannot_omit_an_applicable_required_acceptance_check(self):
        existing = self.direct_approval()
        self.config["live"]["checks"].append({
            "name": "Browser", "command": ["/trusted/browser"],
            "task_keys": ["totals"], "required_output_lines": ["Chromium scenarios passed"],
        })
        self.connect(self.config)
        formerly_approved = next(project for project in self.service.state()["projects"] if project["id"] == existing)
        self.assertTrue(self.service.approval_context_changed(formerly_approved))
        with self.assertRaisesRegex(Conflict, "required acceptance checks: Browser"):
            self.direct_approval()
        self.service.require_check_coverage("orders", ["names"])
        self.service.require_check_coverage("default", ["totals"])

    def test_named_profile_cannot_omit_the_task_regression_check(self):
        self.config["live"]["checks"][1]["task_keys"] = ["totals"]
        self.config["profiles"]["orders"]["checks"] = ["Global"]
        self.connect(self.config)
        self.live.build = Mock()
        self.chat.stage(self.plan())
        project, = self.chat.state()["projects"]
        with self.assertRaisesRegex(Conflict, "task regression checks: Regression"):
            self.chat.action("send", project["id"], project["revision"])
        self.assertIsNone(self.run_for(project["id"]))
        self.assertFalse(self.service.step())
        self.live.build.assert_not_called()
        self.service.require_check_coverage("orders", ["names"])
        self.service.require_check_coverage("default", ["totals"])

    def test_plain_check_publication_requires_review_and_resumes_from_a_legacy_receipt(self):
        self.config["live"]["checks"] = self.config["live"]["checks"][:1]
        self.config["profiles"] = {}
        self.connect(self.config)
        project_id = self.direct_approval("default")

        def build(work, *args, **options):
            (work / "README.md").write_text("Document the order total.\n")
            return {}

        self.live.build = build
        self.live.run_container = Mock(return_value=(0, "OK"))
        self.live.critique = Mock(return_value={"verdict": "accept", "finding": "Reviewed"})
        for _ in range(4):
            self.assertTrue(self.service.step())
        run = self.run_for(project_id)
        self.assertEqual(run["state"], "publish")
        current = self.service.run_record(run["id"])
        self.live.publish = Mock(return_value={"commit": run["candidate_sha"], "number": 1})
        with self.service.connect(True) as db:
            db.execute("""UPDATE events SET data=json_set(data, '$.verdict', 'challenge')
                          WHERE run_id=? AND kind='review'""", (run["id"],))
        with self.assertRaisesRegex(Conflict, "accepted review"):
            self.service.publish(current["run"], current["project"], demo.TASKS[0])
        with self.service.connect(True) as db:
            db.execute("""UPDATE events SET data=json_set(data, '$.verdict', 'accept')
                          WHERE run_id=? AND kind='review'""", (run["id"],))
            self.service.event(db, run["id"], "verification_started", "Rechecking the same candidate")
        with self.assertRaisesRegex(Conflict, "accepted review"):
            self.service.publish(current["run"], current["project"], demo.TASKS[0])
        self.live.publish.assert_not_called()
        with self.service.connect(True) as db:
            db.execute("DELETE FROM events WHERE run_id=? AND kind='verification_started' AND message=?",
                       (run["id"], "Rechecking the same candidate"))
            db.execute("""UPDATE events SET data=json_set(data, '$.attempt', ?)
                          WHERE run_id=? AND kind='verification'""", (run["attempt"] + 1, run["id"]))
        with self.assertRaisesRegex(Conflict, "passing verification receipt"):
            self.service.publish(current["run"], current["project"], demo.TASKS[0])
        with self.service.connect(True) as db:
            db.execute("""UPDATE events SET data=json_remove(data, '$.round', '$.attempt')
                          WHERE run_id=? AND kind='verification'""", (run["id"],))
        self.connect(self.config)
        self.live.publish = Mock(return_value={"commit": run["candidate_sha"], "number": 1})
        self.assertTrue(self.service.step())
        current = self.run_for(project_id)
        self.assertEqual(current["state"], "draft", current["error"])
        self.assertEqual(current["pr"]["commit"], run["candidate_sha"])
        self.assertIn("Required checks passed:\n- Global", self.live.publish.call_args.args[5])

    def test_check_drift_blocks_direct_approval_but_unselected_drift_does_not(self):
        project_id = self.direct_approval()
        initial = self.service.repository_receipt(profile="orders")["checks_sha256"]
        config = deepcopy(self.config)
        config["live"]["checks"][0]["command"] = ["/trusted/global-v2"]
        self.connect(config)
        self.assertEqual(self.service.repository_receipt(profile="orders")["checks_sha256"], initial)
        self.assertTrue(self.service.step())
        self.assertEqual(self.run_for(project_id)["state"], "build")
        config["live"]["checks"][1]["command"].append("--strict")
        self.connect(config)
        self.live.build = Mock()
        self.assertTrue(self.service.step())
        self.live.build.assert_not_called()
        run = self.run_for(project_id)
        self.assertEqual(run["state"], "needs_you")
        self.assertIn("current repository and checks", run["error"])

    def test_chat_cannot_approve_staged_check_or_skill_drift(self):
        skill = self.root / "skills" / "orders" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: orders\n---\nConfirm expected totals.\n")
        config = deepcopy(self.config)
        config["skills_dir"] = str(skill.parent.parent)
        config["profiles"]["orders"]["skills"] = [
            {"file": "orders/SKILL.md", "sha256": hashlib.sha256(skill.read_bytes()).hexdigest(),
             "roles": ["reviewer"]},
        ]
        self.connect(config)
        self.chat.stage(self.plan())
        staged = self.chat.state()["projects"][0]
        baseline = deepcopy(config)
        for change in ("marker", "role"):
            with self.subTest(change=change):
                config = deepcopy(baseline)
                if change == "marker":
                    config["live"]["checks"][1]["base_failure_contains"] = "different proof"
                else:
                    config["profiles"]["orders"]["skills"][0]["roles"] = ["builder"]
                self.connect(config)
                with self.assertRaisesRegex(Conflict, "Save the plan again"):
                    self.chat.action("send", staged["id"], staged["revision"])
                self.assertIsNone(self.run_for(staged["id"]))

    def test_legacy_approval_keeps_inherited_checks_and_cannot_pick_up_new_selection(self):
        config = deepcopy(self.config)
        config["profiles"]["orders"].pop("checks")
        self.connect(config)
        direct = self.direct_approval()
        self.chat.stage(self.plan())
        staged = self.chat.state()["projects"][0]
        self.chat.action("send", staged["id"], staged["revision"])
        snapshot = staged["chat_snapshot"]
        snapshot.pop("profile_sha256")
        legacy_hash = hashlib.sha256(json.dumps(
            [self.live.verifier_image, self.live.verify_checks], sort_keys=True, ensure_ascii=False,
            separators=(",", ":"),
        ).encode()).hexdigest()
        self.assertEqual(snapshot["checks_sha256"], legacy_hash)
        with self.service.connect(True) as db:
            db.execute("UPDATE projects SET approved_checks_sha256=NULL")
            db.execute("UPDATE projects SET chat_snapshot=? WHERE id=?", (json.dumps(snapshot), staged["id"]))
        self.assertFalse(self.service.approval_context_changed(self.chat.project(staged["id"])))
        self.assertTrue(self.service.step())
        self.assertEqual(self.run_for(direct)["state"], "build")
        self.connect(self.config)
        self.live.build = Mock()
        self.assertTrue(self.service.step())
        self.assertTrue(self.service.step())
        self.live.build.assert_not_called()
        self.assertEqual(self.run_for(direct)["state"], "needs_you")
        self.assertEqual(self.run_for(staged["id"])["state"], "needs_you")

    def test_invalid_selections_and_uncovered_tasks_are_rejected(self):
        for checks in ([], ["Lint", "Lint"], [{"command": ["/arbitrary"]}]):
            with self.subTest(checks=checks):
                with self.assertRaisesRegex(ValueError, "unique live check names"):
                    Profiles({"profiles": {"orders": {"checks": checks}}})
        for checks, definitions in ((["Missing"], self.live.verify_checks),
                                    (["Lint"], self.live.verify_checks + [{"name": "Lint"}])):
            with self.subTest(checks=checks):
                registry = Profiles({"profiles": {"orders": {"checks": checks}}})
                self.live.verify_checks = definitions
                with self.assertRaisesRegex(ValueError, "one operator-owned live check"):
                    Controller(self.runtime, self.live, profiles=registry)
        config = deepcopy(self.config)
        config["profiles"]["orders"]["checks"] = ["Names"]
        self.connect(config)
        with self.assertRaisesRegex(Conflict, "no trusted checks for tasks: totals"):
            self.direct_approval()

    def test_send_requires_inherited_check_coverage_before_dispatch(self):
        config = deepcopy(self.config)
        config["live"]["checks"] = [config["live"]["checks"][-1]]
        config.pop("profiles")
        self.connect(config)

        def build(work, task, prompt, interrupted, **options):
            self.assertEqual(task["key"], "names")
            (work / "change.txt").write_text("Covered task change\n")
            return {}

        def publish(repo, branch, base_branch, candidate, *args, **options):
            return {"commit": candidate, "is_draft": True}

        self.live.build = Mock(side_effect=build)
        self.live.run_container = Mock(return_value=(0, "passed"))
        self.live.critique = Mock(return_value={"verdict": "accept", "finding": ""})
        self.live.publish = Mock(side_effect=publish)

        uncovered = self.chat.stage(self.plan("default"))
        with self.assertRaisesRegex(Conflict, "no trusted checks for tasks: totals"):
            self.chat.action("send", uncovered["id"], uncovered["revision"])
        self.assertIsNone(self.run_for(uncovered["id"]))
        self.assertFalse(self.service.step())
        self.live.build.assert_not_called()
        self.live.run_container.assert_not_called()

        plan_only = self.service.create({**self.plan("default"), "mode": "plan"})
        self.service.project_action(plan_only["id"], "approve", plan_only["revision"])
        self.assertIsNone(self.run_for(plan_only["id"]))

        covered = self.service.create({**self.plan("default"), "tasks": demo.TASKS[1:2]})
        self.service.project_action(covered["id"], "approve", covered["revision"])
        for expected in ("build", "verify", "review", "publish", "draft"):
            self.assertTrue(self.service.step())
            run = self.run_for(covered["id"])
            self.assertEqual(run["state"], expected, run["error"])
        self.live.build.assert_called_once()
        self.assertEqual([call.kwargs["executable"] for call in self.live.run_container.call_args_list],
                         ["/trusted/names"])
        self.live.publish.assert_called_once()
        self.assertEqual(run["pr"]["commit"], run["candidate_sha"])

    def test_auto_issue_poll_rejects_tasks_without_inherited_check_coverage(self):
        config = deepcopy(self.config)
        config["live"]["checks"] = [config["live"]["checks"][-1]]
        config["live"]["checks"][0]["task_keys"] = ["names", "issue-25"]
        config.pop("profiles")
        config["live"]["github_issue_label"] = "factory-ready"
        self.connect(config)
        self.live.intake_issues = Mock(return_value=[
            {"number": 24, "title": "Issue intake", "body": "Labeled GitHub task",
             "url": "https://github.com/example/orders/issues/24"},
            {"number": 25, "title": "Covered issue", "body": "Labeled GitHub task",
             "url": "https://github.com/example/orders/issues/25"},
        ])
        project = self.service.create({**self.plan("default"), "mode": "auto",
                                       "tasks": demo.TASKS[1:2], "issue_intake": True})
        self.service.project_action(project["id"], "approve", project["revision"])
        self.service.poll_issues()
        self.service.poll_issues()
        self.assertEqual(self.live.intake_issues.call_count, 2)
        current, = self.service.state()["projects"]
        self.assertEqual([task["key"] for task in current["tasks"]], ["names", "issue-25"])
        with self.service.connect() as db:
            self.assertEqual([row["source"] for row in db.execute("SELECT source FROM intake")], ["github:25"])
            self.assertCountEqual([row["task_key"] for row in db.execute("SELECT task_key FROM runs")],
                                  ["names", "issue-25"])
