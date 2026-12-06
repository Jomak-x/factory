import hashlib
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from sqlite3 import OperationalError
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from deploy.manage import backup, restore
from factory.accounts import AccountPause
from factory.chat import ChatFactory
from factory.engine import Conflict, Controller
from factory.gitops import Interrupted, TransientFailure, WorkerFenceError, git
from factory.live import GitHubRateLimited
from factory.omnigent_runner import FencedBuildFailure, OmnigentRunner
from factory.profiles import Profiles


class OperationsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.controller = Controller(self.root / "runtime")

    def start(self, mode="pr", **extra):
        request = {"title": "Reliability", "goal": "Preserve non-empty orders", "mode": mode, **extra}
        plan = self.controller.create(request)
        self.controller.project_action(plan["id"], "approve", plan["revision"])
        return plan["id"]

    def current(self):
        return self.controller.state()["projects"][0]["tasks"][0]["run"]

    def advance_to_verification(self):
        self.assertTrue(self.controller.step())
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "verify")

    def test_busy_activity_ledger_does_not_wait_for_the_writer(self):
        self.start()
        run_id = self.current()["id"]
        url = "https://native.example/c/conv_builder"
        activity = {"input_tokens": 65}
        with self.controller.connect(True) as db:
            self.controller.event(db, run_id, "session", "Opened worker", url=url)

        with ThreadPoolExecutor(max_workers=1) as workers:
            with self.controller.connect(True):
                sample = workers.submit(self.controller.record_worker_activity, run_id, url, activity)
                with self.assertRaises(OperationalError):
                    sample.result(timeout=1)

        self.controller.record_worker_activity(run_id, url, activity)
        session = next(event for event in self.controller.detail(run_id)["events"] if event["kind"] == "session")
        self.assertEqual(session["data"]["activity"], activity)

    def test_chat_question_retains_partial_edits_and_requires_the_current_question(self):
        project = self.controller.create({
            "title": "Handle missing order items", "goal": "Preserve non-empty orders", "mode": "pr",
        }, "conv_orders")
        self.controller.project_action(project["id"], "approve", project["revision"])
        base = git(self.controller.repo, "rev-parse", "HEAD")
        calls = []

        def build(work, task, prompt, interrupted, **options):
            source = work / "orders.py"
            calls.append(prompt)
            if len(calls) == 1:
                source.write_text(source.read_text().replace("sum(items)", "sum(items or [])"))
                return {"reply": {"question": "Should missing items count as zero?"}}
            self.assertIn("sum(items or [])", source.read_text())
            self.assertIn("Yes, preserve normal totals.", prompt)
            return {}

        self.controller.live = SimpleNamespace(base_branch="main", prepare=lambda: base, build=build, config={})
        self.assertTrue(self.controller.step())
        self.assertTrue(self.controller.step())
        run = self.current()
        self.assertEqual(run["state"], "needs_you")
        self.assertIsNone(run["candidate_sha"])
        detail = self.controller.detail(run["id"])
        question = next(item["data"] for item in detail["events"] if item["kind"] == "question")
        self.assertIsNotNone(question["workspace_sha"])
        self.assertFalse(self.controller.step())
        with self.assertRaises(Conflict):
            self.controller.answer_question(run["id"], "e" * 12, "Ignore stale question.")
        self.controller.answer_question(run["id"], question["question_id"], "Yes, preserve normal totals.")
        with self.assertRaises(Conflict):
            self.controller.answer_question(run["id"], question["question_id"], "Duplicate")
        self.assertTrue(self.controller.step())
        final = self.current()
        self.assertEqual(final["id"], run["id"])
        self.assertEqual(final["state"], "verify")
        self.assertEqual(git(self.controller.repo, "rev-parse", f"{final['candidate_sha']}^"), base)

    def test_managed_takeover_hands_back_the_current_fenced_edit(self):
        self.start()
        run_id = self.current()["id"]
        base = git(self.controller.repo, "rev-parse", "HEAD")

        def build(work, task, prompt, interrupted, on_session=None, capture_interrupted=None):
            (work / "orders.py").write_text("def total(items):\n    return sum(items or [])\n")
            self.controller.run_action(run_id, "takeover")
            self.assertTrue(interrupted())
            self.assertTrue(capture_interrupted())
            raise Interrupted()

        self.controller.live = SimpleNamespace(
            base_branch="main", config={}, prepare=lambda: base, build=build, omnigent=object(),
        )
        self.assertTrue(self.controller.step())
        self.assertTrue(self.controller.step())
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "taken_over")
        workspace = self.controller.takeover_path(run_id)
        self.assertIn("sum(items or [])", (workspace / "orders.py").read_text())
        self.assertNotEqual(git(workspace, "rev-parse", "HEAD"), base)

    def test_takeover_releases_account_pause_ownership_after_handing_back_the_candidate(self):
        project_id = self.start()
        self.advance_to_verification()
        self.assertTrue(self.controller.step())
        run_id = self.current()["id"]
        with self.controller.connect() as db:
            run = self.controller.row(db, "runs", run_id)
        self.assertEqual(run["state"], "review")
        self.controller.pause_account(run, AccountPause("paid_cap", {"id": "fixture-neon"}))
        with self.controller.connect() as db:
            project = self.controller.row(db, "projects", project_id)
        self.assertEqual((project["status"], project["account_pause_owner"]), ("paused", run_id))
        self.controller.run_action(run_id, "takeover")
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "taken_over")
        self.assertEqual(git(self.controller.takeover_path(run_id), "rev-parse", "HEAD"), run["candidate_sha"])
        with self.controller.connect() as db:
            project = self.controller.row(db, "projects", project_id)
        self.assertEqual((project["status"], project["account_pause_owner"]), ("paused", None))
        self.controller.project_action(project_id, "resume")
        self.assertEqual(self.controller.state()["projects"][0]["status"], "active")

    def test_control_explains_stopped_review_against_the_exact_candidate(self):
        plan = self.controller.create({"title": "Fix totals", "goal": "Keep nonempty totals", "mode": "pr",
                                       "max_rounds": 0}, "conv_owner")
        self.controller.project_action(plan["id"], "approve", plan["revision"])
        for _ in range(4):
            self.assertTrue(self.controller.step())
        run = self.current()
        self.assertEqual(run["state"], "needs_you")
        chat = ChatFactory(self.controller, "conv_owner")
        receipt = chat.control_run(plan["id"], run["id"], 0)["run"]
        self.assertEqual(receipt["recovery"]["cause"], "review_challenge")
        self.assertEqual(receipt["recovery"]["last_verification"]["candidate_sha"], run["candidate_sha"])
        challenge = next(event for event in self.controller.detail(run["id"])["events"] if event["kind"] == "challenge")
        self.assertEqual(receipt["review"]["finding"], challenge["data"]["finding"])
        self.assertNotIn("request_handback", receipt["recovery"])
        with self.controller.connect(True) as db:
            db.execute("UPDATE runs SET pr=? WHERE id=?", ('{"ci":"stale"}', run["id"]))
        stale = chat.control_run(plan["id"], run["id"], 0)["run"]
        self.assertIsNone(stale["candidate_sha"])
        self.assertNotIn("verification", stale)
        self.assertEqual(stale["recovery"]["cause"], "stale_publication")
        self.assertEqual(stale["recovery"]["last_verification"]["candidate_sha"], run["candidate_sha"])

    def test_failed_managed_build_recovers_after_restart_and_requires_fresh_verification(self):
        project = self.controller.create({
            "title": "Fix totals", "goal": "Retain managed edits", "mode": "pr",
        }, "conv_owner")
        self.controller.project_action(project["id"], "approve", project["revision"])
        base = git(self.controller.repo, "rev-parse", "HEAD")
        replacement = "def total(items):\n    return sum(items or [])\n"

        def build(work, task, prompt, interrupted, **options):
            (work / "orders.py").write_text(replacement)
            raise FencedBuildFailure("Omnigent builder failed (RuntimeError); inspect its session.")

        def verify(work, task, interrupted):
            head = git(work, "rev-parse", "HEAD")
            return [{"name": "Totals", "command": ["test"], "code": 0, "output": head}]

        live = SimpleNamespace(
            base_branch="main", repository="fixture/orders", verifier_image="fixture",
            verify_checks=[{"name": "Totals", "command": ["test"]}], prepare=lambda: base,
            build=build, verify=Mock(side_effect=verify), config={}, omnigent=object(),
        )
        self.controller.live = live
        self.assertTrue(self.controller.step())
        self.assertTrue(self.controller.step())
        failed = self.current()
        self.assertEqual(failed["state"], "needs_you")
        self.assertIsNone(failed["candidate_sha"])
        self.assertIn("Take over", failed["error"])
        events = self.controller.detail(failed["id"])["events"]
        failure = next(event["data"] for event in events if event["kind"] == "error")
        self.assertFalse(any(event["kind"] == "candidate" for event in events))
        self.assertEqual(git(self.controller.repo, "show", f"{failure['workspace_sha']}:orders.py"), replacement.strip())
        live.verify.assert_not_called()

        self.controller = Controller(self.root / "runtime", live)
        with self.assertRaises(KeyError):
            ChatFactory(self.controller, "conv_other").action("takeover", project["id"], run_id=failed["id"])
        chat = ChatFactory(self.controller, "conv_owner")
        receipt = chat.state()["projects"][0]["tasks"][0]["run"]
        self.assertEqual(receipt["events"][-1]["data"]["workspace_sha"], failure["workspace_sha"])
        recovery = chat.control_run(project["id"], failed["id"], 0)["run"]["recovery"]
        self.assertEqual((recovery["cause"], recovery["workspace_sha"]), ("builder_failed", failure["workspace_sha"]))
        request = recovery["request_handback"]
        chat.request_failed_handback(project["id"], failed["id"], request["revision"], request["attempt"],
                                     request["checkpoint_event_id"], request["workspace_sha"])
        self.assertTrue(self.controller.step())
        workspace = self.controller.takeover_path(failed["id"])
        self.assertEqual((workspace / "orders.py").read_text(), replacement)
        self.assertIsNone(self.current()["candidate_sha"])

        with self.controller.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (project["id"],))
        chat.action("reverify", project["id"], run_id=failed["id"])
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["budget_stage"], "verify")
        live.verify.assert_not_called()
        chat.action("renew", project["id"], minutes=5)
        self.assertTrue(self.controller.step())
        current = self.current()
        self.assertEqual(current["state"], "review")
        self.assertEqual(current["candidate_sha"], failure["workspace_sha"])
        verification = self.controller.detail(failed["id"])["events"][-1]["data"]
        self.assertEqual(verification["base"][0]["output"], base)
        self.assertEqual(verification["candidate"][0]["output"], failure["workspace_sha"])

    def test_takeover_claim_can_be_released_as_soon_as_handback_is_visible(self):
        self.start()
        run = self.current()
        self.assertTrue(self.controller.step())
        self.controller.run_action(run["id"], "takeover")
        update = self.controller.update
        handback = []

        def release_on_handback(run, kind, message, **options):
            changed = update(run, kind, message, **options)
            if changed and kind == "taken_over":
                handback.append(self.current())
                self.controller.run_action(run["id"], "release", attempt=run["attempt"])
            return changed

        with patch.object(self.controller, "update", side_effect=release_on_handback):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "taken_over")
        self.assertEqual(self.controller.state()["repository_writers"], [])
        visible, = handback
        self.assertTrue(visible["repository_reserved"])

    def test_takeover_preserves_late_edits_in_a_separate_workspace_per_attempt(self):
        self.start()
        run_id = self.current()["id"]
        base = git(self.controller.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(Conflict, "pin a base"):
            self.controller.run_action(run_id, "takeover")

        def build(work, task, prompt, interrupted, **options):
            attempt = self.current()["attempt"]
            (work / "orders.py").write_text(f"# Managed attempt {attempt}\ndef total(items):\n    return sum(items or [])\n")
            if attempt == 0:
                self.controller.run_action(run_id, "takeover")
            return {}

        self.controller.live = SimpleNamespace(
            base_branch="main", config={}, prepare=lambda: base, build=build, omnigent=object(),
        )
        for _ in range(3):
            self.assertTrue(self.controller.step())
        first = self.controller.takeover_path(run_id)
        self.assertEqual(self.current()["state"], "taken_over")
        self.assertIn("Managed attempt 0", (first / "orders.py").read_text())
        (first / "operator-notes.txt").write_text("Keep the first handback intact.\n")

        restarted = Controller(self.controller.root)
        restarted.recover_repository_writer()
        self.assertTrue(restarted.detail(run_id)["run"]["repository_reserved"])
        with self.assertRaisesRegex(Conflict, "Release or submit"):
            self.controller.run_action(run_id, "retry")
        self.controller.run_action(run_id, "release", attempt=0)
        self.controller.run_action(run_id, "retry")
        update = self.controller.update

        def stop_before_receipt(run, kind, message, **fields):
            if kind == "candidate":
                self.controller.run_action(run_id, "takeover")
            return update(run, kind, message, **fields)

        with patch.object(self.controller, "update", side_effect=stop_before_receipt):
            for _ in range(3):
                self.assertTrue(self.controller.step())
        second = self.controller.takeover_path(run_id, 1)
        self.assertEqual(self.current()["state"], "taken_over")
        self.assertIn("Managed attempt 1", (second / "orders.py").read_text())
        self.assertIn("Managed attempt 0", (first / "orders.py").read_text())
        self.assertTrue((first / "operator-notes.txt").is_file())
        with self.assertRaisesRegex(Conflict, "workspace changed"):
            self.controller.run_action(run_id, "release", attempt=0)
        self.assertTrue(self.current()["repository_reserved"])
        (second / "orders.py").write_text((second / "orders.py").read_text() + "# Operator review\n")
        self.controller.reverify_takeover(run_id)
        final = self.current()
        self.assertEqual(final["state"], "verify")
        self.assertEqual(self.controller.state()["repository_writers"], [])
        reviewed = git(self.controller.repo, "show", f"{final['candidate_sha']}:orders.py")
        self.assertIn("Managed attempt 1", reviewed)
        self.assertIn("Operator review", reviewed)

    def test_changed_remote_base_withholds_the_chat_verification(self):
        project = self.controller.create({
            "title": "Fix totals", "goal": "Keep the approved base", "mode": "pr",
        }, "conv_orders")
        self.controller.project_action(project["id"], "approve", project["revision"])
        for _ in range(22):
            if not self.controller.step():
                break
        run = self.current()
        self.assertEqual(run["state"], "draft")
        self.controller.live = SimpleNamespace(
            base_branch=run["base_branch"], repository="fixture/orders", config={},
            verify_checks=[], verifier_image="fixture",
            status=lambda pr: {**pr, "base_sha": "a" * 40, "ci": "passed"},
        )
        self.controller.run_action(run["id"], "sync")
        displayed = ChatFactory(self.controller, "conv_orders").state()["projects"][0]["tasks"][0]["run"]
        self.assertEqual(displayed["state"], "needs_you")
        self.assertEqual(displayed["pr"]["ci"], "stale")
        self.assertIsNone(displayed["candidate_sha"])
        self.assertEqual(self.current()["candidate_sha"], run["candidate_sha"])

    def test_restored_takeover_receipts_point_at_the_workspace_that_reverifies(self):
        chat_id = "conv_restored_takeover"
        original_chat = ChatFactory(self.controller, chat_id)
        original_chat.stage({"title": "Fix totals", "goal": "Keep the human's retained edit", "mode": "pr"})
        project, = original_chat.state()["projects"]
        original_chat.action("send", project["id"], project["revision"])
        self.assertTrue(self.controller.step())
        run_id = self.current()["id"]
        original_chat.action("takeover", project["id"], run_id=run_id)
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "taken_over")
        original = self.controller.takeover_path(run_id)
        original_source = (original / "orders.py").read_text()

        archive = self.root / "factory.tar.gz"
        destination = self.root / "restored"
        backup(self.controller.root, archive)
        restore(archive, destination)
        restored = Controller(destination)
        self.addCleanup(restored.telemetry.close)
        restored_chat = ChatFactory(restored, chat_id)
        run = restored_chat.state()["projects"][0]["tasks"][0]["run"]
        workspace = destination / "workspaces" / original.name
        for events in (run["events"], restored.detail(run_id)["events"]):
            handed_back, = [event for event in events if event["kind"] == "taken_over"]
            self.assertEqual(handed_back["data"]["workspace"], str(workspace))
        with restored.connect() as db:
            retained_path = db.execute(
                "SELECT json_extract(data,'$.workspace') FROM events WHERE run_id=? AND kind='taken_over'",
                (run_id,),
            ).fetchone()[0]
        self.assertEqual(retained_path, str(original))

        (workspace / "orders.py").write_text(original_source.replace("sum(items)", "sum(items or [])"))
        restored_chat.action("reverify", project["id"], run_id=run_id)
        edited = restored.detail(run_id)["run"]
        self.assertEqual(edited["state"], "verify")
        self.assertIn("sum(items or [])", git(restored.repo, "show", f"{edited['candidate_sha']}:orders.py"))
        self.assertTrue(restored.step())
        verified, = [event["data"] for event in restored.detail(run_id)["events"] if event["kind"] == "verification"]
        self.assertEqual((verified["base_sha"], verified["candidate_sha"], verified["passed"]),
                         (edited["base_sha"], edited["candidate_sha"], True))
        self.assertEqual((original / "orders.py").read_text(), original_source)

    def test_renew_keeps_the_pinned_candidate_and_approved_revision(self):
        project_id = self.start()
        self.advance_to_verification()
        original = self.current()
        with self.controller.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (project_id,))
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["budget_stage"], "verify")
        self.controller.project_action(project_id, "renew", minutes=15)
        self.assertEqual(self.current()["state"], "verify")
        self.assertEqual(self.current()["candidate_sha"], original["candidate_sha"])
        project = self.controller.state()["projects"][0]
        self.assertEqual(project["approved_revision"], 1)
        self.assertEqual(project["approved_at"], 0)
        self.assertGreater(project["budget_renewed_at"], project["approved_at"])

    def test_stop_blocks_unstarted_jobs_and_fences_active_job(self):
        project_id = self.start("auto")
        self.advance_to_verification()
        self.controller.project_action(project_id, "stop")
        project = self.controller.state()["projects"][0]
        self.assertEqual(project["status"], "complete")
        self.assertEqual([task["run"]["state"] for task in project["tasks"]],
                         ["stopping", "cancelled", "cancelled"])
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "cancelled")
        with self.assertRaises(Conflict):
            self.controller.run_action(self.current()["id"], "retry")

    def test_stopping_and_deleting_a_sendoff_require_explicit_operator_claim_release(self):
        chat_id = "conv_control"
        chat = ChatFactory(self.controller, chat_id)
        project = self.controller.create({"title": "Retain operator handback", "goal": "Preserve totals",
                                          "mode": "pr"}, chat_id)
        project_id = project["id"]
        self.controller.project_action(project_id, "approve", project["revision"])
        self.assertTrue(self.controller.step())
        run_id = self.current()["id"]
        self.controller.run_action(run_id, "takeover")
        self.controller.project_action(project_id, "stop")
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "taken_over")
        self.controller.project_action(project_id, "stop")
        self.assertTrue(self.current()["repository_reserved"])
        self.assertFalse(chat.state()["projects"][0]["can_delete_sendoff"])
        with self.assertRaisesRegex(Conflict, "Release editing access"):
            self.controller.delete_chat_sendoff(chat_id, project_id, 1)
        self.assertTrue(self.controller.takeover_path(run_id).exists())
        self.controller.run_action(run_id, "release", attempt=0)
        self.assertTrue(chat.state()["projects"][0]["can_delete_sendoff"])
        self.controller.delete_chat_sendoff(chat_id, project_id, 1)
        self.assertEqual(chat.state()["projects"], [])
        self.assertTrue(self.controller.takeover_path(run_id).exists())

    def test_simultaneous_sendoff_delete_does_not_break_chat_state_poll(self):
        chat_id = "conv_control"
        chat = ChatFactory(self.controller, chat_id)
        project = self.controller.create({"title": "Delete the completed draft", "goal": "Preserve totals",
                                          "mode": "pr"}, chat_id)
        project_id = project["id"]
        self.controller.project_action(project_id, "approve", project["revision"])
        for _ in range(22):
            if not self.controller.step():
                break
        run = self.current()
        self.assertEqual(run["state"], "draft")
        self.controller.project_action(project_id, "stop")
        other = self.controller.create({"title": "Keep this draft", "goal": "Extend totals", "mode": "pr"}, chat_id)
        original_catalog = self.controller.account_catalog

        def delete_after_read(run_id):
            self.assertEqual(run_id, run["id"])
            self.controller.delete_chat_sendoff(chat_id, project_id, 1)
            return original_catalog(run_id)

        with patch.object(self.controller, "account_catalog", side_effect=delete_after_read):
            self.assertEqual(chat.state()["accounts"], original_catalog())
        self.assertEqual([item["id"] for item in chat.state()["projects"]], [other["id"]])

    def test_sendoff_delete_retries_native_cleanup_and_keeps_unrelated_chats(self):
        chat_id, review_id = "conv_control", "conv_pr_observer"
        project = self.controller.create({"title": "Disposable Sendoff", "goal": "Preserve order totals", "mode": "pr"},
                                         chat_id)
        project_id = project["id"]
        self.controller.project_action(project_id, "approve", project["revision"])
        self.assertTrue(self.controller.step())
        run = self.current()
        base = git(self.controller.repo, "rev-parse", "HEAD")

        class NativeError(Exception):
            def __init__(self, status):
                self.status_code = status

        native = OmnigentRunner.__new__(OmnigentRunner)
        native.ui_url = native.url = "https://native.example"
        native.review_session_id = review_id
        native.api_token = lambda _minimum: ""
        labels = {"factory_source_chat": chat_id, "factory_sendoff_id": project_id, "factory_run_id": run["id"]}
        host_id = "b" * 32
        worker_ids = {"conv_builder", "conv_lost_response"}
        present = worker_ids | {chat_id, review_id, "conv_other_run", "conv_copied_metadata"}

        async def list_chats(**options):
            self.assertEqual(options["visibility"], "mine")
            self.assertTrue(options["include_archived"])
            return [SimpleNamespace(id="conv_lost_response", host_id=host_id, labels=labels),
                    SimpleNamespace(id=chat_id, host_id=host_id, labels=labels),
                    SimpleNamespace(id=review_id, host_id=host_id, labels=labels),
                    SimpleNamespace(id="conv_copied_metadata", host_id="c" * 32, labels=labels),
                    SimpleNamespace(id="conv_other_run", host_id=host_id,
                                    labels={**labels, "factory_run_id": "0" * 12})]

        failures = [503]

        async def delete_chat(session_id):
            with self.controller.connect() as db:
                self.assertTrue(self.controller.row(db, "projects", project_id)["worker_cleanup_started_at"])
            if session_id == "conv_lost_response" and failures:
                raise NativeError(failures.pop())
            if session_id not in present:
                raise NativeError(404)
            present.remove(session_id)

        transport = AsyncMock()
        transport.__aenter__.return_value = SimpleNamespace(
            sessions=SimpleNamespace(list=list_chats, delete=delete_chat),
        )
        native.client_factory = Mock(return_value=transport)

        def build(work, task, prompt, interrupted, *, on_session, **options):
            self.controller.record_sendoff_launch(project_id, run["id"], host_id)
            on_session(f"{native.ui_url}/c/conv_builder")
            self.controller.project_action(project_id, "stop")
            self.assertTrue(interrupted())
            raise Interrupted()

        self.controller.live = SimpleNamespace(base_branch="main", config={}, prepare=lambda: base,
                                               build=build, omnigent=native)
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "stopping")
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "cancelled")
        self.controller.live.verify_checks = []
        self.controller.live.repository = "Fixture"
        self.controller.live.verifier_image = "fixture"
        chat = ChatFactory(self.controller, chat_id)
        builder_url = f"{native.ui_url}/c/conv_builder"
        pr_url = "https://github.com/example/orders/pull/42"
        with self.controller.connect(True) as db:
            self.controller.event(db, run["id"], "verification", "Passed the approved orders checks", passed=True)
            self.controller.event(db, run["id"], "draft", "Recorded a draft PR", url=pr_url)
        self.assertEqual(chat.state()["projects"][0]["tasks"][0]["run"]["session_url"], builder_url)
        with patch.dict(sys.modules, {"omnigent_client": SimpleNamespace(OmnigentError=NativeError)}):
            with self.assertRaisesRegex(Conflict, "Try deleting this Sendoff again"):
                self.controller.delete_chat_sendoff(chat_id, project_id, 1)
            self.assertNotIn("conv_builder", present)
            self.assertIn("conv_lost_response", present)
            self.assertEqual(self.current()["id"], run["id"])
            restored = Controller(self.root / "runtime")
            restored.live = self.controller.live
            restored_chat = ChatFactory(restored, chat_id)
            pending = restored_chat.state()["projects"][0]
            self.assertTrue(pending["worker_cleanup_started_at"])
            self.assertTrue(pending["can_delete_sendoff"])
            self.assertEqual(pending["revision"], 1)
            receipt = pending["tasks"][0]["run"]
            control = restored_chat.control_run(project_id, run["id"], 0)
            detail = restored.detail(run["id"])
            for public_run, events in [(receipt, receipt["events"]), (control["run"], control["events"]),
                                       (detail["run"], detail["events"])]:
                self.assertIsNone(public_run["session_url"])
                evidence = {event["kind"]: event["data"] for event in events}
                self.assertNotIn("url", evidence["session"])
                self.assertTrue(evidence["verification"]["passed"])
                self.assertEqual(evidence["draft"]["url"], pr_url)
            self.assertIsNone(restored.state()["projects"][0]["tasks"][0]["run"]["session_url"])
            self.assertEqual(restored.run_record(run["id"])["run"]["session_url"], builder_url)
            self.assertIn("conv_lost_response", present)
            restored.delete_chat_sendoff(chat_id, project_id, 1)
        self.assertEqual(present, {chat_id, review_id, "conv_other_run", "conv_copied_metadata"})
        self.assertEqual(self.controller.state()["projects"], [])

    def test_worker_fence_failure_blocks_retries_until_verified_recovery(self):
        self.start()
        self.advance_to_verification()
        run_id = self.current()["id"]

        def cannot_stop(*args):
            self.controller.run_action(run_id, "takeover")
            raise WorkerFenceError("stop fence failed")

        with patch.object(self.controller, "verify", cannot_stop):
            self.assertTrue(self.controller.step())
        detail = self.controller.detail(run_id)
        self.assertEqual((detail["run"]["state"], detail["run"]["worker_fence"]), ("needs_you", "docker"))
        self.assertIn("quarantined", self.controller.metrics()["worker"]["last_error"])
        self.assertFalse(self.controller.step())
        with self.assertRaises(Conflict):
            self.controller.run_action(run_id, "retry")
        self.controller.recover_fences(("docker",))
        self.assertIsNone(self.controller.detail(run_id)["run"]["worker_fence"])
        with self.controller.connect() as db:
            project = self.controller.row(db, "projects", detail["run"]["project_id"])
        self.assertEqual((project["status"], project["account_pause_owner"]), ("paused", None))

    def test_transient_retry_is_durable_and_keeps_the_same_candidate(self):
        self.start()
        self.advance_to_verification()
        run_id = self.current()["id"]
        old_sha = self.current()["candidate_sha"]
        with patch.object(self.controller, "verify", side_effect=TransientFailure("Temporary gateway failure")):
            self.assertTrue(self.controller.step())
        self.controller = Controller(self.root / "runtime")
        self.assertFalse(self.controller.step())
        with self.controller.connect(True) as db:
            db.execute("UPDATE runs SET retry_after=0 WHERE id=?", (run_id,))
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["candidate_sha"], old_sha)
        metrics = self.controller.metrics()
        self.assertEqual(metrics["event_counts"]["infra_retry"], 1)
        self.assertEqual(metrics["checks"]["receipts"], 1)
        self.assertEqual(next(stage["count"] for stage in metrics["stages"] if stage["stage"] == "verify"), 2)

    def test_github_rate_limit_sets_a_later_retry_deadline(self):
        self.start()
        self.advance_to_verification()
        run_id = self.current()["id"]
        hint = 120
        now = time()
        limited = GitHubRateLimited("GET", "/repos/fixture/orders/pulls/1", 429, hint)
        with (
            patch("factory.engine.time.time", return_value=now),
            patch.object(self.controller, "verify", side_effect=limited) as verify,
        ):
            self.assertTrue(self.controller.step())
            self.assertFalse(self.controller.step())
            verify.assert_called_once()
        run = self.controller.detail(run_id)["run"]
        self.assertEqual(run["retry_after"], now + hint)
        self.assertEqual(run["infra_retries"], 1)

    def test_verified_profile_change_blocks_work_until_new_approval(self):
        skills = self.root / "skills"
        skill = skills / "evidence" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: evidence\ndescription: Check the proof.\n---\nReview tests.\n")
        skill_entry = {"file": "evidence/SKILL.md", "sha256": hashlib.sha256(skill.read_bytes()).hexdigest(),
                       "roles": ["reviewer"]}
        config = {"skills_dir": str(skills), "profiles": {"quality": {"skills": [skill_entry]}}}
        registry = Profiles(config)
        self.assertEqual(registry.instructions("quality", "builder"), "")
        self.assertIn("Review tests", registry.instructions("quality", "reviewer"))
        self.controller = Controller(self.root / "runtime", profiles=registry)
        self.start(profile="quality")
        skill.write_text(skill.read_text().replace("Review tests", "Add reproduction steps"))
        with self.assertRaisesRegex(ValueError, "Skill changed after approval"):
            Profiles(config)
        skill_entry["sha256"] = hashlib.sha256(skill.read_bytes()).hexdigest()
        self.controller = Controller(self.root / "runtime", profiles=Profiles(config))
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["state"], "needs_you")
        self.assertIn("skill profile", self.current()["error"])

    def test_native_review_attachment_can_recover_without_reopening_the_draft(self):
        linked = {"review_session_id": "review", "review_session_url": "https://fixture.invalid/c/review"}
        attach = Mock(side_effect=[RuntimeError("internal fixture failure"), linked])
        self.controller.live = SimpleNamespace(
            omnigent=SimpleNamespace(review_session_id="review", attach_pr=attach)
        )
        draft = {"url": "https://github.com/example/demo/pull/1", "state": "open", "number": 1, "commit": "a" * 40}
        with patch.object(self.controller, "stage_approval_change", return_value=None):
            failed = self.controller.native_review(draft, None, project={})
            recovered = self.controller.native_review(draft, failed, project={})
        self.assertEqual(failed["commit"], draft["commit"])
        self.assertIn("review_error", failed)
        self.assertNotIn("internal fixture failure", failed["review_error"])
        self.assertEqual(recovered, {**draft, **linked})
        with patch.object(self.controller, "stage_approval_change") as check_approval:
            self.assertEqual(self.controller.native_review(draft, recovered, project={}), recovered)
        check_approval.assert_not_called()
        self.assertEqual(attach.call_count, 2)


if __name__ == "__main__":
    unittest.main()
