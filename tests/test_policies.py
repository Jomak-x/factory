"""Policy approval, inheritance, and the boundaries that can write a draft."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from evidence_fixture import write_screenshot

from factory import change_evidence, demo
from factory.app import make_app
from factory.engine import Controller, deadline
from factory.gitops import Interrupted, git
from factory.live import FactoryLive
from factory.omnigent_runner import CodexTurnDeadline, FencedCodexTurnDeadline


CHAT = "a" * 32
SCOPE = "native:owner-project"
PLAN = {"title": "Order totals", "goal": "Preserve non-empty totals", "mode": "pr"}
HEAD, BASE = "b" * 40, "c" * 40
RULE = {"name": "Factory CI", "app_id": 99}


class PolicyTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        config = json.loads((Path(__file__).resolve().parents[1] / "profiles.example.json").read_text())
        config["skills_dir"] = str(Path(__file__).resolve().parents[1] / "skills")
        self.client = self.enterContext(TestClient(make_app(root, config=config, worker=False)))
        self.service = self.client.app.state.service
        self.service.demo_delay = 0

    def save(self, scope, settings, revision=0):
        result = self.client.patch("/api/policies", json={
            "scope": scope, "revision": revision, "settings": settings,
        })
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def chat(self, action, scope=SCOPE, **body):
        return self.client.post(f"/api/factory-chat/{CHAT}", json={"action": action, **body},
                                headers={"X-Factory-Policy-Scope": scope})

    def staged(self, **options):
        response = self.chat("stage", plan={**PLAN, **options})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["projects"][0]

    def send(self, project):
        return self.chat("send", project_id=project["id"], revision=project["revision"])

    def advance(self):
        for _ in range(30):
            if not self.service.step():
                break

    def current_run(self):
        return self.chat("state").json()["projects"][0]["tasks"][0]["run"]

    def test_policy_uses_real_project_scope_and_pins_multiple_skills_and_limits(self):
        global_state = self.save("global", {"max_minutes": 10, "max_tasks": 1})
        skills = [key for key, skill in global_state["skills"].items()
                  if skill["name"] in {"dependency-planning", "evidence-first"}]
        self.assertEqual(len(skills), 2)
        self.save(SCOPE, {"max_tasks": None, "skills": skills})
        project = self.staged(max_minutes=100, max_tasks=20)
        self.assertEqual((project["max_tasks"], project["max_minutes"]), (0, 10))
        self.assertEqual(project["policy_snapshot"]["skills"], skills)
        wrong_scope = self.chat("send", scope="native:another", project_id=project["id"], revision=1)
        self.assertEqual(wrong_scope.status_code, 409)
        direct = self.client.post(f"/api/projects/{project['id']}/action", json={"action": "approve", "revision": 1})
        self.assertEqual(direct.status_code, 409)
        self.assertEqual(self.send(project).status_code, 200)
        exceeded = self.chat("renew", project_id=project["id"], minutes=11)
        self.assertEqual(exceeded.status_code, 409)
        with self.service.connect() as db:
            row = self.service.row(db, "projects", project["id"])
        for role in ("builder", "reviewer", "planner"):
            self.assertTrue(self.service.review_instructions(row, role).strip())

    def test_policy_change_invalidates_the_plan_and_preserves_unlimited_values(self):
        self.save(SCOPE, {"max_minutes": None, "max_tasks": None, "publish": "ask"})
        project = self.staged()
        self.save(SCOPE, {"max_minutes": None, "max_tasks": None, "publish": "auto"}, revision=1)
        self.assertEqual(self.send(project).status_code, 409)
        restaged = self.chat("stage", plan=PLAN, project_id=project["id"], revision=1)
        self.assertEqual(restaged.status_code, 200, restaged.text)
        approved = self.send(restaged.json()["projects"][0])
        self.assertEqual(approved.status_code, 200, approved.text)
        with self.service.connect() as db:
            self.assertEqual(deadline(self.service.row(db, "projects", project["id"])), float("inf"))
        self.assertIsNone(self.client.get("/api/state").json()["projects"][0]["deadline_at"])

    def test_older_chat_plan_can_be_approved_under_the_same_effective_policy(self):
        def legacy_plan():
            staged = self.client.post(f"/api/factory-chat/{CHAT}", json={"action": "stage", "plan": PLAN})
            self.assertEqual(staged.status_code, 200, staged.text)
            return staged.json()["projects"][0]

        self.assertEqual(self.send(legacy_plan()).status_code, 200)
        unchanged = legacy_plan()
        self.save(SCOPE, {"max_minutes": 12})
        self.assertEqual(self.send(unchanged).status_code, 409)

    def test_registered_skill_is_saved_and_injected_only_for_selected_roles(self):
        builtins = self.client.get("/api/policies").json()["skills"]
        planning = next(skill for skill in builtins.values() if skill["name"] == "dependency-planning")
        self.assertIn("put prerequisites first", planning["description"])
        body = {"name": "release-notes", "description": "Ask for a user-facing release note.",
                "roles": ["reviewer"], "instructions": "Name the user-visible change in one sentence."}
        response = self.client.post("/api/policies/skills", json=body)
        self.assertEqual(response.status_code, 201, response.text)
        skills = response.json()["skills"]
        key, = set(skills) - set(builtins)
        self.assertEqual(response.json()["skill_id"], key)
        self.assertNotIn("content", skills[key])
        self.assertEqual(self.client.post("/api/policies/skills", json=body).json()["skills"], skills)
        changed = self.client.post("/api/policies/skills", json={**body, "instructions": "Different instructions"})
        self.assertEqual(changed.status_code, 409)
        details = self.client.post("/api/policies/skill-details", json={"id": key})
        self.assertIn(body["instructions"], details.json()["content"])
        self.save("global", {"skills": [key]})
        project = self.staged()
        preview = project["chat_snapshot"]["approval_preview"]["skills"]
        self.assertEqual(preview, [{"name": "release-notes", "roles": ["reviewer"], "digest": skills[key]["digest"]}])
        self.assertEqual(self.send(project).status_code, 200)
        sent = self.chat("state").json()["projects"][0]
        self.assertEqual(sent["approved_profile"]["skills"], preview)
        self.assertIn(body["instructions"], self.service.review_instructions(project, "reviewer"))
        self.assertEqual(self.service.review_instructions(project, "builder"), "")
        reopened = Controller(self.service.root)
        self.addCleanup(reopened.telemetry.close)
        self.assertEqual(reopened.policy_skill(key), details.json())

    def test_skill_edits_keep_pinned_instructions_and_can_replace_profile_defaults(self):
        skills = self.client.get("/api/policies").json()["skills"]
        original, = [key for key, skill in skills.items() if skill["name"] == "evidence-first"]
        self.save("global", {"skills": [original]})
        pinned = self.staged(profile="evidence-first")
        self.assertEqual(self.send(pinned).status_code, 200)
        edit = {"edit_of": original, "name": "evidence-first", "description": "Cite the check that proved the fix.",
                "roles": ["reviewer"], "instructions": "List one failing check and its result after the fix."}
        response = self.client.post("/api/policies/skills", json=edit)
        self.assertEqual(response.status_code, 201, response.text)
        version = response.json()["skill_id"]
        record = response.json()["skills"][version]
        self.assertEqual((record["original_id"], record["version"]), (original, 2))
        self.assertEqual(self.client.post("/api/policies/skills", json=edit).json()["skill_id"], version)
        self.assertEqual(response.json()["global"]["settings"]["skills"], [original])
        draft = self.staged(profile="evidence-first")
        self.save(SCOPE, {"skills": [version]})
        result = self.chat("stage", plan={**PLAN, "profile": "evidence-first"}, project_id=draft["id"],
                           revision=draft["revision"])
        self.assertEqual(result.status_code, 200, result.text)
        updated = next(project for project in result.json()["projects"] if project["id"] == draft["id"])
        self.assertEqual(updated["policy_snapshot"]["skills"], [version])
        preview = updated["chat_snapshot"]["approval_preview"]["skills"]
        selected, = [skill for skill in preview if skill["name"] == "evidence-first"]
        self.assertEqual(selected, {"name": "evidence-first", "roles": ["reviewer"],
                                    "digest": record["digest"], "version": 2})
        self.assertIn(edit["instructions"], self.service.review_instructions(updated, "reviewer"))
        self.assertNotIn("Tie each claim", self.service.review_instructions(updated, "reviewer"))
        self.assertEqual(self.service.review_instructions(updated, "builder"), "")
        self.assertIn("Tie each claim", self.service.review_instructions(pinned, "builder"))

    def test_fenced_builder_failure_hands_back_its_checkpoint_on_takeover(self):
        project = self.staged()
        self.assertEqual(self.send(project).status_code, 200)
        self.assertTrue(self.service.step())
        run_id = self.current_run()["id"]
        with self.service.connect() as db:
            approved = self.service.row(db, "projects", project["id"])
            run = self.service.row(db, "runs", run_id)

        def failed_build(work, *_args, **_options):
            (work / "notes.txt").write_text("Fenced partial work\n")
            raise FencedCodexTurnDeadline("The Factory Codex turn reached its time limit.")

        self.service.live = SimpleNamespace(omnigent=True, build=failed_build)
        self.service.build(run, approved, project["tasks"][0])
        self.service.live = None
        paused = self.current_run()
        self.assertEqual((paused["state"], paused["attempt"]), ("needs_you", run["attempt"]))
        failure, = (event for event in paused["events"] if event["kind"] == "error")
        self.assertEqual(failure["message"], "The Factory Codex turn reached its time limit. "
                         "Partial changes were saved. Choose Take over to recover them.")
        self.assertEqual(failure["data"]["reason"], "turn_deadline")

        self.service.run_action(run_id, "takeover")
        self.assertTrue(self.service.step())
        self.assertEqual(self.current_run()["state"], "taken_over")
        workspace = self.service.takeover_path(run_id, run["attempt"])
        self.assertEqual((workspace / "notes.txt").read_text(), "Fenced partial work\n")

    def test_deadline_without_handoff_keeps_only_the_earlier_saved_changes(self):
        self.assert_deadline_without_handoff(retained=True)

    def test_deadline_without_handoff_or_checkpoint_reports_no_recovered_changes(self):
        self.assert_deadline_without_handoff(retained=False)

    def assert_deadline_without_handoff(self, *, retained):
        project = self.staged()
        self.assertEqual(self.send(project).status_code, 200)
        self.assertTrue(self.service.step())
        run_id = self.current_run()["id"]
        with self.service.connect() as db:
            approved = self.service.row(db, "projects", project["id"])
            run = self.service.row(db, "runs", run_id)
        checkpoint = None
        if retained:
            with TemporaryDirectory(dir=self.service.root) as temporary:
                work = Path(temporary) / "builder"
                self.service.worktree(work, run["base_sha"])
                (work / "notes.txt").write_text("Earlier validated edits\n")
                checkpoint = self.service.save_checkpoint(work, run, "fixture")
            self.service.update(run, "budget_checkpoint", "Previously saved work", workspace_sha=checkpoint,
                                stage="build", attempt=run["attempt"], round=run["round"],
                                base_sha=run["base_sha"], candidate_sha=run["candidate_sha"])

        def timed_out(work, *_args, **_options):
            self.assertEqual(git(work, "rev-parse", "HEAD"), checkpoint or run["base_sha"])
            (work / "untrusted.txt").write_text("Never handed back by the managed runner\n")
            raise CodexTurnDeadline("The Factory Codex turn reached its time limit.")

        self.service.live = SimpleNamespace(omnigent=True, build=timed_out)
        with patch.object(self.service, "save_checkpoint") as save:
            self.service.build(run, approved, project["tasks"][0])
        save.assert_not_called()
        self.service.live = None
        paused = self.current_run()
        self.assertEqual(paused["state"], "needs_you")
        failure, = (event for event in paused["events"] if event["kind"] == "error")
        self.assertEqual(failure["data"]["reason"], "turn_deadline")
        self.assertIn("No new workspace edits were recovered.", failure["message"])
        self.assertEqual(failure["data"].get("workspace_sha"), checkpoint)
        self.assertEqual("Take over" in failure["message"], retained)
        if retained:
            self.service.run_action(run_id, "takeover")
            self.assertTrue(self.service.step())
            workspace = self.service.takeover_path(run_id, run["attempt"])
            self.assertEqual(git(workspace, "rev-parse", "HEAD"), checkpoint)
            self.assertFalse((workspace / "untrusted.txt").exists())

    def test_expired_build_resumes_its_saved_edits_after_an_explicit_extension(self):
        self.save(SCOPE, {"max_minutes": 10})
        project = self.staged()
        self.assertEqual(self.send(project).status_code, 200)
        self.assertTrue(self.service.step())
        task = project["tasks"][0]
        run_id = self.current_run()["id"]
        with self.service.connect() as db:
            approved = self.service.row(db, "projects", project["id"])
            run = self.service.row(db, "runs", run_id)

        def interrupted_build(work, _task, _prompt, check, **options):
            (work / "notes.txt").write_text("Work retained from the first window\n")
            with self.service.connect(True) as db:
                db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (project["id"],))
            self.assertTrue(check())
            self.assertTrue(options["capture_interrupted"]())
            raise Interrupted()

        self.service.live = SimpleNamespace(omnigent=True, build=interrupted_build)
        with self.assertRaises(Interrupted):
            self.service.build(run, approved, task)
        self.service.live = None
        self.assertTrue(self.service.step())
        paused = self.current_run()
        self.assertEqual(paused["state"], "needs_you")
        checkpoint = next(event for event in paused["events"] if event["kind"] == "budget_checkpoint")
        self.assertEqual(self.client.post(f"/api/runs/{run['id']}/action", json={"action": "retry"}).status_code, 409)
        extended = self.chat("renew", project_id=project["id"], minutes=20, only_if_expired=True)
        self.assertEqual(extended.status_code, 200, extended.text)
        current = extended.json()["projects"][0]
        resumed = current["tasks"][0]["run"]
        self.assertEqual((current["max_minutes"], resumed["state"], resumed["attempt"]), (20, "build", run["attempt"]))
        self.assertEqual(self.chat("renew", project_id=project["id"], minutes=20, only_if_expired=True).status_code, 409)

        def finish_build(work, _task, prompt, _check, **options):
            self.assertIn(checkpoint["data"]["workspace_sha"], prompt)
            self.assertEqual((work / "notes.txt").read_text(), "Work retained from the first window\n")
            (work / "notes.txt").write_text("Work retained from the first window\nFinished\n")
            return {}

        self.service.live = SimpleNamespace(build=finish_build)
        with self.service.connect() as db:
            current = self.service.row(db, "projects", project["id"])
            resumed = self.service.row(db, "runs", run["id"])
        self.service.build(resumed, current, task)
        self.service.live = None
        candidate = self.current_run()
        self.assertEqual(candidate["state"], "verify")
        self.assertIn("Work retained from the first window", git(self.service.repo, "show", f"{candidate['candidate_sha']}:notes.txt"))

    def test_removed_change_rules_are_ignored_when_reading_a_saved_policy(self):
        with self.service.connect(True) as db:
            db.execute("INSERT INTO send_off_policies VALUES (?,?,?)", (SCOPE, 2, json.dumps({
                "max_minutes": 12, "change_rules": [{"name": "Old rules"}], "ui_screenshots": False,
            })))
        result = self.client.get("/api/policies").json()
        self.assertEqual(result["overrides"][SCOPE], {"revision": 2, "settings": {"max_minutes": 12}})
        self.assertEqual(self.staged()["policy_snapshot"], {"max_minutes": 12})

    def test_backend_draft_requires_a_diagram_without_a_policy(self):
        project = self.staged()
        self.assertEqual(self.send(project).status_code, 200)
        for _ in range(20):
            run = self.current_run()
            if run["state"] == "review" and run["round"] == 2:
                break
            self.assertTrue(self.service.step())
        self.assertEqual(run["state"], "review")
        self.service.live = SimpleNamespace(critique=Mock())
        with self.service.connect() as db:
            stored_run = self.service.row(db, "runs", run["id"])
            plan = self.service.row(db, "projects", project["id"])
        self.service.review(stored_run, plan, plan["tasks"][0])
        self.service.live.critique.assert_not_called()
        self.service.live = None
        run = self.current_run()
        self.assertEqual(run["state"], "needs_you")
        self.assertIsNone(run["pr"])
        blocked, = [event for event in run["events"] if event["kind"] == "delivery_evidence"]
        self.assertIn("architecture.mmd", blocked["message"])
        self.service.run_action(run["id"], "takeover")
        self.assertTrue(self.service.step())
        retained = self.service.takeover_path(run["id"])
        diagram = retained / change_evidence.attachment_paths(run["id"])["architecture.mmd"]
        diagram.parent.mkdir(parents=True)
        diagram.write_text("flowchart LR\n  Request --> OrderTotal\n")
        self.service.run_action(run["id"], "reverify")
        self.advance()
        self.assertEqual(self.current_run()["state"], "draft")
        self.assertNotEqual(self.current_run()["candidate_sha"], run["candidate_sha"])

    def test_ui_scope_does_not_follow_checkout_symlinks(self):
        with TemporaryDirectory() as root:
            work, outside = Path(root) / "work", Path(root) / "outside"
            work.mkdir()
            (outside / "components").mkdir(parents=True)
            (work / "frontend").symlink_to(outside, target_is_directory=True)
            for path in ("frontend", "frontend/components", "frontend/proposed"):
                with self.subTest(path=path):
                    self.assertFalse(change_evidence.builder_scope_includes_ui(work, [path]))

    def test_native_overlay_evidence_follows_changed_targets(self):
        def section(path, value):
            return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+{value}\n"

        with TemporaryDirectory() as root:
            repo = Path(root)
            git(repo, "init")
            overlay = repo / change_evidence.NATIVE_UI_PATCH
            overlay.parent.mkdir(parents=True)
            backend = section("server/dispatch.py", "original")
            ui = section("web/app.tsx", "original")
            overlay.write_text(backend + ui)
            git(repo, "add", ".")
            git(repo, "commit", "-m", "Base overlay")
            run = {"id": "fixture", "base_sha": git(repo, "rev-parse", "HEAD")}
            attachments = change_evidence.attachment_paths(run["id"])
            changed_backend = backend.replace("original", "changed")
            changed_ui = ui.replace("original", "changed")
            for candidate, missing in (
                (changed_backend + ui, ["architecture.mmd"]),
                (backend + changed_ui, ["after.png"]),
                (changed_backend + changed_ui, ["after.png", "architecture.mmd"]),
                (backend, ["after.png"]),
                (backend + ui + section("tests/test_routes.py", "test"), []),
                (backend + ui.replace("@@ -1 +1 @@", "@@ -1 +1,10 @@"), ["after.png"]),
                ("unreadable overlay\n", ["after.png"]),
            ):
                with self.subTest(missing=missing):
                    overlay.write_text(candidate)
                    git(repo, "commit", "-am", "Candidate overlay")
                    run["candidate_sha"] = git(repo, "rev-parse", "HEAD")
                    evidence = change_evidence.inspect_evidence(repo, run)
                    self.assertEqual(evidence["missing"] if evidence else [], [attachments[name] for name in missing])

    def test_overlay_section_requires_consistent_file_headers(self):
        target = b"notes.txt"
        start = b"diff --git a/notes.txt b/notes.txt\n"
        for old, new in ((b"a/other.txt", b"b/notes.txt"), (b"a/notes.txt", b"b/other.txt")):
            raw = start + b"--- " + old + b"\n+++ " + new + b"\n@@ -1 +1 @@\n-old\n+new\n"
            with (self.subTest(old=old, new=new),
                  patch.object(change_evidence, "evidence_blob", return_value=raw),
                  patch.object(change_evidence, "git_prefix", return_value=(b"1\t1\t" + target + b"\0", False))):
                self.assertIsNone(change_evidence.native_overlay_sections(None, "fixture"))

    def test_overlay_extended_path_headers_use_conservative_evidence(self):
        for heading in (b"rename from", b"rename to", b"rename old", b"rename new", b"copy from", b"copy to"):
            raw = b"diff --git a/notes.txt b/notes.txt\n" + heading + b" other.txt\n"
            with (self.subTest(heading=heading), patch.object(change_evidence, "evidence_blob", return_value=raw),
                  patch.object(change_evidence, "git_prefix", return_value=(b"0\t0\tnotes.txt\0", False))):
                self.assertIsNone(change_evidence.native_overlay_sections(None, "fixture"))

    def test_mixed_changes_include_both_attachments_and_use_the_ui_reviewer_skill(self):
        reviewer, = [key for key, skill in self.client.get("/api/policies").json()["skills"].items()
                     if skill["name"] == "evidence-first"]
        self.save("global", {"skills": [reviewer], "publish": "ask"})
        project = self.staged()
        self.assertEqual(self.send(project).status_code, 200)
        self.advance()
        run_id = self.current_run()["id"]
        self.service.run_action(run_id, "takeover")
        self.assertTrue(self.service.step())
        workspace = self.service.takeover_path(run_id)
        ui = workspace / "web"
        ui.mkdir()
        (ui / "orders.tsx").write_text("export const Orders = () => <main>Totals</main>;\n")
        artifacts = (workspace / change_evidence.attachment_paths(run_id)["after.png"]).parent
        artifacts.mkdir(parents=True)

        write_screenshot(artifacts / "after.png")
        (artifacts / "architecture.mmd").write_text("sequenceDiagram\n    UI->>Totals: Get order total\n")
        self.service.run_action(run_id, "reverify")
        self.assertTrue(self.service.step())
        with self.service.connect() as db:
            run = self.service.row(db, "runs", run_id)
            plan = self.service.row(db, "projects", project["id"])
        self.assertEqual(run["state"], "review")
        evidence = change_evidence.inspect_evidence(self.service.repo, run)
        self.assertEqual(evidence["kinds"], ["backend", "ui"])
        self.assertEqual(evidence["missing"], [])
        body = change_evidence.pr_evidence(evidence, "sample/orders", run["candidate_sha"])
        self.assertIn(f"/blob/{run['candidate_sha']}/docs/factory-evidence/{run_id}/after.png?raw=true", body)
        self.assertIn("```mermaid\nsequenceDiagram", body)
        self.assertEqual(change_evidence.classify(["web/tests/order.tsx", "test_totals.py", "docs/setup.md"]), set())
        self.assertEqual(change_evidence.classify(["frontend"], directories={"frontend"}), {"ui"})
        self.assertEqual(change_evidence.classify(["web/tests", "."], directories={"web/tests", "."}), set())

        critique = Mock(return_value={"verdict": "accept", "finding": "Accepted in fixture."})
        self.service.live = SimpleNamespace(critique=critique)
        self.service.review(run, plan, plan["tasks"][0])
        self.service.live = None
        self.assertIn("Tie each claim to the approved task", critique.call_args.args[2])
        self.assertIn("name: unslop-ui-review", critique.call_args.args[2])
        with self.service.connect() as db:
            self.assertIsNotNone(self.service.accepted_verification(db, run, evidence=evidence))
        self.assertEqual(self.current_run()["state"], "ready_to_publish")

    def test_draft_and_merge_ask_modes_require_the_exact_candidate(self):
        self.save(SCOPE, {"publish": "ask", "merge": "ask"})
        project = self.staged()
        self.assertEqual(self.send(project).status_code, 200)
        self.advance()
        run = self.current_run()
        self.assertEqual(run["state"], "ready_to_publish")
        self.assertIsNone(run["pr"])
        self.assertIsNotNone(run["publish_review"])
        changes = {"run_id": run["id"], "project_id": project["id"]}
        self.assertEqual(self.chat("publish_as_user", **changes, candidate_sha=HEAD).status_code, 409)
        self.assertEqual(self.chat("publish_as_user", **changes, candidate_sha=run["candidate_sha"]).status_code, 200)
        self.advance()
        run = self.current_run()
        self.assertEqual(run["state"], "draft")
        self.assertEqual(run["pr"]["commit"], run["candidate_sha"])
        self.assertEqual(self.chat("approve_merge", **changes, candidate_sha=HEAD).status_code, 409)
        self.assertEqual(self.chat("approve_merge", **changes, candidate_sha=run["candidate_sha"]).status_code, 200)
        self.assertEqual(self.current_run()["state"], "merged")

    def test_auto_policy_uses_the_verified_draft(self):
        self.save(SCOPE, {"publish": "auto", "merge": "auto"})
        project = self.staged()
        self.assertEqual(self.send(project).status_code, 200)
        self.advance()
        run = self.current_run()
        self.assertEqual(run["state"], "merged")
        self.assertEqual(run["pr"]["commit"], run["candidate_sha"])

    def test_demo_merge_approval_skips_a_child_on_an_open_parent_draft(self):
        self.save(SCOPE, {"publish": "auto", "merge": "ask"})
        project = self.staged(stack=True, tasks=[demo.TASKS[0], demo.TASKS[2]])
        self.assertEqual(self.send(project).status_code, 200)
        self.advance()

        tasks = self.chat("state").json()["projects"][0]["tasks"]
        parent, child = (task["run"] for task in tasks)
        self.assertEqual((parent["state"], child["state"]), ("draft", "draft"))
        self.assertEqual(parent["base_branch"], f"demo/{project['id']}")
        self.assertNotEqual(child["base_branch"], parent["base_branch"])
        self.assertEqual(parent["merge_approval"], {"candidate_sha": parent["candidate_sha"]})
        self.assertNotIn("merge_approval", child)
        reply = self.chat("approve_merge", project_id=project["id"], run_id=child["id"],
                          candidate_sha=child["candidate_sha"])
        self.assertEqual(reply.status_code, 409)
        self.assertIn("Merge the parent draft and reverify this child first", reply.text)

    def test_policy_changes_revoke_pending_publication(self):
        self.save(SCOPE, {"publish": "ask"})
        project = self.staged()
        self.assertEqual(self.send(project).status_code, 200)
        self.advance()
        run = self.current_run()
        self.assertEqual(run["state"], "ready_to_publish")
        self.save(SCOPE, {"publish": "auto"}, revision=1)
        result = self.chat("publish_as_user", run_id=run["id"], project_id=project["id"],
                           candidate_sha=run["candidate_sha"])
        self.assertEqual(result.status_code, 409)
        self.assertIsNone(self.current_run()["pr"])


class MergeProtectionTest(unittest.TestCase):
    def test_requires_strict_branch_protection_and_sends_the_verified_sha(self):
        live = FactoryLive.__new__(FactoryLive)
        live.base_branch = "main"
        live.repository = "owner/project"
        live.github = Mock(repo_api="/repos/owner/project")
        pr = {"base": "main", "base_sha": BASE, "commit": HEAD, "number": 7, "head": "factory/run/a"}
        live.verified_draft_status = Mock(return_value={"state": "open", "ci": "passed"})
        protection = {"enforce_admins": {"enabled": True}, "required_status_checks": {
            "strict": False, "checks": [{"context": RULE["name"], "app_id": RULE["app_id"]}],
        }}
        live.github.request.return_value = protection
        with self.assertRaisesRegex(RuntimeError, "up-to-date"):
            live.merge_policy_draft(pr, "abc", [RULE], Mock())
        self.assertEqual(live.github.request.call_count, 1)

        protection["required_status_checks"]["strict"] = True
        repo = {"full_name": live.repository}
        live.github.request.reset_mock()
        live.github.request.side_effect = [
            protection,
            {"allow_squash_merge": True},
            {"state": "open", "draft": True, "node_id": "PR1", "body": "<!-- factory-run:abc -->",
             "head": {"sha": HEAD, "ref": pr["head"], "repo": repo},
             "base": {"sha": BASE, "ref": "main", "repo": repo}},
            {"data": {"markPullRequestReadyForReview": {"pullRequest": {
                "isDraft": False, "headRefOid": HEAD, "baseRefOid": BASE, "baseRefName": "main",
            }}}},
            {"merged": True, "sha": "d" * 40},
        ]
        authorize = Mock()
        self.assertEqual(live.merge_policy_draft(pr, "abc", [RULE], authorize), "d" * 40)
        self.assertEqual(authorize.call_count, 2)
        self.assertEqual(live.github.request.call_args.args[-1], {"sha": HEAD, "merge_method": "squash"})
