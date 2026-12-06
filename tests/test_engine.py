import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from factory import demo
from factory.app import make_app
from factory.engine import Conflict, Controller
from factory.gitops import Interrupted


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Controller(self.temp.name)

    def create(self, mode="auto", **overrides):
        return self.engine.create({
            "title": "Order reliability", "goal": "Make order processing predictable", "mode": mode,
            **overrides,
        })["id"]

    def tasks(self, project_id):
        project = next(project for project in self.engine.state()["projects"] if project["id"] == project_id)
        return {task["key"]: task for task in project["tasks"]}

    def tasks_until_idle(self):
        for _ in range(100):
            if not self.engine.step():
                return
        self.fail("Work did not settle")

    def test_two_review_challenges_and_exact_commit_receipt(self):
        pid = self.create("pr")
        self.engine.project_action(pid, "approve", 1)
        self.tasks_until_idle()
        run = self.tasks(pid)["totals"]["run"]
        self.assertEqual(run["state"], "draft")
        detail = self.engine.detail(run["id"])
        events = detail["events"]
        challenges = [event["data"] for event in events if event["kind"] == "challenge"]
        self.assertEqual(len(challenges), 2)
        self.assertTrue(all(challenge["reproduction"]["code"] for challenge in challenges))
        self.assertEqual(len({challenge["candidate_sha"] for challenge in challenges}), 2)
        receipts = [event["data"] for event in events if event["kind"] == "verification"]
        final = receipts[-1]
        self.assertEqual(final["candidate_sha"], run["candidate_sha"])
        self.assertNotEqual(final["base"][0]["code"], 0)
        self.assertIn("TypeError", final["base"][0]["output"])
        self.assertEqual([check["code"] for check in final["candidate"]], [0, 0])
        self.assertIn("sum(items or [])", detail["preview_diff"])
        self.assertEqual(run["pr"]["commit"], run["candidate_sha"])
        recorded = self.engine.replay(run["id"])
        self.assertEqual(recorded["baseline"]["candidate_sha"], receipts[0]["candidate_sha"])
        self.assertEqual(recorded["proposed"]["candidate_sha"], run["candidate_sha"])
        self.assertEqual((recorded["baseline"]["passed"], recorded["proposed"]["passed"]), (1, 2))

    def test_reviewer_exhaustion_stops_and_can_be_taken_over(self):
        pid = self.create("pr", max_rounds=1)
        self.engine.project_action(pid, "approve", 1)
        self.tasks_until_idle()
        run = self.tasks(pid)["totals"]["run"]
        self.assertEqual(run["state"], "needs_you")
        self.assertIsNone(run["pr"])
        self.engine.run_action(run["id"], "takeover")
        self.assertEqual(self.tasks(pid)["totals"]["run"]["state"], "stopping")
        self.tasks_until_idle()
        self.assertEqual(self.tasks(pid)["totals"]["run"]["state"], "taken_over")

    def test_takeover_fences_the_verifier_and_checks_operator_snapshot(self):
        pid = self.create("pr")
        self.engine.project_action(pid, "approve", 1)
        self.assertTrue(self.engine.step())
        self.assertTrue(self.engine.step())
        run = self.tasks(pid)["totals"]["run"]
        self.assertEqual(run["state"], "verify")

        def interrupted_checks(workspace, task, cancel):
            self.engine.run_action(run["id"], "takeover")
            self.assertTrue(cancel())
            raise Interrupted()

        with patch.object(self.engine, "demo_checks", interrupted_checks):
            self.assertTrue(self.engine.step())
        self.assertEqual(self.tasks(pid)["totals"]["run"]["state"], "stopping")
        self.assertTrue(self.engine.step())
        detail = self.engine.detail(run["id"])
        self.assertEqual(detail["run"]["state"], "taken_over")
        self.assertFalse(any(event["kind"] == "verification" for event in detail["events"]))
        path = self.engine.takeover_path(run["id"]) / "orders.py"
        path.write_text(path.read_text().replace("return 0 if not items else 1", "return sum(items or [])"))
        self.engine.run_action(run["id"], "reverify")
        self.tasks_until_idle()
        detail = self.engine.detail(run["id"])
        receipt = next(event for event in detail["events"] if event["kind"] == "verification")
        self.assertNotEqual(detail["run"]["candidate_sha"], run["candidate_sha"])
        self.assertEqual(receipt["data"]["candidate_sha"], detail["run"]["candidate_sha"])
        self.assertTrue(receipt["data"]["passed"])
        self.assertEqual(detail["run"]["state"], "draft")

    def test_auto_dependency_and_idempotent_intake(self):
        pid = self.create("auto", tasks=demo.TASKS[:1])
        self.engine.project_action(pid, "approve", 1)
        self.engine.project_action(pid, "pause")
        self.assertFalse(self.engine.step())
        self.assertFalse(self.engine.receive(pid, "issue-14", demo.TASKS[1])["duplicate"])
        self.assertTrue(self.engine.receive(pid, "issue-14", demo.TASKS[1])["duplicate"])
        self.engine.receive(pid, "issue-15", demo.TASKS[2])
        self.engine.project_action(pid, "resume")
        self.tasks_until_idle()
        tasks = self.tasks(pid)
        self.assertEqual(tasks["totals"]["run"]["state"], "draft")
        self.assertEqual(tasks["names"]["run"]["state"], "draft")
        self.assertEqual(tasks["tags"]["run"]["state"], "queued")
        self.engine.run_action(tasks["totals"]["run"]["id"], "merge")
        self.tasks_until_idle()
        self.assertEqual(self.tasks(pid)["tags"]["run"]["state"], "draft")

    def test_stacked_child_reverified_after_parent_merge(self):
        pid = self.create("pr", stack=True)
        self.engine.project_action(pid, "approve", 1)
        self.tasks_until_idle()
        tasks = self.tasks(pid)
        parent, child = tasks["totals"]["run"], tasks["tags"]["run"]
        self.assertEqual(child["base_sha"], parent["candidate_sha"])
        self.assertEqual(child["pr"]["base"], parent["pr"]["head"])
        self.engine.run_action(parent["id"], "merge")
        self.assertEqual(self.tasks(pid)["tags"]["run"]["state"], "queued")
        self.tasks_until_idle()
        revised = self.tasks(pid)["tags"]["run"]
        self.assertEqual(revised["pr"]["base"], parent["base_branch"])
        self.assertEqual(revised["pr"]["number"], child["pr"]["number"])
        self.assertIn("stale", [e["kind"] for e in self.engine.detail(revised["id"])["events"]])
        self.engine.run_action(revised["id"], "merge")
        self.assertEqual(self.engine.state()["projects"][0]["status"], "complete")

    def test_queued_child_rechecks_selected_open_base_after_parent_merges(self):
        pid = self.create("pr", stack=True)
        self.engine.project_action(pid, "approve", 1)
        for _ in range(24):
            parent = self.tasks(pid)["totals"]["run"]
            if parent["state"] == "draft":
                break
            self.assertTrue(self.engine.step())
        else:
            self.fail("The parent did not reach draft")

        selected = self.engine.next_run()
        self.assertEqual(selected[0]["task_key"], "tags")
        self.assertEqual(selected[3][:2], (parent["pr"]["head"], parent["candidate_sha"]))
        self.engine.run_action(parent["id"], "merge")
        self.engine.advance(*selected)
        child = self.tasks(pid)["tags"]["run"]
        self.assertEqual(child["state"], "queued")
        self.assertIsNone(child["base_sha"])

        self.assertTrue(self.engine.step())
        child = self.tasks(pid)["tags"]["run"]
        self.assertEqual((child["state"], child["base_branch"], child["base_sha"]),
                         ("build", parent["base_branch"], parent["candidate_sha"]))

    def test_queued_child_cannot_inherit_a_legacy_parent_missing_a_transitive_merge(self):
        tasks = [*demo.TASKS[:2], {**demo.TASKS[2], "depends": ["names"]}]
        pid = self.create("pr", stack=True, tasks=tasks)
        self.engine.project_action(pid, "approve", 1)
        for _ in range(40):
            current = self.tasks(pid)
            if all(current[key]["run"]["state"] == "draft" for key in ("totals", "names")):
                break
            self.assertTrue(self.engine.step())
        else:
            self.fail("The legacy drafts did not publish")

        self.engine.run_action(current["totals"]["run"]["id"], "merge")
        # Model a previously published draft whose branch omitted one prerequisite.
        tasks[1] = {**tasks[1], "depends": ["totals"]}
        with self.engine.connect(True) as db:
            db.execute("UPDATE projects SET tasks=? WHERE id=?", (json.dumps(tasks), pid))
        self.assertFalse(self.engine.step())
        self.assertEqual(self.tasks(pid)["tags"]["run"]["state"], "queued")

    def test_parent_sync_reads_during_child_publication_but_applies_after_its_receipt(self):
        # This fixture switches a demo-reviewed candidate to a fake live publisher.
        self.enterContext(patch("factory.engine.change_evidence.inspect_evidence", return_value=None))
        pid = self.create("pr", stack=True)
        self.engine.project_action(pid, "approve", 1)
        for _ in range(50):
            child = self.tasks(pid)["tags"]["run"]
            if child["state"] == "publish":
                break
            self.assertTrue(self.engine.step())
        else:
            self.fail("The stacked child did not reach publication")

        parent = self.tasks(pid)["totals"]["run"]
        publication_entered = threading.Event()
        release_publication = threading.Event()
        sync_started = threading.Event()
        forge_status_started = threading.Event()
        child_receipt = {**parent["pr"], "number": 2, "head": f"factory/{pid}/tags",
                         "base": parent["pr"]["head"], "commit": child["candidate_sha"]}

        def forge_publish(*args, **kwargs):
            publication_entered.set()
            self.assertTrue(release_publication.wait(5))
            return child_receipt

        def forge_status(pr):
            forge_status_started.set()
            return {**pr, "state": "merged", "merge_commit_sha": parent["candidate_sha"]}

        def sync_parent():
            sync_started.set()
            return self.engine.merge_or_sync(parent["id"], "sync")

        self.engine.live = SimpleNamespace(publish=forge_publish, status=forge_status)
        with ThreadPoolExecutor(2) as executor:
            publishing = executor.submit(self.engine.step)
            try:
                self.assertTrue(publication_entered.wait(5))
                syncing = executor.submit(sync_parent)
                self.assertTrue(sync_started.wait(5))
                self.assertTrue(forge_status_started.wait(3))
                self.assertFalse(syncing.done())
                self.assertEqual(self.engine.detail(parent["id"])["run"]["state"], "draft")
                self.assertEqual(self.engine.detail(child["id"])["run"]["state"], "publish")
            finally:
                release_publication.set()
            self.assertTrue(publishing.result(timeout=5))
            self.assertEqual(syncing.result(timeout=5), {"id": parent["id"]})

        revised = self.engine.detail(child["id"])["run"]
        self.assertEqual(revised["state"], "queued")
        self.assertEqual(revised["attempt"], child["attempt"] + 1)
        self.assertEqual(revised["pr"], child_receipt)

    def test_restart_after_external_publication_reconciles_one_draft(self):
        pid = self.create("pr")
        self.engine.project_action(pid, "approve", 1)
        while self.tasks(pid)["totals"]["run"]["state"] != "publish":
            self.assertTrue(self.engine.step())
        run = self.tasks(pid)["totals"]["run"]
        receipt = self.engine.demo_publish(run, f"factory/{pid}/totals")
        self.assertEqual(self.tasks(pid)["totals"]["run"]["state"], "publish")
        self.engine = Controller(self.temp.name)
        self.tasks_until_idle()
        self.assertEqual(receipt, self.tasks(pid)["totals"]["run"]["pr"])
        with self.engine.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_drafts").fetchone()[0], 1)

    def prepare_expired_publication(self):
        pid = self.create("pr")
        self.engine.project_action(pid, "approve", 1)
        while (run := self.tasks(pid)["totals"]["run"])["state"] != "publish":
            self.assertTrue(self.engine.step())
        intent = {"repository": "example/demo", "branch": f"factory/{pid}/totals", "base": run["base_branch"],
                  "base_sha": run["base_sha"], "candidate_sha": run["candidate_sha"], "number": None}
        self.assertTrue(self.engine.update(run, "publish_intent", "Test publication intent", **intent))
        with self.engine.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (pid,))
        return pid, run, intent

    def test_expired_publication_recovers_existing_draft_without_writing(self):
        _, run, intent = self.prepare_expired_publication()
        receipt = {"number": 1, "state": "open", "commit": run["candidate_sha"], "base": run["base_branch"],
                   "base_sha": run["base_sha"], "head": intent["branch"], "ci": "unknown"}
        recover = Mock(return_value=receipt)
        publisher = Mock()
        self.engine.live = SimpleNamespace(recover_published_draft=recover, publish=publisher)

        self.assertTrue(self.engine.step())
        recover.assert_called_once_with(intent, run["id"])
        publisher.assert_not_called()
        detail = self.engine.detail(run["id"])
        self.assertEqual((detail["run"]["state"], detail["run"]["pr"]), ("draft", receipt))
        self.assertTrue(detail["events"][-1]["data"]["recovered_after_budget"])

    def resume_publication_after_evidence_change(self):
        pid, run, intent = self.prepare_expired_publication()
        intent["description_pinned"] = True
        self.engine.update(run, "publish_intent", "Pinned the draft description", **intent)
        self.engine.project_action(pid, "renew", minutes=5)
        self.engine.project_action(pid, "pause")
        self.engine.project_action(pid, "resume")
        self.enterContext(patch("factory.engine.change_evidence.inspect_evidence",
                               return_value={"missing": ["after.png"], "kinds": ["ui"]}))
        self.engine.live = SimpleNamespace(recover_published_draft=Mock(), publish=Mock())
        return run, intent

    def test_resumed_publish_reconciles_exact_draft_after_evidence_policy_change(self):
        run, intent = self.resume_publication_after_evidence_change()
        receipt = {"number": 1, "state": "open", "commit": run["candidate_sha"], "base": run["base_branch"],
                   "base_sha": run["base_sha"], "head": intent["branch"], "ci": "unknown"}
        self.engine.live.recover_published_draft.return_value = receipt
        self.assertTrue(self.engine.step())
        detail = self.engine.detail(run["id"])
        self.assertEqual(detail["run"]["pr"], receipt)
        self.assertIn("evidence requirements changed", detail["events"][-1]["message"])
        self.engine.live.recover_published_draft.assert_called_once_with(intent, run["id"])
        self.engine.live.publish.assert_not_called()

    def test_resumed_publish_keeps_branch_only_checkpoint_after_evidence_policy_change(self):
        run, intent = self.resume_publication_after_evidence_change()
        self.engine.live.recover_published_draft.return_value = {
            "pending_branch": intent["branch"], "candidate_sha": run["candidate_sha"]}
        self.assertTrue(self.engine.step())
        detail = self.engine.detail(run["id"])
        self.assertEqual((detail["run"]["state"], detail["run"]["pr"]), ("needs_you", None))
        checkpoint = detail["events"][-1]
        self.assertEqual((checkpoint["kind"], checkpoint["data"]["reason"]), ("publication_recovery_blocked", "branch_only"))
        self.assertEqual(checkpoint["data"]["candidate_sha"], run["candidate_sha"])
        self.engine.live.publish.assert_not_called()

    def test_resumed_publish_requires_current_evidence_when_draft_is_absent(self):
        run, _ = self.resume_publication_after_evidence_change()
        self.engine.live.recover_published_draft.return_value = None
        self.assertTrue(self.engine.step())
        current = self.engine.detail(run["id"])["run"]
        self.assertEqual((current["state"], current["pr"]), ("needs_you", None))
        self.assertIn("needs valid PR evidence", current["error"])
        self.engine.live.publish.assert_not_called()

    def test_expired_publication_stays_paused_when_no_draft_exists(self):
        pid, run, _ = self.prepare_expired_publication()
        publisher = Mock()
        self.engine.live = SimpleNamespace(recover_published_draft=Mock(return_value=None), publish=publisher)

        self.assertTrue(self.engine.step())
        blocked = self.engine.detail(run["id"])["run"]
        self.assertEqual((blocked["state"], blocked["budget_stage"], blocked["pr"]), ("needs_you", "publish", None))
        publisher.assert_not_called()
        self.engine.project_action(pid, "renew", minutes=5)
        self.assertEqual(self.engine.detail(run["id"])["run"]["state"], "publish")

    def test_concurrent_budget_renewal_survives_an_expired_receipt_lookup(self):
        pid, run, _ = self.prepare_expired_publication()

        def renew_during_lookup(*_):
            self.engine.project_action(pid, "renew", minutes=5)
            return None

        self.engine.live = SimpleNamespace(recover_published_draft=renew_during_lookup)
        self.assertTrue(self.engine.step())
        current = self.engine.detail(run["id"])["run"]
        self.assertEqual((current["state"], current["budget_stage"]), ("publish", None))

    def test_live_publication_stops_if_its_budget_expires_during_preflight(self):
        # This fixture switches a demo-reviewed candidate to a fake live publisher.
        self.enterContext(patch("factory.engine.change_evidence.inspect_evidence", return_value=None))
        pid, run, _ = self.prepare_expired_publication()
        self.engine.project_action(pid, "renew", minutes=5)

        def publish_after_slow_preflight(*_, before_write, **__):
            with self.engine.connect(True) as db:
                db.execute("UPDATE projects SET budget_renewed_at=1 WHERE id=?", (pid,))
            before_write()
            self.fail("An expired publication was authorized to write")

        publisher = Mock(side_effect=publish_after_slow_preflight)
        self.engine.live = SimpleNamespace(publish=publisher, recover_published_draft=Mock(return_value=None))
        self.assertTrue(self.engine.step())
        self.assertEqual(self.engine.detail(run["id"])["run"]["state"], "publish")
        self.assertTrue(self.engine.step())
        stopped = self.engine.detail(run["id"])["run"]
        self.assertEqual((stopped["state"], stopped["budget_stage"], publisher.call_count), ("needs_you", "publish", 1))

    def test_plan_revision_and_replay_and_budget(self):
        pid = self.create("plan")
        self.engine.edit(pid, {"title": "Edited", "goal": "Edited goal", "tasks": demo.TASKS[:1]})
        with self.assertRaises(Conflict):
            self.engine.project_action(pid, "approve", 1)
        self.engine.project_action(pid, "approve", 2)
        self.assertFalse(self.engine.step())
        self.assertIsNone(self.tasks(pid)["totals"]["run"])
        replay = self.engine.replay()
        self.assertEqual((replay["baseline"]["passed"], replay["proposed"]["passed"]), (1, 2))
        other = self.create("pr")
        self.engine.project_action(other, "approve", 1)
        with self.engine.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (other,))
        self.tasks_until_idle()
        self.assertEqual(self.tasks(other)["totals"]["run"]["state"], "needs_you")

    def test_mcp_stage_is_scoped_to_drafting(self):
        token = "stage-demo-mock-auth-factory"
        with patch.dict(os.environ, {"FACTORY_STAGE_TOKEN": token}):
            app = make_app(self.temp.name, worker=False)
        with TestClient(app) as client:
            payload = {"title": "From chat", "goal": "Handle empty totals", "mode": "pr",
                       "source_session": "session-123"}
            self.assertEqual(client.post("/api/stage", json=payload).status_code, 401)
            reply = client.post("/api/stage", json=payload, headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(reply.status_code, 201)
            project = client.get("/api/state").json()["projects"][0]
            self.assertEqual(reply.json()["url"], f"/extensions/jomak.factory-board/home?view=projects&project={project['id']}")
            self.assertEqual((project["status"], project["source_session"]), ("planning", "session-123"))
            self.assertIsNone(project["tasks"][0]["run"])

    def test_unexpected_base_result_stops_before_review(self):
        pid = self.create("pr")
        self.engine.project_action(pid, "approve", 1)
        self.assertTrue(self.engine.step())
        self.assertTrue(self.engine.step())
        self.engine.live = SimpleNamespace(config={}, verify=lambda *args: [
            {"name": "Expected regression", "code": 0, "output": "", "expected_base_failure": "Broken order"},
        ])
        self.assertTrue(self.engine.step())
        run = self.tasks(pid)["totals"]["run"]
        self.assertEqual(run["state"], "needs_you")
        self.assertIn("Base did not fail as specified", run["error"])

    def test_issue_poll_is_opt_in_and_deduplicates(self):
        issue = {"number": 24, "title": "Issue intake", "body": "Approved GitHub task",
                 "url": "https://github.com/example/orders/issues/24"}
        self.engine.live = SimpleNamespace(
            config={"github_issue_label": "factory-ready"}, intake_issues=lambda: [issue],
            verify_checks=[{"name": "fixture", "command": ["test"]}],
            verifier_image="fixture", repository="fixture/orders", base_branch="main",
        )
        pid = self.create("auto", tasks=demo.TASKS[:1], issue_intake=True)
        self.engine.poll_issues()
        self.assertEqual(list(self.tasks(pid)), ["totals"])
        self.engine.project_action(pid, "approve", 1)
        self.engine.poll_issues()
        self.engine.poll_issues()
        self.assertEqual(list(self.tasks(pid)), ["totals", "issue-24"])


if __name__ == "__main__":
    unittest.main()
