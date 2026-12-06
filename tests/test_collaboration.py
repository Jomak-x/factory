import hashlib
import os
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import time
from unittest.mock import patch

from factory import demo
from factory.board_workflow import BoardWorkflow
from factory.chat import ChatFactory
from factory.collaboration import Collaboration
from factory.engine import Conflict, Controller
from factory.gitops import git
from factory.investigation import pinned_review_guidance


class CollaborationTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.controller = Controller(self.root / "runtime")
        self.now = 100
        self.board = Collaboration(self.controller, clock=lambda: self.now)
        self.owner, self.scope = "owner-a", "source-chat-a"

    def act(self, action, actor="operator", operator=False, **data):
        return self.board.act(self.owner, self.scope, actor, {"action": action, **data},
                              operator=operator)

    def create(self, title="Handle empty orders", **data):
        return self.act("create", operator=True, title=title,
                        description="Preserve normal order totals.", **data)["task"]

    def claim(self, task, actor, *, seconds=15):
        return self.act("claim", actor, task_id=task["id"], role=task["role"],
                        lease_seconds=seconds)["task"]["claim"]

    def handoff(self, task, actor, claim, outcome, evidence, **data):
        return self.act("handoff", actor, task_id=task["id"], fence=claim["fence"],
                        outcome=outcome, summary=f"{actor} attached evidence",
                        evidence=evidence, **data)["task"]

    def test_review_guidance_ignores_descendants_of_a_requested_document(self):
        repo = self.controller.repo
        content = "Review the precise change.\n"
        (repo / "REVIEW.md").write_text(content)
        blob = git(repo, "hash-object", "-w", "REVIEW.md").encode("ascii")

        def tree(entries):
            return subprocess.run(["git", "mktree", "-z"], cwd=repo, input=entries,
                                  check=True, capture_output=True).stdout.strip()

        nested = tree(b"100644 blob " + blob + b"\tbad-\xff\0" + b"100644 blob " + blob + b"\treadable.md\0")
        root = tree(b"040000 tree " + nested + b"\tAGENTS.md\0" + b"100644 blob " + blob + b"\tREVIEW.md\0")
        commit = git(repo, "commit-tree", root.decode("ascii"), "-m", "Fixture guidance paths")
        self.assertEqual(pinned_review_guidance(repo, commit, ["orders.py"]),
                         [{"path": "REVIEW.md", "text": content}])

    def test_scoped_tasks_requests_and_durable_thread(self):
        task = self.create(request_id="first-task")
        self.assertEqual(self.create(request_id="first-task"), task)
        with self.assertRaisesRegex(Conflict, "different task"):
            self.create(title="A different task", request_id="first-task")
        with self.assertRaisesRegex(Conflict, "board operator"):
            self.act("create", "unprivileged-session", title="Test", description="Play")
        self.act("reply", "investigator-session", task_id=task["id"], message="Baseline reproduced",
                 request_id="same-reply")
        self.act("reply", "investigator-session", task_id=task["id"], message="Baseline reproduced",
                 request_id="same-reply")

        self.board = Collaboration(Controller(self.root / "runtime"), clock=lambda: self.now)
        notes = self.board.state(self.owner, self.scope, task["id"])["thread"]["notes"]
        self.assertEqual([note["kind"] for note in notes], ["created", "reply"])
        self.assertEqual(notes[1]["actor"], "investigator-session")
        self.assertEqual(self.board.state("owner-b", self.scope)["tasks"], [])
        with self.assertRaises(KeyError):
            self.board.state("owner-b", self.scope, task["id"])
        with self.assertRaises(KeyError):
            self.board.act(self.owner, "other-chat", "investigator-session",
                           {"action": "claim", "task_id": task["id"], "role": "investigator"})
        with self.assertRaisesRegex(ValueError, "same board"):
            self.board.act(self.owner, "other-chat", "operator",
                           {"action": "create", "title": "Other", "description": "Other",
                            "depends": [task["id"]]}, operator=True)

    def test_racing_claims_and_expiry_fence(self):
        task = self.create()
        barrier = Barrier(2)

        def attempt(actor):
            barrier.wait()
            try:
                return self.claim(task, actor)
            except Conflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            claims = list(workers.map(attempt, ["investigator-a", "investigator-b"]))
        winner, = (claim for claim in claims if claim is not None)
        self.assertEqual(winner["fence"], 1)
        self.assertEqual(self.claim(task, winner["actor"]), winner)
        self.now += 10
        renewed = self.act("heartbeat", winner["actor"], task_id=task["id"], fence=winner["fence"],
                           lease_seconds=15)["task"]["claim"]
        self.assertEqual(renewed["expires_at"], self.now + 15)
        self.now = renewed["expires_at"]
        replacement = self.claim(task, "investigator-c")
        self.assertEqual(replacement["fence"], 2)
        with self.assertRaisesRegex(Conflict, "expired"):
            self.act("release", winner["actor"], task_id=task["id"], fence=winner["fence"])
        reopened = self.act("release", replacement["actor"], task_id=task["id"],
                            fence=replacement["fence"])["task"]
        self.assertEqual(reopened["state"], "ready")

    def test_builder_claims_reserve_the_repository_across_chats_and_managed_runs(self):
        self.now = time()

        def builder_task(title, actor):
            task = self.create(title)
            claim = self.claim(task, actor)
            return self.handoff(task, actor, claim, "ready", [
                {"kind": "reproduction", "reference": "A fixture reproduces the failure"},
            ])

        first = builder_task("First change", "investigator-a")
        claim = self.claim(first, "builder-a")
        self.scope = "source-chat-b"
        second = builder_task("Second change", "investigator-b")
        with self.assertRaisesRegex(Conflict, "holds the repository"):
            self.claim(second, "builder-b")

        project = self.controller.create({
            "title": "Managed change", "goal": "Preserve order totals", "mode": "pr",
        }, "source-chat-b")
        self.controller.project_action(project["id"], "approve", project["revision"])
        waiting = self.controller.state()["projects"][0]["tasks"][0]["run"]
        self.assertTrue(waiting["repository_wait"])
        self.assertEqual(waiting["repository_blocker_run_ids"], [None])
        self.assertFalse(self.controller.step())

        self.scope = "source-chat-a"
        self.act("release", "builder-a", task_id=first["id"], fence=claim["fence"])
        self.assertTrue(self.controller.step())
        self.controller.run_action(waiting["id"], "takeover")
        self.assertTrue(self.controller.step())
        self.scope = "source-chat-b"
        with self.assertRaisesRegex(Conflict, "holds the repository"):
            self.claim(second, "builder-b")
        self.controller.run_action(waiting["id"], "release", attempt=waiting["attempt"])
        self.assertEqual(self.claim(second, "builder-b")["actor"], "builder-b")

    def test_git_evidence_handoff_different_actors_and_dependency(self):
        task = self.create()
        child = self.create("Review the order export", depends=[task["id"]])
        self.assertEqual(child["blocked_by"], [task["id"]])
        with self.assertRaisesRegex(Conflict, "dependencies"):
            self.claim(child, "separate-investigator")

        base_sha = git(self.controller.repo, "rev-parse", "HEAD")
        reproduction = self.root / "reproduction"
        self.controller.worktree(reproduction, base_sha)
        checks = self.controller.demo_checks(reproduction, demo.TASKS[0])
        self.assertNotEqual(checks[0]["code"], 0)

        investigator = self.claim(task, "investigator")
        task = self.handoff(task, "investigator", investigator, "ready", [{
            "kind": "reproduction", "reference": f"{base_sha} failed {checks[0]['name']}",
        }])
        self.assertEqual(task["role"], "builder")
        old_builder = self.claim(task, "builder-old")
        self.now = old_builder["expires_at"]
        builder = self.claim(task, "builder")
        self.assertNotEqual(old_builder["workspace_key"], builder["workspace_key"])
        work = self.root / builder["workspace_key"]
        self.controller.worktree(work, base_sha)
        demo.apply_patch(work, "totals", 2)
        git(work, "add", "orders.py")
        git(work, "commit", "-m", "Handle empty order totals")
        candidate_sha = git(work, "rev-parse", "HEAD")
        git(work, "push", str(self.controller.repo), "HEAD:refs/heads/evidence/board-fixture")
        checks = self.controller.demo_checks(work, demo.TASKS[0])
        self.assertTrue(all(not check["code"] for check in checks))
        task = self.handoff(task, "builder", builder, "ready", [
            {"kind": "commit", "reference": candidate_sha},
            {"kind": "check", "reference": f"{candidate_sha}: order checks passed"},
        ], commit=candidate_sha)
        self.assertEqual(task["candidate"], candidate_sha)
        self.assertEqual(task["role"], "reviewer")
        with self.assertRaisesRegex(Conflict, "different actor"):
            self.claim(task, "builder")

        reviewer = self.claim(task, "reviewer")
        independent = self.root / "verification"
        self.controller.worktree(independent, candidate_sha)
        independent_checks = self.controller.demo_checks(independent, demo.TASKS[0])
        self.assertTrue(all(not check["code"] for check in independent_checks))
        evidence = [{"kind": "check", "reference":
                     f"{candidate_sha}: independent {len(independent_checks)} checks passed"}]
        with self.assertRaisesRegex(Conflict, "current candidate"):
            self.handoff(task, "reviewer", reviewer, "accepted", evidence, commit=base_sha)
        task = self.handoff(task, "reviewer", reviewer, "accepted", evidence, commit=candidate_sha)
        self.assertEqual(task["state"], "completed")
        self.assertEqual(self.claim(child, "separate-investigator")["fence"], 1)
        thread = self.board.state(self.owner, self.scope, task["id"])["thread"]
        handoffs = [note for note in thread["notes"] if note["kind"] == "handoff"]
        self.assertEqual([note["actor"] for note in handoffs], ["investigator", "builder", "reviewer"])
        self.assertEqual(handoffs[-1]["data"]["commit"], candidate_sha)

    def test_swarm_snapshot_deduplication_resumption_and_approval(self):
        repo = self.controller.repo
        (repo / "src").mkdir()
        (repo / "src/tool.py").write_text("# TODO: retain the original count\nVALUE = 1\n")
        (repo / "src/another.py").write_text("# FIXME: avoid adding a default\n")
        os.symlink(self.root / "outside.py", repo / "src/link.py")
        (self.root / "outside.py").write_text("# TODO: should stay outside the pinned tree\n")
        git(repo, "add", "src")
        git(repo, "commit", "-m", "Add investigation fixture")
        commit = git(repo, "rev-parse", "HEAD")
        (repo / "src/tool.py").write_text("# TODO: dirty change is excluded\n# TODO: another uncommitted line\n")
        before = git(repo, "status", "--porcelain")
        with self.assertRaisesRegex(ValueError, "traversal"):
            self.act("start_swarm", operator=True, commit=commit, scopes=["../outside.py"])
        queued = self.act("start_swarm", operator=True, commit=commit, scopes=[".", "src"],
                          request_id="swarm-test")["swarm"]
        self.assertEqual(queued["state"], "queued")
        with self.assertRaisesRegex(Conflict, "pending investigation"):
            self.act("start_swarm", operator=True, commit=commit, scopes=["src"])
        with self.controller.connect(True) as db:
            db.execute("UPDATE collaboration_swarms SET state='running',expires=?,generation=1 WHERE id=?",
                       (self.now - 1, queued["id"]))
        self.board = Collaboration(Controller(self.root / "runtime"), clock=lambda: self.now)
        self.assertTrue(self.board.step_swarm())
        self.assertFalse(self.board.step_swarm())
        self.assertEqual(git(repo, "status", "--porcelain"), before)
        self.assertEqual(git(repo, "rev-parse", "HEAD"), commit)
        state = self.board.state(self.owner, self.scope)
        self.assertEqual(state["tasks"], [])
        swarm, = state["swarms"]
        self.assertEqual(swarm["state"], "complete")
        self.assertEqual([finding["path"] for finding in swarm["findings"]],
                         ["src/another.py", "src/tool.py"])
        finding = swarm["findings"][1]
        self.assertEqual(finding["scopes"], [".", "src"])
        self.assertEqual(finding["line_sha256"],
                         hashlib.sha256(b"# TODO: retain the original count").hexdigest())
        request = {"swarm_id": swarm["id"], "finding_id": finding["id"]}
        with self.assertRaisesRegex(Conflict, "board operator"):
            self.act("approve_finding", "swarm-reader", **request)
        approved = self.act("approve_finding", operator=True, **request)["task"]
        self.assertEqual(self.act("approve_finding", operator=True, **request)["task"], approved)
        self.assertEqual(approved["role"], "investigator")
        self.assertIn(commit, approved["description"])
        state = self.board.state(self.owner, self.scope)
        self.assertEqual(len(state["tasks"]), 1)
        self.assertEqual(state["swarms"][0]["findings"][1]["approved_task_id"], approved["id"])

    def test_unknown_commit_reports_failure(self):
        self.act("start_swarm", operator=True, commit="f" * 40, scopes=["."])
        self.assertTrue(self.board.step_swarm())
        swarm, = self.board.state(self.owner, self.scope)["swarms"]
        self.assertEqual(swarm["state"], "failed")
        self.assertEqual(swarm["findings"], [])

    def test_finding_pins_reproduced_evidence_and_refuses_a_moved_base(self):
        repo = self.controller.repo
        source = repo / "orders.py"
        source.write_text("# TODO: retain regular totals\n# FIXME: check empty lists\n" + source.read_text())
        git(repo, "add", "orders.py")
        git(repo, "commit", "-m", "Add reproducible findings")
        original = git(repo, "rev-parse", "HEAD")
        git(repo, "update-ref", "refs/heads/demo-base", original)
        self.act("start_swarm", operator=True, commit=original, scopes=[".", "orders.py"])
        self.assertTrue(self.board.step_swarm())
        swarm, = self.board.state(self.owner, self.scope)["swarms"]
        first, second = swarm["findings"]

        def approve(finding):
            return self.act("approve_finding", operator=True, swarm_id=swarm["id"], finding_id=finding["id"])["task"]

        same_base, old_base = approve(first), approve(second)
        workflow = BoardWorkflow(self.board)
        staged = workflow.stage_task(self.owner, self.scope, "operator", same_base["id"])
        plan, = ChatFactory(self.controller, self.scope).state()["projects"]
        self.assertEqual(plan["id"], staged["project_id"])
        self.assertIsNone(plan["approved_revision"])
        investigation = plan["chat_snapshot"]["investigation"]
        self.assertEqual(investigation["commit"], original)
        self.assertEqual(investigation["finding"]["line_sha256"], first["line_sha256"])
        source.write_text(source.read_text().replace("# FIXME: check empty lists\n", ""))
        git(repo, "add", "orders.py")
        git(repo, "commit", "-m", "Advance the base and resolve the finding")
        git(repo, "update-ref", "refs/heads/demo-base", git(repo, "rev-parse", "HEAD"))

        with self.assertRaisesRegex(Conflict, "older base"):
            workflow.stage_task(self.owner, self.scope, "operator", old_base["id"])
        thread = self.board.state(self.owner, self.scope, old_base["id"])["thread"]
        self.assertEqual(thread["task"]["role"], "investigator")
        self.assertIsNone(thread["task"]["project_id"])

    def test_linking_recovers_one_plan_and_reconciles_actual_workflow_receipts(self):
        task = self.create()
        link = BoardWorkflow(self.board)
        real_create = self.controller.create

        def interrupted(*args, **kwargs):
            real_create(*args, **kwargs)
            raise RuntimeError("Lost response after plan commit")

        with patch.object(self.controller, "create", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "Lost response"):
                link.stage_task(self.owner, self.scope, "operator", task["id"])
        self.controller = Controller(self.root / "runtime")
        self.board = Collaboration(self.controller, clock=lambda: self.now)
        link = BoardWorkflow(self.board)
        staged = link.stage_task(self.owner, self.scope, "operator", task["id"])
        project_id = staged["project_id"]
        self.assertEqual(link.stage_task(self.owner, self.scope, "operator", task["id"]), staged)
        self.assertFalse(self.controller.step())
        chat = ChatFactory(self.controller, self.scope)
        project, = chat.state()["projects"]
        self.assertEqual(project["id"], project_id)
        self.assertEqual(project["approved_revision"], None)
        self.assertEqual(staged["task"]["role"], "builder")
        with self.assertRaisesRegex(Conflict, "Factory run"):
            self.claim(staged["task"], "standalone-worker")
        with self.assertRaises(KeyError):
            link.stage_task(self.owner, "other-chat", "operator", task["id"])

        chat.action("send", project_id, project["revision"])
        self.assertTrue(self.controller.step())
        self.assertTrue(link.reconcile())
        running = self.board.state(self.owner, self.scope, task["id"])["thread"]["task"]
        self.assertTrue(running["claim"]["actor"].startswith("Factory builder"))
        for _ in range(32):
            progress = self.controller.step()
            link.reconcile()
            if not progress:
                break
        run = chat.state()["projects"][0]["tasks"][0]["run"]
        self.assertEqual(run["state"], "draft")
        thread = self.board.state(self.owner, self.scope, task["id"])["thread"]
        self.assertEqual(thread["task"]["state"], "completed")
        self.assertEqual(thread["task"]["candidate"], run["pr"]["commit"])
        handoffs = [note for note in thread["notes"] if note["kind"] == "handoff"]
        self.assertEqual(handoffs[0]["data"]["role"], "investigator")
        self.assertEqual(handoffs[-1]["data"]["role"], "reviewer")
        self.assertEqual(handoffs[-1]["data"]["outcome"], "accepted")
        self.assertEqual(handoffs[-1]["data"]["commit"], run["candidate_sha"])
        self.assertEqual(sum(note["data"]["outcome"] == "changes_requested" for note in handoffs), 2)
        self.assertFalse(link.reconcile())
        self.assertEqual(self.board.state(self.owner, self.scope, task["id"])["thread"], thread)
        chat.action("stop", project_id)
        chat.action("delete_sendoff", project_id, project["revision"])
        detached = self.board.state(self.owner, self.scope, task["id"])["thread"]
        self.assertFalse(detached["task"]["linked"])
        self.assertEqual((detached["task"]["state"], detached["task"]["candidate"]),
                         ("completed", thread["task"]["candidate"]))
        self.assertEqual(detached["notes"], thread["notes"])

    def test_deleted_sendoff_projects_unread_draft_receipt_before_detaching(self):
        task = self.create()
        workflow = BoardWorkflow(self.board)
        staged = workflow.stage_task(self.owner, self.scope, "operator", task["id"])
        project_id = staged["project_id"]
        chat = ChatFactory(self.controller, self.scope)
        chat.action("send", project_id, 1)
        for _ in range(32):
            if not self.controller.step():
                break
        run = chat.state()["projects"][0]["tasks"][0]["run"]
        self.assertEqual(run["state"], "draft")
        self.assertNotEqual(self.board.state(self.owner, self.scope, task["id"])["thread"]["task"]["state"],
                            "completed")
        chat.action("stop", project_id)
        chat.action("delete_sendoff", project_id, 1)
        thread = self.board.state(self.owner, self.scope, task["id"])["thread"]
        self.assertFalse(thread["task"]["linked"])
        self.assertEqual(thread["task"]["state"], "completed")
        self.assertEqual(thread["task"]["candidate"], run["pr"]["commit"])
        self.assertTrue(any(note["kind"] == "handoff" and note["data"]["outcome"] == "accepted"
                            for note in thread["notes"]))

    def test_deleted_sendoff_releases_board_task_and_allows_a_fresh_plan(self):
        task = self.create()
        workflow = BoardWorkflow(self.board)
        staged = workflow.stage_task(self.owner, self.scope, "operator", task["id"])
        project_id = staged["project_id"]
        chat = ChatFactory(self.controller, self.scope)
        chat.action("send", project_id, 1)
        self.assertTrue(self.controller.step())
        self.assertTrue(workflow.reconcile())
        running = self.board.state(self.owner, self.scope, task["id"])["thread"]["task"]
        self.assertTrue(running["claim"]["actor"].startswith("Factory builder"))
        chat.action("stop", project_id)
        self.assertTrue(self.controller.step())
        chat.action("delete_sendoff", project_id, 1)
        detached = self.board.state(self.owner, self.scope, task["id"])["thread"]["task"]
        self.assertEqual((detached["state"], detached["role"], detached["claim"]), ("ready", "investigator", None))
        self.assertFalse(detached["linked"])
        self.assertIsNone(detached["project_id"])
        self.assertEqual(self.claim(detached, "independent-worker")["actor"], "independent-worker")
        self.now += 16
        fresh = workflow.stage_task(self.owner, self.scope, "operator", task["id"])
        self.assertNotEqual(fresh["project_id"], project_id)
        self.assertEqual(fresh["task"]["role"], "builder")
        self.assertEqual([item["id"] for item in chat.state()["projects"]], [fresh["project_id"]])

    def test_deleting_an_orbit_draft_preserves_an_existing_board_link(self):
        task = self.create()
        workflow = BoardWorkflow(self.board)
        staged = workflow.stage_task(self.owner, self.scope, "operator", task["id"])
        chat = ChatFactory(self.controller, self.scope)
        project_id = staged["project_id"]

        with self.assertRaisesRegex(Conflict, "linked to other Factory work"):
            chat.action("delete_draft", project_id, 1)

        self.assertEqual(workflow.stage_task(self.owner, self.scope, "operator", task["id"]), staged)
        self.assertEqual(chat.editable_drafts()[0]["id"], project_id)

    def test_staging_and_a_worker_claim_cannot_both_own_an_investigation(self):
        task = self.create()
        workflow = BoardWorkflow(self.board)
        barrier = Barrier(2)

        def race(attempt):
            barrier.wait()
            try:
                return attempt()
            except Conflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            staged, manual = list(workers.map(race, [
                lambda: workflow.stage_task(self.owner, self.scope, "operator", task["id"]),
                lambda: self.claim(task, "separate-investigator"),
            ]))
        self.assertNotEqual(staged is None, manual is None)
        state = self.board.state(self.owner, self.scope, task["id"])["thread"]["task"]
        self.assertEqual(state["linked"], staged is not None)
        if manual:
            self.assertEqual(state["claim"], manual)


if __name__ == "__main__":
    unittest.main()
