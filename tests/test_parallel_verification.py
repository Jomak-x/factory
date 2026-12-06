"""Real controller and Git with deterministic builder, verifier and forge doubles."""

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import time
from unittest import TestCase
from unittest.mock import Mock, patch

from evidence_fixture import write_fixture_evidence

from factory import demo
from factory.capacity import Capacity
from factory.chat import ChatFactory
from factory.engine import BUDGET_ERROR, Conflict, Controller
from factory.gitops import LocalVerifierDeadline, TransientFailure, WorkerFenceError, execute, git
from factory.live import FactoryLive, bounded_runner


class CheckGate:
    def __init__(self, task, *, error=None):
        self.task = task
        self.error = error
        self.entered = Event()
        self.release = Event()
        self.interrupted = None

    def finish(self, interrupted):
        self.interrupted = interrupted
        self.entered.set()
        if not self.release.wait(15):
            raise RuntimeError("Fixture verifier release did not arrive")
        if self.error is not None:
            raise self.error


class OfflineLive:
    config = {}
    repository = "fixture/orders"
    base_branch = "main"
    omnigent = None
    verifier_image = "fixture-orders"
    required_ci_checks = []
    verify_checks = [{"name": name, "command": [sys.executable, "-c", source], "task_keys": [key]}
                     for key, checks in demo.CHECKS.items() for name, source in checks]

    def __init__(self, repo, *, parallel):
        self.repo = repo
        self.parallel_verification = parallel
        self.built = []
        self.checked = []
        self.published = []
        self.merged = {}
        self.gate = None

    def prepare(self):
        return git(self.repo, "rev-parse", "refs/heads/main")

    def build(self, work, task, prompt, interrupted, **options):
        self.built.append(task["key"])
        demo.apply_patch(work, task["key"], 99)
        write_fixture_evidence(work, prompt)
        return {}

    def verify(self, work, task, interrupted):
        key = task["key"]
        self.checked.append((key, git(work, "rev-parse", "HEAD")))
        receipts = []
        for check in self.verify_checks:
            if key in check["task_keys"]:
                code, output = execute(check["command"], cwd=work, interrupted=interrupted)
                receipts.append({"name": check["name"], "command": check["command"], "code": code, "output": output})
        if self.gate and self.gate.task == key and work.name == "candidate" and not self.gate.entered.is_set():
            # The result already exists, but the runner has not confirmed teardown.
            self.gate.finish(interrupted)
        return receipts

    def critique(self, *args, **options):
        return {"verdict": "accept", "finding": "Fixture checks passed"}

    def publish(self, repo, branch, base, commit, title, body, run_id, *, base_sha, before_write, **options):
        before_write()
        self.published.append(run_id)
        number = len(self.published)
        return {"url": f"https://fixture.example/pull/{number}", "number": number, "state": "open",
                "title": title, "is_draft": True, "head": branch, "base": base, "base_sha": base_sha,
                "commit": commit, "ci": "unknown"}

    def status(self, receipt):
        if receipt["number"] in self.merged:
            return {**receipt, "state": "merged", "merge_commit_sha": self.merged[receipt["number"]]}
        return receipt


class ReviewCapacityLive(OfflineLive):
    remote_verifier = None
    verification_slot = FactoryLive.verification_slot
    verifier_checks_for = FactoryLive.verifier_checks_for
    reproduce_check = FactoryLive.reproduce_check
    local_slot = FactoryLive.local_slot
    verify = FactoryLive.verify

    def __init__(self, repo):
        super().__init__(repo, parallel=False)
        self.available = 2000
        self.capacity = Capacity({"headroom_mib": 400, "pool_mib": 1000,
                                  "model_mib": 700, "verifier_mib": 500}, lambda: self.available)
        self.reviews = []
        self.delay_reproduction = False

    def build(self, work, task, prompt, interrupted, **options):
        self.built.append(task["key"])
        (work / "orders.py").write_text("def total(items):\n    return "
                                        + ("1" if len(self.built) == 1 else "sum(items or [])") + "\n")
        write_fixture_evidence(work, prompt)
        return {}

    def critique(self, work, *args, **options):
        self.reviews.append(git(work, "rev-parse", "HEAD"))
        if len(self.built) == 1:
            if self.delay_reproduction:
                self.available = 700
            return {"verdict": "challenge", "check": 1, "finding": "Two items must total five"}
        return {"verdict": "accept", "finding": "Both cases pass"}

    def run_verifier_check(self, work, check, interrupted, *, worker="local"):
        code, output = execute(check["command"], cwd=work, interrupted=interrupted)
        return {"name": check["name"], "command": check["command"], "code": code, "output": output}


class ParallelVerificationTests(TestCase):
    def start(self, *, parallel=True):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        seed = Controller(self.root)
        seed.telemetry.close()
        self.live = OfflineLive(seed.repo, parallel=parallel)
        self.controller = Controller(self.root, self.live)
        self.controller.chat_fixture_model = True
        self.callers = ThreadPoolExecutor(max_workers=1)
        self.gates = []
        self.chat_number = 0
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.controller.halt.set()
        for gate in self.gates:
            gate.release.set()
        self.callers.shutdown(wait=True)
        close = getattr(self.controller, "close_verification", None)
        if close is not None:
            close()
        self.controller.telemetry.close()

    def send(self, *tasks, stack=False):
        self.chat_number += 1
        chat = ChatFactory(self.controller, f"source-chat-{self.chat_number}")
        chat.stage({"title": "Orders changes", "goal": "Apply the chosen Orders tasks",
                    "mode": "pr", "stack": stack, "tasks": list(tasks)})
        project, = chat.state()["projects"]
        chat.action("send", project["id"], project["revision"])
        project, = chat.state()["projects"]
        return [task["run"]["id"] for task in project["tasks"]]

    def row(self, run_id):
        return self.controller.detail(run_id)["run"]

    def proofs(self, run_id):
        return [event["data"] for event in self.controller.detail(run_id)["events"]
                if event["kind"] == "verification"]

    def advance(self, run_id, state):
        for _ in range(20):
            current = self.row(run_id)
            if current["state"] == state:
                return current
            if not self.controller.step():
                self.assertTrue(self.controller.wakeup.wait(5), self.row(run_id))
                self.controller.wakeup.clear()
        self.fail(f"Run did not reach {state}: {self.row(run_id)}")

    def dispatch(self, task, *, error=None):
        gate = CheckGate(task, error=error)
        self.gates.append(gate)
        self.live.gate = gate
        call = self.callers.submit(self.controller.step)
        self.assertTrue(gate.entered.wait(5), "Verifier did not enter teardown")
        if self.live.parallel_verification:
            returned = Event()
            call.add_done_callback(lambda _: returned.set())
            self.assertTrue(returned.wait(3), "Dispatch waited for verifier teardown")
            self.assertTrue(call.result())
        return gate, call

    def retire(self, gate):
        self.controller.wakeup.clear()
        gate.release.set()
        self.assertTrue(self.controller.wakeup.wait(5), "Verifier did not retire")

    def test_candidate_only_verification_keeps_the_entire_candidate_check_set(self):
        self.start(parallel=False)
        self.live.baseline_check_names = lambda task, names: []
        run_id, = self.send(demo.TASKS[0])
        pinned = self.advance(run_id, "verify")
        self.advance(run_id, "review")
        self.assertEqual(self.live.checked, [("totals", pinned["candidate_sha"])])
        proof, = self.proofs(run_id)
        approved = [check["name"] for check in self.live.verify_checks if "totals" in check["task_keys"]]
        self.assertEqual([check["name"] for check in proof["candidate"]], approved)
        self.assertEqual(proof["base"], [])
        self.assertTrue(proof["base_controls_deferred"])

    def test_fenced_verifier_timeout_retries_the_pinned_checks_before_publication(self):
        self.start(parallel=False)
        check = {"name": "orders fixture", "command": ["python", "orders.py"], "base_failure_contains": "baseline fails"}
        verifier = object.__new__(FactoryLive)
        verifier.config = {"runner_cpus": 2, "runner_memory": "2048m", "verifier_pids_limit": 256}
        verifier.timeout = 300
        verifier.verifier_image = self.live.verifier_image = f"fixture/orders@sha256:{'b' * 64}"
        verifier.verifier_pids_limit = 256
        verifier.verify_checks = self.live.verify_checks = [check]
        available = [2000]
        verifier.capacity = self.live.capacity = Capacity({"headroom_mib": 400, "pool_mib": 1000,
                                                           "model_mib": 700, "verifier_mib": 500}, lambda: available[0])
        remote = verifier.remote_verifier = self.live.remote_verifier = Mock(check_names={check["name"]})
        remote.receipt.return_value = {"image": "fixture/oracle"}
        verifier.repo_path = self.root / "fixture-mirror"
        verifier.docker, verifier.container_label, verifier.container_user = ["fixture-docker"], "fixture", "1000:1000"
        self.live.verify = verifier.verify
        self.live.local_verifier_signature = verifier.local_verifier_signature
        verifier.omnigent = None
        self.live.worker_runtime_fingerprint = verifier.worker_runtime_fingerprint
        with patch("factory.live.execute", return_value=(0, "fixture-daemon")):
            original_runtime = verifier.worker_runtime_fingerprint()
        self.controller.worker_runtime = original_runtime
        self.controller.record_worker_runtime(original_runtime, clean=False)
        self.live.verification_slot = verifier.verification_slot
        self.live.verifier_checks_for = verifier.verifier_checks_for
        self.live.baseline_check_ids = verifier.baseline_check_ids
        run_id, = self.send(demo.TASKS[0])
        pinned = self.advance(run_id, "verify")
        expected_heads = [pinned["base_sha"], pinned["candidate_sha"]] * 2
        launches, stops, heads = [], [], []

        def verify(work, check, interrupted, **options):
            heads.append(git(work, "rev-parse", "HEAD"))
            return run_check(work, check, interrupted, **options)

        def launch(command, timeout, interrupted, lines):
            self.assertEqual(len(stops), len(launches))
            launches.append(command)
            self.assertEqual(timeout, 300)
            if len(launches) == 2:
                return bounded_runner([sys.executable, "-c", "import time; time.sleep(30)"], 0.02, interrupted, lines)
            return (1, "baseline fails") if len(launches) % 2 else (0, "checks passed")

        def remove(command, *, timeout):
            if command[1] == "info":
                return 0, "fixture-daemon"
            self.assertEqual(command, ["fixture-docker", "rm", "--force", launches[-1][3]])
            stops.append(command[-1])
            if len(stops) == 2:
                with self.controller.connect(True) as db:
                    db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (pinned["project_id"],))
            return 0, ""

        run_check = verifier.run_verifier_check
        with (
            patch.object(verifier, "run_verifier_check", side_effect=verify),
            patch("factory.live.bounded_runner", side_effect=launch),
            patch("factory.live.execute", side_effect=remove),
        ):
            self.assertTrue(self.controller.step())
            waiting = self.row(run_id)
            self.assertEqual((waiting["state"], waiting["infra_retries"]), ("verify", 1))
            self.assertEqual(self.proofs(run_id), [])
            self.assertEqual(self.live.published, [])
            prior = self.controller.local_verifier_retry(waiting)
            self.assertEqual(prior["worker_runtime"], original_runtime)
            with self.controller.connect() as db:
                project = self.controller.row(db, "projects", pinned["project_id"])
            self.assertEqual(prior["checks_sha256"], project["approved_checks_sha256"])
            self.controller.telemetry.close()
            self.controller.record_worker_runtime(original_runtime, clean=True)
            moved = Controller(self.root, self.live, worker_runtime="replacement-daemon")
            with self.assertRaisesRegex(RuntimeError, "Restore the original local verifier"):
                moved.verify(waiting, project, demo.TASKS[0])
            moved.telemetry.close()
            self.controller = Controller(self.root, self.live, worker_runtime=original_runtime)
            self.controller.chat_fixture_model = True
            with patch.dict(check, command=["python", "different.py"]):
                with self.assertRaisesRegex(RuntimeError, "Approve the exact verifier checks"):
                    self.controller.verify(waiting, project, demo.TASKS[0])
            available[0] = 700
            self.assertTrue(self.controller.step())
            self.assertEqual(self.row(run_id)["budget_stage"], "verify")
            self.controller.project_action(pinned["project_id"], "renew", minutes=5)
            renewed = self.row(run_id)
            self.assertEqual((renewed["state"], renewed["infra_retries"]), ("verify", 0))
            with self.controller.connect() as db:
                project = self.controller.row(db, "projects", pinned["project_id"])
            with patch.dict(verifier.config, runner_cpus=3):
                with self.assertRaisesRegex(RuntimeError, "Restore the original local verifier environment"):
                    self.controller.verify(renewed, project, demo.TASKS[0])
            self.assertTrue(self.controller.step())
            blocked = self.row(run_id)
            self.assertEqual((blocked["state"], blocked["capacity_wait"], blocked["infra_retries"]), ("verify", 1, 0))
            remote.check.assert_not_called()
            self.assertEqual(heads, expected_heads[:2])
            available[0] = 2000
            with patch("factory.engine.time.time", return_value=blocked["retry_after"]):
                self.assertTrue(self.controller.step())
            self.assertEqual(self.row(run_id)["state"], "review")
            self.assertEqual(self.live.published, [])
            draft = self.advance(run_id, "draft")

        self.assertEqual(heads, expected_heads)
        remote.check.assert_not_called()
        self.assertEqual(len(set(stops)), 4)
        for cmd in launches:
            self.assertEqual((cmd[cmd.index("--cpus") + 1], cmd[cmd.index("--memory") + 1],
                              cmd[cmd.index("--pids-limit") + 1], cmd[cmd.index("--network") + 1]),
                             ("2", "2048m", "256", "none"))
            self.assertEqual(cmd[-3:], ["python", verifier.verifier_image, "orders.py"])
        proof, = self.proofs(run_id)
        self.assertTrue(proof["passed"])
        self.assertEqual((proof["base_sha"], proof["candidate_sha"], proof["attempt"], proof["round"]),
                         (pinned["base_sha"], pinned["candidate_sha"], pinned["attempt"], pinned["round"]))
        self.assertEqual(self.live.built, [demo.TASKS[0]["key"]])
        self.assertEqual(draft["pr"]["commit"], pinned["candidate_sha"])

    def test_legacy_approval_cannot_retry_a_local_deadline(self):
        self.start(parallel=False)
        run_id, = self.send(demo.TASKS[0])
        run = self.advance(run_id, "verify")
        with self.controller.connect(True) as db:
            db.execute("UPDATE projects SET approved_checks_sha256=NULL,chat_snapshot=NULL WHERE id=?",
                       (run["project_id"],))
        self.controller.worker_runtime = "fixture-daemon"
        with patch.object(self.live, "verify", side_effect=LocalVerifierDeadline("Timed out", "settings", "fixture-daemon")):
            self.assertTrue(self.controller.step())
        stopped = self.row(run_id)
        self.assertEqual((stopped["state"], stopped["candidate_sha"]), ("needs_you", run["candidate_sha"]))
        self.assertIsNone(self.controller.local_verifier_retry(stopped))

    def test_ambiguous_local_removal_after_expiry_needs_operator_review(self):
        self.start(parallel=False)
        run_id, = self.send(demo.TASKS[0])
        run = self.advance(run_id, "verify")
        self.controller.worker_runtime = "fixture-daemon"
        self.live.worker_runtime_fingerprint = lambda: "fixture-daemon"

        def incomplete(*args, **kwargs):
            with self.controller.connect(True) as db:
                db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (run["project_id"],))
            raise LocalVerifierDeadline("Docker did not confirm removal")

        with patch.object(self.live, "verify", side_effect=incomplete):
            self.assertTrue(self.controller.step())
        stopped = self.row(run_id)
        self.assertEqual((stopped["state"], stopped["candidate_sha"]), ("needs_you", run["candidate_sha"]))
        self.assertIsNone(stopped["worker_fence"])
        self.assertIsNone(stopped["budget_stage"])
        self.assertIsNone(self.controller.local_verifier_retry(stopped))

    def test_local_verifier_timeout_stops_with_an_earlier_candidate_failure(self):
        self.start(parallel=False)
        self.live.baseline_check_ids = lambda *_: []
        run_id, = self.send(demo.TASKS[0])
        self.advance(run_id, "verify")
        timeout = LocalVerifierDeadline("Verifier reached its deadline", "fixture")
        timeout.completed = ({"name": "checks failed before timeout", "code": 1},)
        with patch.object(self.live, "verify", side_effect=timeout) as check:
            self.assertTrue(self.controller.step())
            check.assert_called_once()
            self.assertFalse(self.controller.step())
        detail = self.controller.detail(run_id)
        self.assertEqual((detail["run"]["state"], detail["run"]["infra_retries"]), ("needs_you", 0))
        failure, = [event for event in detail["events"] if event["kind"] == "error"]
        self.assertEqual(failure["data"]["failed_checks"], ["checks failed before timeout"])
        self.assertEqual(self.proofs(run_id), [])
        self.assertEqual(self.live.published, [])

    def test_project_deadline_takes_precedence_over_verifier_timeout_backoff(self):
        self.start(parallel=False)
        run_id, = self.send(demo.TASKS[0])
        pinned = self.advance(run_id, "verify")
        with patch.object(self.live, "verify", side_effect=TransientFailure("Verifier reached its runner time limit")) as check:
            self.assertTrue(self.controller.step())
            self.assertEqual(self.row(run_id)["infra_retries"], 1)
            with self.controller.connect(True) as db:
                db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (pinned["project_id"],))
            self.assertTrue(self.controller.step())
            check.assert_called_once()
        paused = self.row(run_id)
        self.assertEqual((paused["state"], paused["budget_stage"], paused["candidate_sha"]),
                         ("needs_you", "verify", pinned["candidate_sha"]))
        self.assertEqual(self.proofs(run_id), [])
        self.assertEqual(self.live.published, [])

    def test_one_verifier_overlaps_another_chat_build_and_reserves_replay(self):
        self.start()
        first, = self.send(demo.TASKS[0])
        before = self.advance(first, "verify")
        second, = self.send(demo.TASKS[1])
        gate, _ = self.dispatch("totals")
        self.advance(second, "verify")
        self.assertIn("names", self.live.built)
        self.assertFalse(self.controller.step())
        self.assertEqual(self.live.checked, [("totals", before["base_sha"]), ("totals", before["candidate_sha"])])
        self.assertEqual(self.proofs(first), [])
        with patch.object(self.controller, "record_replay") as replay:
            with self.assertRaises(Conflict):
                self.controller.replay(first)
            replay.assert_not_called()

        self.retire(gate)
        proof, = self.proofs(first)
        self.assertEqual((proof["base_sha"], proof["candidate_sha"], proof["attempt"], proof["round"]),
                         (before["base_sha"], before["candidate_sha"], before["attempt"], before["round"]))
        self.assertTrue(proof["passed"])
        self.advance(second, "draft")
        self.assertEqual(self.live.published, [first, second])

    def test_overlap_is_opt_in(self):
        self.start(parallel=False)
        first, = self.send(demo.TASKS[0])
        self.advance(first, "verify")
        second, = self.send(demo.TASKS[1])
        gate, dispatch = self.dispatch("totals")
        self.assertFalse(dispatch.done())
        self.assertFalse(self.controller.step())
        self.assertEqual(self.row(second)["state"], "queued")
        gate.release.set()
        self.assertTrue(dispatch.result(timeout=3))

    def test_approved_send_off_waits_for_capacity_before_the_time_window_starts(self):
        self.start(parallel=False)
        available = 1000
        self.live.capacity = Capacity({"headroom_mib": 400, "pool_mib": 1000,
                                       "model_mib": 700, "verifier_mib": 500}, lambda: available)
        self.live.local_slot = self.live.capacity.slot
        run_id, = self.send(demo.TASKS[0])
        before = self.controller.run_record(run_id)
        self.assertEqual(before["project"]["status"], "queued")
        self.assertIsNone(before["project"]["approved_at"])
        self.assertTrue(before["run"]["capacity_wait"])
        self.assertFalse(self.controller.step())

        available = 2000
        self.advance(run_id, "draft")
        self.assertEqual(self.live.built, ["totals"])
        self.assertFalse(self.row(run_id)["capacity_wait"])

    def test_capacity_drop_queues_the_admitted_stage_and_retries_the_same_attempt(self):
        self.start(parallel=False)
        available = 2000
        self.live.capacity = Capacity({"headroom_mib": 400, "pool_mib": 1000,
                                       "model_mib": 700, "verifier_mib": 500}, lambda: available)
        self.live.local_slot = self.live.capacity.slot
        run_id, = self.send(demo.TASKS[0])
        before = self.advance(run_id, "build")

        available = 1000
        self.assertTrue(self.controller.step())
        waiting = self.row(run_id)
        self.assertEqual((waiting["state"], waiting["attempt"], waiting["infra_retries"]),
                         ("build", before["attempt"], 0))
        self.assertTrue(waiting["capacity_wait"])
        self.assertEqual(self.live.built, [])
        self.assertFalse(self.controller.step())

        available = 2000
        with patch("factory.engine.time.time", return_value=waiting["retry_after"] + 1):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.live.built, ["totals"])
        self.assertEqual(self.row(run_id)["state"], "verify")
        self.assertFalse(self.row(run_id)["capacity_wait"])

    def test_challenge_reproduction_fits_a_single_worker_pool(self):
        self.start(parallel=False)
        self.controller.live = self.live = ReviewCapacityLive(self.controller.repo)
        run_id, = self.send(demo.TASKS[0])
        before = self.advance(run_id, "review")
        self.assertTrue(self.controller.step())
        self.assertEqual(self.row(run_id)["state"], "build")
        self.assertEqual(self.live.reviews, [before["candidate_sha"]])
        self.assertEqual(self.live.capacity.reserved, 0)

    def test_challenge_survives_verifier_wait_and_restart(self):
        self.start(parallel=False)
        self.controller.live = self.live = ReviewCapacityLive(self.controller.repo)
        self.live.delay_reproduction = True
        run_id, = self.send(demo.TASKS[0])
        before = self.advance(run_id, "review")
        with patch.object(self.controller, "worktree", wraps=self.controller.worktree) as checkout:
            self.assertTrue(self.controller.step())
            waiting = self.row(run_id)
            self.assertTrue(waiting["capacity_wait"])
            with patch("factory.engine.time.time", return_value=waiting["retry_after"] + 1):
                self.assertTrue(self.controller.step())
            self.assertEqual([call.args[0].name for call in checkout.call_args_list], ["reviewer"])
        waiting = self.row(run_id)
        self.assertEqual(self.live.reviews, [before["candidate_sha"]])
        self.assertEqual(self.live.published, [])

        self.controller.telemetry.close()
        self.controller = Controller(self.root, self.live)
        self.controller.chat_fixture_model = True
        self.live.available = 2000
        with patch("factory.engine.time.time", return_value=waiting["retry_after"] + 1), patch.object(
            self.controller, "worktree", wraps=self.controller.worktree,
        ) as checkout:
            self.assertTrue(self.controller.step())
            checkout.assert_called_once()
            self.assertEqual(checkout.call_args.args[0].name, "challenge")
            self.assertEqual(checkout.call_args.args[1], before["candidate_sha"])
        self.assertEqual(self.live.reviews, [before["candidate_sha"]])
        self.assertEqual(self.row(run_id)["state"], "build")
        challenge, = [event["data"] for event in self.controller.run_record(run_id)["events"]
                      if event["kind"] == "challenge"]
        self.assertEqual(challenge["reproduction"]["code"], 1)
        self.assertEqual(challenge["candidate_sha"], before["candidate_sha"])
        final = self.advance(run_id, "draft")
        self.assertNotEqual(final["candidate_sha"], before["candidate_sha"])
        self.assertEqual(self.live.reviews, [before["candidate_sha"], final["candidate_sha"]])
        self.assertEqual(final["pr"]["commit"], final["candidate_sha"])

    def test_fresh_verification_supersedes_pending_finding_for_same_operator_candidate(self):
        self.start(parallel=False)
        self.controller.live = self.live = ReviewCapacityLive(self.controller.repo)
        run_id, = self.send(demo.TASKS[0])
        original = self.advance(run_id, "verify")
        project = original["project_id"]
        with patch("factory.engine.time.time", return_value=time() + 86400):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.row(run_id)["budget_stage"], "verify")
        self.controller.run_action(run_id, "takeover")
        self.advance(run_id, "taken_over")
        work = self.controller.takeover_path(run_id)
        (work / "orders.py").write_text("def total(items):\n    return sum(items or [])\n")
        self.controller.project_action(project, "renew", minutes=5)
        self.controller.run_action(run_id, "reverify")

        def unavailable(work, check, interrupted, **options):
            return {"name": check["name"], "command": check["command"], "code": 1, "output": "Unavailable service"}

        with patch.object(self.live, "run_verifier_check", side_effect=unavailable):
            candidate = self.advance(run_id, "review")
        with patch.object(self.live, "reproduce_check", side_effect=LocalVerifierDeadline("Verifier offline", "fixture")):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.row(run_id)["error"], "Verifier offline")
        self.assertEqual(self.row(run_id)["infra_retries"], 0)

        self.controller.project_action(project, "renew", minutes=5)
        self.assertEqual(self.row(run_id)["state"], "verify")
        fresh = self.advance(run_id, "review")
        for key in ("attempt", "round", "base_sha", "candidate_sha"):
            self.assertEqual(fresh[key], candidate[key])
        self.assertEqual([proof["passed"] for proof in self.proofs(run_id)], [False, True])
        with patch.object(self.live, "critique", return_value={"verdict": "accept", "finding": "Checks passed"}) as review:
            self.assertTrue(self.controller.step())
        review.assert_called_once()
        self.assertEqual(self.advance(run_id, "draft")["pr"]["commit"], candidate["candidate_sha"])

    def test_parallel_startup_switches_old_sqlite_from_wal_without_losing_queued_work(self):
        self.start()
        run_id, = self.send(demo.TASKS[0])
        with patch("factory.engine.sqlite3.sqlite_version_info", (3, 45, 1)):
            reopened = Controller(self.root, self.live)
        try:
            with reopened.connect() as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            reopened.prepare_verification_storage()
            with reopened.connect() as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(reopened.detail(run_id)["run"]["state"], "queued")
            self.assertTrue(reopened.step())
            self.assertEqual(reopened.detail(run_id)["run"]["state"], "build")
        finally:
            reopened.halt.set()
            reopened.close_verification()
            reopened.telemetry.close()

    def test_stop_and_takeover_wait_for_verifier_teardown(self):
        self.start()
        for action, terminal in (("stop", "cancelled"), ("takeover", "taken_over")):
            with self.subTest(action=action):
                run_id, = self.send(demo.TASKS[0])
                before = self.advance(run_id, "verify")
                gate, _ = self.dispatch("totals")
                if action == "stop":
                    self.controller.project_action(before["project_id"], "stop")
                else:
                    self.controller.run_action(run_id, "takeover")
                self.assertTrue(gate.interrupted())
                self.controller.step()
                path = self.controller.takeover_path(run_id, before["attempt"])
                self.assertEqual(self.row(run_id)["state"], "stopping")
                self.assertFalse(path.exists())
                self.assertEqual(self.proofs(run_id), [])
                self.retire(gate)
                self.advance(run_id, terminal)
                self.assertEqual(self.proofs(run_id), [])
                self.assertEqual(path.exists(), action == "takeover")
                if action == "takeover":
                    self.assertEqual(git(path, "rev-parse", "HEAD"), before["candidate_sha"])

    def test_parent_merge_discards_obsolete_child_verification(self):
        self.start()
        parent, child = self.send(demo.TASKS[0], demo.TASKS[2], stack=True)
        parent_run = self.advance(parent, "draft")
        old = self.advance(child, "verify")
        gate, _ = self.dispatch("tags")
        git(self.live.repo, "update-ref", "refs/heads/main", parent_run["candidate_sha"], parent_run["base_sha"])
        self.live.merged[parent_run["pr"]["number"]] = parent_run["candidate_sha"]
        self.controller.run_action(parent, "sync")
        self.assertTrue(gate.interrupted())
        self.controller.step()
        invalidated = self.row(child)
        self.assertEqual((invalidated["state"], invalidated["attempt"]), ("queued", old["attempt"] + 1))
        self.retire(gate)
        self.assertEqual(self.proofs(child), [])
        fresh = self.advance(child, "draft")
        proof, = self.proofs(child)
        self.assertEqual((fresh["base_branch"], proof["attempt"], proof["base_sha"], proof["candidate_sha"]),
                         ("main", invalidated["attempt"], parent_run["candidate_sha"], fresh["candidate_sha"]))
        self.assertTrue(proof["passed"])

    def test_deadline_expires_before_late_green_result_is_recorded(self):
        self.start()
        run_id, = self.send(demo.TASKS[1])
        before = self.advance(run_id, "verify")
        gate, _ = self.dispatch("names")
        with self.controller.connect(True) as db:
            db.execute("UPDATE projects SET approved_at=0 WHERE id=?", (before["project_id"],))
        self.assertTrue(gate.interrupted())
        self.retire(gate)
        settled = self.advance(run_id, "needs_you")
        self.assertEqual((settled["error"], settled["budget_stage"]), (BUDGET_ERROR, "verify"))
        self.assertEqual(self.proofs(run_id), [])
        self.assertEqual(self.live.published, [])

    def test_check_error_after_pause_keeps_verification_resumable(self):
        self.start()
        run_id, = self.send(demo.TASKS[1])
        before = self.advance(run_id, "verify")
        gate, _ = self.dispatch("names", error=RuntimeError("Fixture check error"))
        self.controller.project_action(before["project_id"], "pause")
        self.assertTrue(gate.interrupted())
        self.retire(gate)
        self.assertFalse(self.controller.step())
        self.assertEqual(self.row(run_id)["state"], "verify")
        self.assertEqual(self.proofs(run_id), [])
        self.controller.project_action(before["project_id"], "resume")
        self.advance(run_id, "draft")
        proof, = self.proofs(run_id)
        self.assertEqual(proof["candidate_sha"], before["candidate_sha"])

    def test_timing_write_failure_does_not_reserve_the_verifier_forever(self):
        self.start()
        run_id, = self.send(demo.TASKS[1])
        self.advance(run_id, "verify")
        with self.controller.connect(True) as db:
            db.execute("""CREATE TRIGGER fixture_drop_verify_timing BEFORE INSERT ON stage_samples
                WHEN new.stage='verify' BEGIN SELECT RAISE(ABORT, 'Fixture timing write failed'); END""")
        gate, _ = self.dispatch("names")
        self.retire(gate)
        self.assertEqual(self.row(run_id)["state"], "review")
        with self.controller.connect(True) as db:
            db.execute("DROP TRIGGER fixture_drop_verify_timing")
        with self.assertLogs("factory.engine", level="ERROR") as logs:
            self.advance(run_id, "draft")
        self.assertIn("Fixture timing write failed", "\n".join(logs.output))
        self.assertEqual(self.live.published, [run_id])

    def test_failed_teardown_preserves_pending_takeover_and_blocks_publication(self):
        self.start()
        ready, = self.send(demo.TASKS[1])
        publish = self.advance(ready, "publish")
        self.controller.project_action(publish["project_id"], "pause")
        verifying, = self.send(demo.TASKS[0])
        before = self.advance(verifying, "verify")
        gate, _ = self.dispatch("totals", error=WorkerFenceError("fixture verifier termination unknown"))
        self.controller.project_action(publish["project_id"], "resume")
        self.controller.run_action(verifying, "takeover")
        self.assertFalse(self.controller.step())
        self.assertEqual(self.live.published, [])
        # A slow manual forge lookup can still hold the publication lock.
        with self.controller.publish_guard:
            self.retire(gate)
            self.assertFalse(self.controller.step())
        self.assertEqual(self.live.published, [])
        self.assertEqual(self.proofs(verifying), [])
        self.assertEqual(self.row(ready)["state"], "publish")

        reopened = Controller(self.root, self.live)
        try:
            detail = reopened.detail(verifying)
            self.assertEqual((detail["run"]["state"], detail["run"]["worker_fence"]), ("stopping", "docker"))
            fence, = [event["data"] for event in detail["events"] if event["kind"] == "worker_fence"]
            self.assertEqual((fence["attempt"], fence["candidate_sha"]), (before["attempt"], before["candidate_sha"]))
            self.assertFalse(reopened.step())
            self.assertEqual(self.live.published, [])
        finally:
            reopened.halt.set()
            reopened.close_verification()
            reopened.telemetry.close()
