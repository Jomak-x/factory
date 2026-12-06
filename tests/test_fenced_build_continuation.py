"""Exercise deadline recovery with the normal controller, Git and SQLite."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from json import dumps
from pathlib import Path
from sqlite3 import OperationalError
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from evidence_fixture import write_fixture_evidence
from factory import demo, repository_writes
from factory.accounts import AccountPause, Route
from factory.chat import ChatFactory
from factory.engine import CONTINUATION_PROJECT_HOLD, Conflict, Controller, deadline
from factory.gitops import Interrupted, WorkerFenceError, git
from factory.live import FactoryLive
from factory.omnigent_runner import CODEX_TURN_RECEIPT_MARGIN_SECONDS, FencedBuildFailure, FencedTurnDeadline
from test_parallel_verification import OfflineLive


class ContinuationTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        seed = Controller(root)
        seed.telemetry.close()
        self.live = OfflineLive(seed.repo, parallel=False)
        self.live.repository_write_reservations = True
        self.live.omnigent = SimpleNamespace(split_codex=True, split_prompt_bytes=lambda prompt: prompt.encode())
        self.live.builder_instructions = FactoryLive.builder_instructions
        self.live.build = self.build
        self.starts = []
        self.first_error = FencedTurnDeadline("a" * 32)
        self.first_edit = "orders.py"
        self.after_first = lambda: None
        self.continue_result = lambda work: {}
        self.route = Route("codex", "Fixture Codex", "subscription", "split", user_id="user", workspace_id="workspace")
        self.account = SimpleNamespace(
            route=self.route, model="fixture-codex", options={}, check=lambda: {"ordinary_usage_allowed": True},
        )
        self.controller = Controller(root, self.live)
        self.attach(self.controller)
        self.controller.save_policy("global", 0, {"publish": "ask"})
        self.chat = ChatFactory(self.controller, "source")
        self.chat.stage({"title": "Fix totals", "goal": "Preserve totals across continuation", "mode": "pr",
                         "tasks": [{**demo.TASKS[0], "write_paths": ["orders.py"]}]})
        project, = self.chat.state()["projects"]
        self.project = project["id"]
        with self.assertRaises(Conflict):
            self.chat.action("send", self.project, project["revision"] + 1)
        self.assertEqual(self.starts, [])
        self.chat.action("send", self.project, project["revision"])
        project, = self.chat.state()["projects"]
        self.run = project["tasks"][0]["run"]["id"]
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["run"]["state"], "build")

    def attach(self, controller):
        self.addCleanup(controller.telemetry.close)
        controller.chat_fixture_model = True
        controller.accounts.routes[self.route.id] = self.route
        controller.account_binding = lambda _: self.account

    def current(self):
        return self.controller.run_record(self.run)

    def receipts(self, kind):
        return [event["data"] for event in self.current()["events"] if event["kind"] == kind]

    def build(self, work, task, prompt, interrupted, *, account, continuation_deadline=None, capture_interrupted=None,
              on_deadline_recovery=None, **_):
        if self.live.omnigent.split_codex and on_deadline_recovery:
            on_deadline_recovery()
        self.starts.append((git(work, "rev-parse", "HEAD"), account, continuation_deadline, prompt))
        if len(self.starts) == 1:
            if self.first_edit:
                (work / self.first_edit).write_text("def total(items):\n    return sum(items or [])\n")
            self.after_first()
            raise self.first_error
        self.capture_interrupted = capture_interrupted
        if self.controller.repository_write_reservations:
            with self.controller.connect() as db:
                writer, = self.controller.repository_writers(db)
                self.assertEqual((writer["run_id"], writer["paths"]), (self.run, ["orders.py"]))
        self.assertEqual((work / "orders.py").read_text(), "def total(items):\n    return sum(items or [])\n")
        write_fixture_evidence(work, prompt)
        return self.continue_result(work)

    def advance(self, state):
        for _ in range(12):
            if self.current()["run"]["state"] == state:
                return self.current()["run"]
            if not self.controller.step():
                break
        self.fail(self.current()["run"])

    def takeover(self):
        self.controller.run_action(self.run, "takeover")
        self.advance("taken_over")
        receipt, = self.receipts("taken_over")
        return Path(receipt["workspace"])

    def fail_account_stop_receipt(self):
        original = self.controller.event

        def event(db, run_id, kind, message, **data):
            if kind == "error" and data.get("reason") == "quota":
                raise OperationalError("Fixture ledger busy")
            return original(db, run_id, kind, message, **data)

        return patch.object(self.controller, "event", side_effect=event)

    def unreadable_continuation_ref(self):
        original = self.controller.checkpoint_at_ref

        def read_ref(ref):
            if "/continuation-" in ref:
                raise RuntimeError("Fixture continuation ref unreadable")
            return original(ref)

        return patch.object(self.controller, "checkpoint_at_ref", side_effect=read_ref)

    def leave_continuation_pending(self):
        def fail(_):
            raise RuntimeError("Fixture transport stopped without a terminal receipt")

        self.continue_result = fail
        with patch.object(self.controller, "finish_build_continuations"):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertEqual(self.receipts("build_continuation_outcome"), [])

    def request_takeover_before_the_first_checkpoint_receipt(self):
        original = self.controller.record_build_deadline

        def request_takeover(run, account, checkpoint, error):
            self.controller.run_action(self.run, "takeover")
            return original(run, account, checkpoint, error)

        with (patch.object(self.controller, "record_build_deadline", side_effect=request_takeover),
              patch.object(self.controller, "capture_takeover")):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["run"]["state"], "stopping")
        self.assertEqual(self.receipts("build_deadline_checkpoint"), [])

    def test_exact_checkpoint_goes_through_verification_and_explicit_publication(self):
        original = self.current()
        ready = self.advance("ready_to_publish")
        checkpoint, = self.receipts("build_deadline_checkpoint")
        decision, = self.receipts("build_continuation_dispatch")
        outcome, = self.receipts("build_continuation_outcome")
        base, first_account, first_limit, _ = self.starts[0]
        resumed, second_account, second_limit, prompt = self.starts[1]
        self.assertEqual(base, original["run"]["base_sha"])
        self.assertEqual(resumed, checkpoint["workspace_sha"])
        self.assertIn(resumed, prompt)
        self.assertEqual(decision["workspace_sha"], resumed)
        self.assertEqual((decision["attempt"], decision["round"], decision["candidate_sha"]),
                         (original["run"]["attempt"], original["run"]["round"], original["run"]["candidate_sha"]))
        self.assertIs(first_account, second_account)
        self.assertIsNone(first_limit)
        self.assertEqual(second_limit, deadline(original["project"]))
        candidate = ready["candidate_sha"]
        self.assertEqual(outcome["candidate_sha"], candidate)
        self.assertIn(("totals", candidate), self.live.checked)
        self.assertEqual(self.live.published, [])
        with self.assertRaises(Conflict):
            self.controller.approve_user_publication("source", self.project, self.run, base)
        self.controller.approve_user_publication("source", self.project, self.run, candidate)
        draft = self.advance("draft")["pr"]
        self.assertEqual(draft["commit"], candidate)
        self.assertTrue(draft["is_draft"])

    def test_second_deadline_retains_latest_valid_changes_and_stops(self):
        def another_deadline(work):
            with (work / "orders.py").open("a") as source:
                source.write("# second partial edit\n")
            raise FencedTurnDeadline("b" * 32)

        self.continue_result = another_deadline
        self.advance("needs_you")
        self.assertEqual(len(self.starts), 2)
        self.assertEqual(len(self.receipts("build_continuation_dispatch")), 1)
        workspace = self.takeover()
        self.assertIn("# second partial edit", (workspace / "orders.py").read_text())
        self.assertEqual(self.live.checked, [])
        self.assertEqual(self.live.published, [])

    def test_resumed_account_pause_leaves_only_operator_recovery(self):
        def pause(work):
            with (work / "orders.py").open("a") as source:
                source.write("# latest checkpoint before quota pause\n")
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = pause
        self.controller.repository_write_reservations = False
        self.advance("needs_you")
        self.assertEqual(self.receipts("account_pause"), [])
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertIn("Take over", self.current()["run"]["error"])
        self.assertFalse(self.controller.step())
        self.assertEqual(len(self.starts), 2)
        self.assertIn("# latest checkpoint before quota pause", (self.takeover() / "orders.py").read_text())

    def test_account_stop_that_crosses_expiry_still_pauses_the_project(self):
        def account_stop(work):
            with (work / "orders.py").open("a") as source:
                source.write("# checkpoint at project expiry\n")
            raise AccountPause("authorization", {"id": "codex"})

        initial_save = self.controller.fenced_build_checkpoint

        def finish_after_expiry(work, run, paths, name, **options):
            saved = initial_save(work, run, paths, name, **options)
            if name == "continuation-pause":
                with self.controller.connect(True) as db:
                    db.execute("UPDATE projects SET approved_at=? WHERE id=?", (time() - 7200, self.project))
            return saved

        self.continue_result = account_stop
        with patch.object(self.controller, "fenced_build_checkpoint", side_effect=finish_after_expiry):
            self.advance("needs_you")
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertEqual(self.receipts("account_pause"), [])
        self.assertIn("# checkpoint at project expiry", (self.takeover() / "orders.py").read_text())

    def test_account_stop_pauses_the_project_when_takeover_is_already_requested(self):
        def stop(work):
            with (work / "orders.py").open("a") as source:
                source.write("# latest edit at handback\n")
            self.controller.run_action(self.run, "takeover")
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        self.advance("taken_over")
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertEqual(self.receipts("account_pause"), [])
        receipt, = self.receipts("taken_over")
        self.assertIn("# latest edit at handback", (Path(receipt["workspace"]) / "orders.py").read_text())

    def test_account_stop_pauses_siblings_without_overriding_run_cancellation(self):
        def stop(_):
            self.controller.run_action(self.run, "cancel")
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        self.advance("cancelled")
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertEqual(self.receipts("account_pause"), [])
        self.assertEqual(len(self.starts), 2)
        self.assertEqual(self.live.checked, [])

    def test_shutdown_keeps_a_confirmed_continuation_account_stop(self):
        def stop(work):
            with (work / "orders.py").open("a") as source:
                source.write("# retained during controller shutdown\n")
            self.controller.halt.set()
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        self.advance("needs_you")
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertEqual(self.receipts("account_pause"), [])
        self.controller.halt.clear()
        self.assertIn("# retained during controller shutdown", (self.takeover() / "orders.py").read_text())

    def test_account_stop_is_recorded_during_a_manual_project_pause(self):
        def stop(_):
            self.controller.project_action(self.project, "pause")
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        self.advance("needs_you")
        project = self.current()["project"]
        self.assertEqual((project["status"], project["account_pause_owner"]), ("paused", CONTINUATION_PROJECT_HOLD))
        self.assertTrue(any(entry.get("reason") == "quota" for entry in self.receipts("error")))
        self.assertEqual(self.receipts("account_pause"), [])
        self.controller.project_action(self.project, "resume")
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertFalse(self.controller.step())

    def test_sibling_account_resume_cannot_release_a_confirmed_continuation_hold(self):
        with self.controller.connect(True) as db:
            sibling_id = self.controller.queue(db, self.project, demo.TASKS[1])

        def stop(_):
            with self.controller.connect(True) as db:
                db.execute("UPDATE projects SET status='paused',account_pause_owner=? WHERE id=?",
                           (sibling_id, self.project))
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        self.advance("needs_you")
        with self.controller.connect(True) as db:
            sibling = self.controller.row(db, "runs", sibling_id)
            project = self.controller.row(db, "projects", self.project)
            self.controller.resume_checkpoint_project(db, sibling, project, {})
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertFalse(self.controller.step())
        self.controller.project_action(self.project, "resume")
        self.assertEqual(self.current()["project"]["status"], "active")
        self.assertEqual(self.current()["run"]["state"], "needs_you")

    def test_account_stop_is_recorded_while_a_different_project_is_fenced(self):
        other = self.controller.create({"title": "Other fixture", "goal": "Hold an unrelated writer", "mode": "pr",
                                        "tasks": demo.TASKS[:1]})
        self.controller.project_action(other["id"], "approve", other["revision"])

        def stop(_):
            with self.controller.connect(True) as db:
                db.execute("UPDATE runs SET worker_fence='docker' WHERE project_id=?", (other["id"],))
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        with patch.object(self.controller, "side_executor", object()):
            self.advance("needs_you")
            self.assertFalse(self.controller.step())
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertTrue(any(entry.get("reason") == "quota" for entry in self.receipts("error")))

    def test_account_pause_during_preflight_preserves_the_first_checkpoint(self):
        def pause():
            raise AccountPause("quota", {"id": "codex"})

        self.account.check = pause
        self.advance("needs_you")
        self.assertEqual(self.receipts("account_pause"), [])
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])
        self.assertEqual(len(self.starts), 1)
        checkpoint, = self.receipts("build_deadline_checkpoint")
        self.assertEqual(git(self.takeover(), "rev-parse", "HEAD"), checkpoint["workspace_sha"])

    def test_late_takeover_keeps_a_new_checkpoint_when_the_worker_asks_a_question(self):
        def question(work):
            with (work / "orders.py").open("a") as source:
                source.write("# latest checkpoint during takeover\n")
            return {"reply": {"question": "Fixture question"}}

        original_save = self.controller.fenced_build_checkpoint

        def stop_before_recording(work, run, paths, name, **options):
            saved = original_save(work, run, paths, name, **options)
            if name == "continuation-result":
                self.controller.run_action(self.run, "takeover")
            return saved

        self.continue_result = question
        with patch.object(self.controller, "fenced_build_checkpoint", side_effect=stop_before_recording):
            self.advance("taken_over")
        receipt, = self.receipts("taken_over")
        self.assertIn("# latest checkpoint during takeover", (Path(receipt["workspace"]) / "orders.py").read_text())

    def test_failed_account_stop_transaction_still_holds_siblings_and_keeps_the_checkpoint(self):
        original_checkpoint = self.controller.fenced_build_checkpoint

        def stop(work):
            with (work / "orders.py").open("a") as source:
                source.write("# retained after a failed account-stop transaction\n")
            raise AccountPause("quota", {"id": "codex"})

        def checkpoint(work, run, paths, name, **options):
            if name == "continuation-pause":
                self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
            return original_checkpoint(work, run, paths, name, **options)

        self.continue_result = stop
        with (
            self.fail_account_stop_receipt(),
            patch.object(self.controller, "fenced_build_checkpoint", side_effect=checkpoint),
        ):
            self.advance("needs_you")
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
        self.assertTrue(self.receipts("build_continuation_outcome"))
        self.assertIn("# retained after a failed account-stop transaction", (self.takeover() / "orders.py").read_text())

    def test_account_stop_hold_survives_unreadable_checkpoint_repository(self):
        original_checkpoint = self.controller.fenced_build_checkpoint
        original_ref = self.controller.checkpoint_at_ref

        def stop(_):
            raise AccountPause("quota", {"id": "codex"})

        def checkpoint(work, run, paths, name, **options):
            if name == "continuation-pause":
                raise RuntimeError("Fixture Git unavailable")
            return original_checkpoint(work, run, paths, name, **options)

        def read_ref(ref):
            if "/continuation-" in ref:
                raise RuntimeError("Fixture Git unavailable")
            return original_ref(ref)

        self.continue_result = stop
        with (
            self.fail_account_stop_receipt(),
            patch.object(self.controller, "fenced_build_checkpoint", side_effect=checkpoint),
            patch.object(self.controller, "checkpoint_at_ref", side_effect=read_ref),
            self.assertRaisesRegex(RuntimeError, "Fixture Git unavailable"),
        ):
            self.controller.step()
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
        with self.controller.connect() as db:
            pending, = self.controller.pending_build_continuations(db, self.run)
        self.assertTrue(pending["dispatched"])

    def test_confirmed_account_stop_holds_after_a_policy_change(self):
        def stop(_):
            self.controller.save_policy("global", 1, {"publish": "auto"})
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        self.advance("needs_you")
        self.controller.save_policy("global", 2, {"publish": "ask"})
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
        self.assertTrue(any(entry.get("reason") == "quota" for entry in self.receipts("error")))

    def test_account_stop_survives_failed_checkpoint_receipt(self):
        def stop(work):
            with (work / "orders.py").open("a") as source:
                source.write("# retained after two failed ledger writes\n")
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        with (
            self.fail_account_stop_receipt(),
            patch.object(self.controller, "build_continuation_checkpoint", side_effect=OperationalError("Fixture ledger busy")),
        ):
            self.advance("needs_you")
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
        self.assertIn("# retained after two failed ledger writes", (self.takeover() / "orders.py").read_text())

    def test_an_unverified_stop_receipt_holds_siblings_and_preserves_the_fenced_checkpoint(self):
        def stop(work):
            with (work / "orders.py").open("a") as source:
                source.write("# retained after an unverified broker stop\n")
            raise AccountPause("stop_unconfirmed", {"id": "codex"})

        self.continue_result = stop
        self.advance("needs_you")
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
        self.assertTrue(any(entry.get("reason") == "stop_unconfirmed" for entry in self.receipts("error")))
        self.assertIn("# retained after an unverified broker stop", (self.takeover() / "orders.py").read_text())

    def test_account_stop_that_cannot_be_written_halts_until_restart(self):
        def stop(work):
            with (work / "orders.py").open("a") as source:
                source.write("# saved while the account stop could not be written\n")
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = stop
        with patch.object(self.controller, "pause_continuation_account", side_effect=OperationalError("Fixture ledger busy")):
            self.assertTrue(self.controller.step())
        self.assertTrue(self.controller.halt.is_set())
        self.assertFalse(self.controller.step())
        with self.controller.connect() as db:
            pending, = self.controller.pending_build_continuations(db, self.run)
        self.assertTrue(pending["dispatched"])
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        self.controller.recover_repository_writer()
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
        self.assertIn("# saved while the account stop could not be written", (self.takeover() / "orders.py").read_text())

    def test_unrecorded_preflight_stop_also_holds_the_project_after_restart(self):
        def stop():
            raise AccountPause("quota", {"id": "codex"})

        self.account.check = stop
        with patch.object(self.controller, "pause_continuation_account", side_effect=OperationalError("Fixture ledger busy")):
            self.assertTrue(self.controller.step())
        self.assertTrue(self.controller.halt.is_set())
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        self.controller.recover_repository_writer()
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)

    def test_live_reconciliation_of_an_interrupted_preflight_keeps_the_project_hold(self):
        def stop():
            raise AccountPause("quota", {"id": "codex"})

        self.account.check = stop
        with patch.object(self.controller, "pause_continuation_account", side_effect=OperationalError("Fixture ledger busy")):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        with patch.object(self.controller, "finish_build_continuations", side_effect=OperationalError("Fixture ledger busy")):
            self.controller.recover_repository_writer()
        self.assertEqual(self.receipts("build_continuation_outcome"), [])
        self.assertFalse(self.controller.step())
        self.assertTrue(self.receipts("build_continuation_outcome"))
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)

    def test_busy_account_before_dispatch_does_not_pause_siblings(self):
        def busy():
            raise AccountPause("account_busy", {"id": "codex"})

        self.account.check = busy
        self.advance("needs_you")
        self.assertEqual(self.current()["project"]["status"], "active")
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])
        self.assertIn("sum(items or [])", (self.takeover() / "orders.py").read_text())

    def test_broker_refusal_after_dispatch_does_not_pause_siblings_or_replay(self):
        def refuse(_):
            raise AccountPause("account_busy", {"id": "codex"})

        self.continue_result = refuse
        self.advance("needs_you")
        self.assertEqual(self.current()["project"]["status"], "active")
        dispatch, = self.receipts("build_continuation_dispatch")
        outcome, = self.receipts("build_continuation_outcome")
        self.assertEqual(outcome["checkpoint_event_id"], dispatch["checkpoint_event_id"])
        self.assertEqual(len(self.starts), 2)
        self.assertFalse(self.controller.step())
        self.assertIn("sum(items or [])", (self.takeover() / "orders.py").read_text())

    def test_recorded_contention_stays_nonblocking_after_finalization_fails(self):
        def busy():
            raise AccountPause("account_busy", {"id": "codex"})

        self.account.check = busy
        with (patch.object(self.controller, "finish_build_continuations", side_effect=OperationalError("Fixture ledger busy")),
              self.assertRaisesRegex(OperationalError, "Fixture ledger busy")):
            self.controller.step()
        self.assertEqual(self.receipts("build_continuation_outcome"), [])
        self.assertFalse(self.controller.step())
        self.assertTrue(self.receipts("build_continuation_outcome"))
        self.assertEqual(self.current()["project"]["status"], "active")

    def test_account_stop_survives_restart_before_the_new_checkpoint_receipt(self):
        class LostController(BaseException):
            pass

        def pause(work):
            with (work / "orders.py").open("a") as source:
                source.write("# retained through account-stop restart\n")
            raise AccountPause("quota", {"id": "codex"})

        self.continue_result = pause
        with (patch.object(self.controller, "build_continuation_checkpoint", side_effect=LostController),
              patch.object(self.controller, "finish_build_continuations"), self.assertRaises(LostController)):
            self.controller.step()
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        self.controller.recover_repository_writer()
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertEqual(self.receipts("account_pause"), [])
        self.assertIn("# retained through account-stop restart", (self.takeover() / "orders.py").read_text())

    def test_validated_reversion_is_retained_for_takeover_without_verification(self):
        base = self.current()["run"]["base_sha"]

        def revert(work):
            git(work, "add", "--all")
            git(work, "restore", "--source", base, "--staged", "--worktree", ".")
            return {}

        self.continue_result = revert
        self.advance("needs_you")
        self.assertEqual(self.live.checked, [])
        self.assertEqual(self.live.published, [])
        workspace = self.takeover()
        self.assertEqual(git(workspace, "rev-parse", "HEAD^{tree}"), git(workspace, "rev-parse", f"{base}^{{tree}}"))

    def test_invalid_continuation_preserves_first_checkpoint(self):
        def outside_scope(work):
            (work / "outside.py").write_text("Outside the approved edit claim\n")
            return {}

        self.continue_result = outside_scope
        self.advance("needs_you")
        workspace = self.takeover()
        checkpoint, = self.receipts("build_deadline_checkpoint")
        self.assertEqual(git(workspace, "rev-parse", "HEAD"), checkpoint["workspace_sha"])
        self.assertFalse((workspace / "outside.py").exists())

    def test_paused_continuation_saves_fenced_edits_before_any_takeover_request(self):
        def pause(work):
            self.controller.project_action(self.project, "pause")
            if self.capture_interrupted():
                with (work / "orders.py").open("a") as source:
                    source.write("# fenced edits at plain project pause\n")
            raise Interrupted()

        self.continue_result = pause
        self.advance("needs_you")
        self.assertIn("# fenced edits at plain project pause", (self.takeover() / "orders.py").read_text())

    def test_mayhem_exit_still_allows_admitted_verification_to_drain(self):
        with self.controller.connect(True) as db:
            db.execute("""UPDATE projects SET mode='mayhem', status='complete', mayhem_exited=1,
                account_pause_owner=? WHERE id=?""", (CONTINUATION_PROJECT_HOLD, self.project))
            db.execute("UPDATE runs SET state='verify' WHERE id=?", (self.run,))
        item = self.controller.next_run()
        self.assertIsNotNone(item)
        self.assertEqual(item[0]["state"], "verify")
        with self.controller.connect(True) as db:
            db.execute("UPDATE runs SET state='queued' WHERE id=?", (self.run,))
        self.assertIsNone(self.controller.next_run())

    def test_generic_fenced_failure_does_not_continue(self):
        self.first_error = FencedBuildFailure("Fixture transport failed")
        self.advance("needs_you")
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])

    def test_ineligible_builder_takeover_does_not_probe_a_deadline_ref(self):
        self.live.omnigent.split_codex = False
        self.first_error = FencedBuildFailure("Fixture non-split worker failed")
        self.advance("needs_you")
        with patch.object(self.controller, "checkpoint_at_ref", side_effect=RuntimeError("Unused ref lookup failed")) as lookup:
            workspace = self.takeover()
        lookup.assert_not_called()
        self.assertIn("sum(items or [])", (workspace / "orders.py").read_text())
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])

    def test_unapproved_checkpoint_does_not_continue(self):
        self.first_edit = "outside.py"
        self.advance("needs_you")
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(self.receipts("build_deadline_checkpoint"), [])
        self.assertFalse((self.takeover() / "outside.py").exists())

    def test_expiry_prevents_dispatch(self):
        def expire():
            with self.controller.connect(True) as db:
                db.execute("UPDATE projects SET approved_at=? WHERE id=?", (time() - 7200, self.project))

        self.account.check = lambda: (expire() or {"ordinary_usage_allowed": True})
        self.advance("needs_you")
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])
        self.assertIn("sum(items or [])", (self.takeover() / "orders.py").read_text())

    def test_receipt_time_margin_does_not_admit_a_hopeless_dispatch(self):
        with self.controller.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=? WHERE id=?",
                       (time() - 30 * 60 + CODEX_TURN_RECEIPT_MARGIN_SECONDS, self.project))
        self.advance("needs_you")
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])
        self.assertIn("sum(items or [])", (self.takeover() / "orders.py").read_text())

    def test_crash_after_the_first_git_save_recovers_the_original_checkpoint(self):
        class LostController(BaseException):
            pass

        with patch.object(self.controller, "record_build_deadline", side_effect=LostController), self.assertRaises(LostController):
            self.controller.step()
        self.assertEqual(self.receipts("build_deadline_checkpoint"), [])
        other = self.controller.create({"title": "Other project", "goal": "Allow unrelated work", "mode": "pr",
                                        "tasks": [{**demo.TASKS[0], "write_paths": ["unrelated.py"]}]})
        self.controller.project_action(other["id"], "approve", other["revision"])
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)

        def failed_ref_read(path, *args):
            if args[0] in {"for-each-ref", "rev-parse"} and "turn-deadline-" in args[-1]:
                raise RuntimeError("Fixture Git ref read failed")
            return git(path, *args)

        with patch("factory.engine.git", side_effect=failed_ref_read):
            self.controller.recover_repository_writer()
            self.assertTrue(self.controller.step())
            with self.controller.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM runs WHERE project_id=?", (other["id"],)).fetchone()[0], "build")
            self.assertEqual(self.receipts("build_deadline_checkpoint"), [])
        self.controller.stop_project(other["id"])
        self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertEqual(self.current()["project"]["status"], "active")
        self.assertFalse(self.controller.step())
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(self.receipts("build_continuation_dispatch"), [])
        saved, = self.receipts("build_deadline_checkpoint")
        workspace = self.takeover()
        self.assertEqual(git(workspace, "rev-parse", "HEAD"), saved["workspace_sha"])
        self.assertIn("sum(items or [])", (workspace / "orders.py").read_text())

    def test_deferred_lookup_without_a_checkpoint_releases_the_original_builder_claim(self):
        class LostController(BaseException):
            pass

        with (patch.object(self.controller, "fenced_build_checkpoint", side_effect=LostController),
              patch.object(repository_writes, "release"), self.assertRaises(LostController)):
            self.controller.step()
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        with patch.object(self.controller, "checkpoint_at_ref", side_effect=RuntimeError("Fixture ref read unavailable")):
            self.controller.recover_repository_writer()
        with self.controller.connect() as db:
            claim, = self.controller.repository_writers(db)
        self.assertEqual(claim["run_id"], self.run)
        self.controller.project_action(self.project, "pause")
        self.assertFalse(self.controller.step())
        self.assertEqual(self.receipts("build_deadline_checkpoint"), [])
        with self.controller.connect() as db:
            self.assertEqual(self.controller.repository_writers(db), [])

    def test_live_first_checkpoint_receipt_failure_blocks_retry_until_git_is_reconciled(self):
        with patch.object(self.controller, "record_build_deadline", side_effect=OperationalError("Fixture ledger busy")):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertEqual(self.receipts("build_deadline_checkpoint"), [])
        with self.assertRaisesRegex(Conflict, "before retrying"):
            self.controller.run_action(self.run, "retry")
        self.assertFalse(self.controller.step())
        saved, = self.receipts("build_deadline_checkpoint")
        self.assertEqual(git(self.takeover(), "rev-parse", "HEAD"), saved["workspace_sha"])
        self.assertEqual(len(self.starts), 1)

    def test_discarding_a_stale_deferred_attempt_releases_its_builder_claim(self):
        self.request_takeover_before_the_first_checkpoint_receipt()
        original = self.current()["run"]
        with self.controller.connect(True) as db:
            self.assertTrue(repository_writes.reserve(db, original, "builder", ["orders.py"]))
            db.execute("UPDATE runs SET attempt=attempt+1,state='queued',stop_action=NULL WHERE id=?", (self.run,))
        self.controller.deferred_deadline_runs[self.run] = (self.project, original["attempt"], original["round"])
        self.controller.project_action(self.project, "pause")
        self.assertFalse(self.controller.step())
        with self.controller.connect() as db:
            self.assertEqual(self.controller.repository_writers(db), [])

    def test_crash_between_git_save_and_ledger_reconciles_the_latest_checkpoint(self):
        class LostController(BaseException):
            pass

        def add_more(work):
            with (work / "orders.py").open("a") as source:
                source.write("# saved to Git before the ledger write\n")
            return {}

        self.continue_result = add_more
        with (patch.object(self.controller, "build_continuation_checkpoint", side_effect=LostController),
              patch.object(self.controller, "finish_build_continuations"), self.assertRaises(LostController)):
            self.controller.step()
        self.assertEqual(self.receipts("build_continuation_checkpoint"), [])
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        self.controller.recover_repository_writer()
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertFalse(self.controller.step())
        self.assertEqual(len(self.starts), 2)
        outcome, = self.receipts("build_continuation_outcome")
        legacy_checkpoint, = self.receipts("error")
        self.assertEqual(legacy_checkpoint["workspace_sha"], outcome["workspace_sha"])
        workspace = self.takeover()
        self.assertEqual(git(workspace, "rev-parse", "HEAD"), outcome["workspace_sha"])
        self.assertIn("# saved to Git before the ledger write", (workspace / "orders.py").read_text())

    def test_quarantined_stop_race_keeps_siblings_paused_after_fence_recovery(self):
        def cannot_stop(_):
            self.controller.run_action(self.run, "takeover")
            raise WorkerFenceError("unconfirmed fixture stop")

        self.continue_result = cannot_stop
        with patch.object(self.controller, "side_executor", object()):
            self.assertTrue(self.controller.step())
        record = self.current()
        self.assertEqual(record["run"]["state"], "stopping")
        self.assertEqual(record["run"]["worker_fence"], "docker")
        self.assertEqual(record["project"]["status"], "paused")
        self.controller.recover_fences(("docker",))
        self.controller.recover_repository_writer()
        self.advance("taken_over")
        self.assertEqual(self.current()["project"]["status"], "paused")

    def test_failed_stop_keeps_writer_quarantined(self):
        def no_fence(_):
            raise WorkerFenceError("unconfirmed fixture stop")

        self.continue_result = no_fence
        blocked = self.advance("needs_you")
        self.assertEqual(blocked["worker_fence"], "docker")
        self.assertEqual(self.receipts("build_continuation_outcome")[0]["outcome"], "quarantined")
        with self.controller.connect() as db:
            writer, = self.controller.repository_writers(db)
            self.assertEqual(writer["run_id"], self.run)
        with self.assertRaises(Conflict):
            self.controller.run_action(self.run, "takeover")

    def test_restart_holds_unfinalized_dispatch_already_stopped_for_operator_review(self):
        def fail(_):
            raise RuntimeError("Fixture transport stopped without a terminal receipt")

        self.continue_result = fail
        with patch.object(self.controller, "finish_build_continuations"):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertEqual(self.current()["project"]["status"], "active")
        self.assertEqual(self.receipts("build_continuation_outcome"), [])
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        self.controller.recover_repository_writer()
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertFalse(self.controller.step())
        self.assertEqual(len(self.starts), 2)

    def test_dispatched_continuation_without_a_terminal_receipt_holds_siblings(self):
        def fail(_):
            raise RuntimeError("Fixture transport stopped without a terminal receipt")

        self.continue_result = fail
        self.advance("needs_you")
        outcome, = self.receipts("build_continuation_outcome")
        self.assertTrue(outcome["dispatched"])
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)

    def test_prerequisite_invalidation_does_not_acknowledge_an_unresolved_continuation(self):
        before = self.current()["run"]

        def invalidate(_):
            with self.controller.connect(True) as db:
                project = self.controller.row(db, "projects", self.project)
                child = {**project["tasks"][0], "depends": ["prerequisite"]}
                self.controller.invalidate_children(db, {**project, "tasks": [child]}, "prerequisite")
            raise Interrupted()

        self.continue_result = invalidate
        self.assertTrue(self.controller.step())
        current = self.current()
        self.assertEqual(current["run"]["attempt"], before["attempt"] + 1)
        self.assertEqual(current["run"]["state"], "queued")
        self.assertIsNone(current["run"]["candidate_sha"])
        outcome, = self.receipts("build_continuation_outcome")
        self.assertEqual(outcome["attempt"], before["attempt"])
        self.assertTrue(outcome["project_paused"])
        self.assertEqual(current["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)

    def test_finalization_failure_defers_siblings_until_the_receipt_is_reconciled(self):
        def fail(_):
            raise FencedBuildFailure("Fixture worker returned its fenced workspace")

        with self.controller.connect(True) as db:
            project = self.controller.row(db, "projects", self.project)
            task = {**demo.TASKS[1], "depends": [], "write_paths": ["other.py"]}
            db.execute("UPDATE projects SET tasks=? WHERE id=?", (dumps([*project["tasks"], task]), self.project))
            sibling = self.controller.queue(db, self.project, task)

        self.continue_result = fail
        with (patch.object(self.controller, "finish_build_continuations", side_effect=OperationalError("Fixture ledger busy")),
              self.assertRaisesRegex(OperationalError, "Fixture ledger busy")):
            self.controller.step()
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertEqual(self.receipts("build_continuation_outcome"), [])
        self.assertIsNone(self.controller.next_run())
        self.controller.step()
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
        self.assertTrue(self.receipts("build_continuation_outcome"))
        with self.controller.connect() as db:
            self.assertEqual(self.controller.repository_writers(db), [])
        self.controller.project_action(self.project, "resume")
        self.assertEqual(self.controller.next_run()[0]["id"], sibling)

    def test_unreadable_idle_checkpoint_leaves_unrelated_work_and_cancellation_available(self):
        original_ref = self.controller.checkpoint_at_ref

        def read_ref(ref):
            if "/continuation-" in ref:
                raise RuntimeError("Fixture continuation ref unreadable")
            return original_ref(ref)

        def fail(_):
            raise RuntimeError("Fixture transport stopped without a terminal receipt")

        other = self.controller.create({"title": "Other fixture", "goal": "Allow unrelated scheduling", "mode": "pr",
                                        "tasks": [{**demo.TASKS[0], "write_paths": ["unrelated.py"]}]})
        self.controller.project_action(other["id"], "approve", other["revision"])
        self.continue_result = fail
        with patch.object(self.controller, "checkpoint_at_ref", side_effect=read_ref):
            with self.assertRaisesRegex(RuntimeError, "Fixture continuation ref unreadable"):
                self.controller.step()
            self.assertTrue(self.controller.step())
            with self.controller.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM runs WHERE project_id=?", (other["id"],)).fetchone()[0], "build")
            self.controller.run_action(self.run, "cancel")
            self.assertTrue(self.controller.step())
        self.assertEqual(self.current()["run"]["state"], "cancelled")
        with self.controller.connect() as db:
            pending, = self.controller.pending_build_continuations(db, self.run)
        self.assertTrue(pending["dispatched"])
        self.controller.project_action(other["id"], "pause")
        self.controller.step()
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)
        self.assertEqual(self.current()["run"]["state"], "cancelled")

    def test_takeover_waits_for_the_exact_continuation_checkpoint(self):
        original_ref = self.controller.checkpoint_at_ref

        def read_ref(ref):
            if "/continuation-" in ref:
                raise RuntimeError("Fixture continuation ref unreadable")
            return original_ref(ref)

        def add_more(work):
            with (work / "orders.py").open("a") as source:
                source.write("# newest fenced checkpoint\n")
            return {}

        self.continue_result = add_more
        with patch.object(self.controller, "checkpoint_at_ref", side_effect=read_ref):
            with (patch.object(self.controller, "build_continuation_checkpoint", side_effect=OperationalError("Fixture ledger busy")),
                  self.assertRaisesRegex(RuntimeError, "Fixture continuation ref unreadable")):
                self.controller.step()
            self.controller.run_action(self.run, "takeover")
            self.assertFalse(self.controller.step())
            self.assertEqual(self.current()["run"]["state"], "stopping")
            self.assertEqual(self.receipts("taken_over"), [])
        self.advance("taken_over")
        receipt, = self.receipts("taken_over")
        self.assertIn("# newest fenced checkpoint", (Path(receipt["workspace"]) / "orders.py").read_text())

    def test_run_cancel_can_supersede_takeover_waiting_for_reconciliation(self):
        self.leave_continuation_pending()
        self.controller.run_action(self.run, "takeover")
        with self.unreadable_continuation_ref():
            self.assertFalse(self.controller.step())
            self.controller.run_action(self.run, "cancel")
            self.advance("cancelled")
        self.assertEqual(self.receipts("taken_over"), [])
        self.assertEqual(len(self.starts), 2)

    def test_takeover_waits_when_the_initial_checkpoint_has_only_reached_git(self):
        self.request_takeover_before_the_first_checkpoint_receipt()
        with patch.object(self.controller, "checkpoint_at_ref", side_effect=RuntimeError("Fixture first ref unavailable")):
            self.assertFalse(self.controller.step())
            self.assertEqual(self.current()["run"]["state"], "stopping")
        self.advance("taken_over")
        receipt, = self.receipts("taken_over")
        self.assertIn("sum(items or [])", (Path(receipt["workspace"]) / "orders.py").read_text())

    def test_selected_sibling_rechecks_for_a_checkpoint_receipt_before_starting(self):
        with self.controller.connect(True) as db:
            project = self.controller.row(db, "projects", self.project)
            task = {**demo.TASKS[1], "depends": [], "write_paths": ["other.py"]}
            db.execute("UPDATE projects SET tasks=? WHERE id=?", (dumps([*project["tasks"], task]), self.project))
            sibling = self.controller.queue(db, self.project, task)
        selected = self.controller.next_run(running=(SimpleNamespace(run_id=self.run, state="build"),))
        self.assertEqual(selected[0]["id"], sibling)
        self.leave_continuation_pending()
        with patch.object(self.controller, "advance") as advance:
            self.controller.run_stage(selected)
        advance.assert_not_called()

    def test_builder_checks_for_receipts_again_after_stage_admission(self):
        selected = self.controller.next_run()
        selected_run, project, _, _ = selected
        with self.controller.connect(True) as db:
            task = {**demo.TASKS[1], "depends": [], "write_paths": ["other.py"]}
            db.execute("UPDATE projects SET tasks=? WHERE id=?", (dumps([*project["tasks"], task]), self.project))
            sibling_id = self.controller.queue(db, self.project, task)
            db.execute("UPDATE runs SET state='build',base_branch=?,base_sha=? WHERE id=?",
                       (selected_run["base_branch"], selected_run["base_sha"], sibling_id))
            sibling = self.controller.row(db, "runs", sibling_id)

        def record_receipt(_run, _project):
            self.assertIsNotNone(self.controller.record_build_deadline(
                sibling, self.account, sibling["base_sha"], FencedTurnDeadline("b" * 32),
            ))

        with (patch.object(self.controller, "admit_mayhem_build", side_effect=record_receipt),
              patch.object(self.live, "build") as launch):
            self.controller.run_stage(selected)
        launch.assert_not_called()

    def test_managed_launch_serializes_with_deadline_receipt_recording(self):
        run, project, _, _ = self.controller.next_run()
        lock = self.controller.builder_launch_lock(self.project)

        async def check_ordering():
            async with self.controller.guard_managed_builder_launch(run, project, lambda: False):
                self.assertFalse(await asyncio.to_thread(lock.acquire, False))
            self.assertIsNotNone(self.controller.record_build_deadline(
                run, self.account, run["base_sha"], FencedTurnDeadline("b" * 32),
            ))
            with self.assertRaises(Interrupted):
                async with self.controller.guard_managed_builder_launch(run, project, lambda: False):
                    self.fail("Managed worker admitted while a receipt is pending")

        asyncio.run(check_ordering())

    def test_scheduler_defers_checkpoint_recovery_without_waiting_for_session_creation(self):
        self.request_takeover_before_the_first_checkpoint_receipt()
        run = self.current()["run"]
        lock = self.controller.builder_launch_lock(self.project)
        with ThreadPoolExecutor(1) as worker:
            with lock:
                worker.submit(self.controller.defer_build_deadline_recovery, run).result(timeout=2)
                self.assertFalse(worker.submit(self.controller.step).result(timeout=2))
        self.assertEqual(self.current()["run"]["state"], "stopping")
        self.advance("taken_over")

    def test_project_stop_can_supersede_takeover_waiting_for_reconciliation(self):
        self.leave_continuation_pending()
        self.controller.run_action(self.run, "takeover")
        with self.unreadable_continuation_ref():
            self.assertFalse(self.controller.step())
            self.controller.stop_project(self.project)
            self.advance("cancelled")
        self.assertEqual(self.receipts("taken_over"), [])
        self.assertEqual(len(self.starts), 2)

    def test_cancel_can_supersede_takeover_before_the_first_checkpoint_receipt(self):
        self.request_takeover_before_the_first_checkpoint_receipt()
        self.controller.run_action(self.run, "cancel")
        self.advance("cancelled")
        self.assertEqual(self.receipts("taken_over"), [])
        self.assertEqual(len(self.starts), 1)

    def test_project_stop_discards_a_staged_but_uninstalled_takeover(self):
        self.request_takeover_before_the_first_checkpoint_receipt()
        original = self.controller.worktree

        def stop_after_staging(destination, sha):
            original(destination, sha)
            self.controller.stop_project(self.project)

        with patch.object(self.controller, "worktree", side_effect=stop_after_staging):
            self.assertTrue(self.controller.step())
        self.advance("cancelled")
        self.assertFalse(self.controller.takeover_path(self.run).exists())
        self.assertEqual(self.receipts("taken_over"), [])

    def test_unreadable_recorded_continuation_does_not_block_startup_for_other_projects(self):
        self.leave_continuation_pending()
        other = self.controller.create({"title": "Other project", "goal": "Schedule after restart", "mode": "pr",
                                        "tasks": [{**demo.TASKS[0], "write_paths": ["unrelated.py"]}]})
        self.controller.project_action(other["id"], "approve", other["revision"])
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        with self.unreadable_continuation_ref():
            self.controller.recover_repository_writer()
            self.assertTrue(self.controller.step())
        with self.controller.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM runs WHERE project_id=?", (other["id"],)).fetchone()[0], "build")
            pending, = self.controller.pending_build_continuations(db, self.run)
        self.assertTrue(pending["dispatched"])
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertEqual(len(self.starts), 2)

    def test_retry_keeps_the_original_attempt_until_its_receipt_is_reconciled(self):
        def fail(_):
            raise RuntimeError("Fixture transport stopped without a terminal receipt")

        self.continue_result = fail
        with patch.object(self.controller, "finish_build_continuations"):
            self.assertTrue(self.controller.step())
        saved = self.current()["run"]
        with self.assertRaisesRegex(Conflict, "before retrying"):
            self.controller.run_action(self.run, "retry")
        self.assertEqual(self.current()["run"]["attempt"], saved["attempt"])
        self.assertEqual(self.current()["run"]["base_sha"], saved["base_sha"])
        self.controller.step()
        self.assertEqual(self.current()["project"]["account_pause_owner"], CONTINUATION_PROJECT_HOLD)

    def test_restart_does_not_replay_a_dispatch_with_unknown_outcome(self):
        class LostController(BaseException):
            pass

        def lose_connection(_):
            raise LostController()

        self.continue_result = lose_connection
        with patch.object(self.controller, "finish_build_continuations"), self.assertRaises(LostController):
            self.controller.step()
        self.assertEqual(self.current()["run"]["state"], "build")
        self.assertEqual(len(self.receipts("build_continuation_dispatch")), 1)
        self.controller = Controller(self.controller.root, self.live)
        self.attach(self.controller)
        self.controller.recover_repository_writer()
        outcome, = self.receipts("build_continuation_outcome")
        self.assertEqual(self.current()["run"]["state"], "needs_you")
        self.assertTrue(outcome["dispatched"])
        self.assertTrue(outcome["restarted"])
        self.assertEqual(self.current()["project"]["status"], "paused")
        self.assertFalse(self.controller.step())
        self.assertEqual(len(self.starts), 2)
        checkpoint, = self.receipts("build_deadline_checkpoint")
        self.assertEqual(git(self.takeover(), "rev-parse", "HEAD"), checkpoint["workspace_sha"])
