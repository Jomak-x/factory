"""Pooled PRs with a time limit wait for an available root before their clocks start."""
import time
from unittest import TestCase
from unittest.mock import patch

from factory import demo
from factory.capacity import Capacity
from factory.collaboration import Collaboration
from factory.engine import Conflict, deadline
import test_parallel_builds as builds


class QueueAdmissionTests(TestCase):
    def setUp(self):
        self.case = builds.ParallelBuildTests()
        self.case.start(reservations=True, workers=3)
        self.addCleanup(self.case.doCleanups)
        self.controller = self.case.controller

    def hold_orders(self):
        self.holder = self.case.live.gates["names"] = builds.BuilderGate()
        self.case.live.fixture_edits["names"] = "orders.py"
        self.case.approve(1, "backup", paths=["orders.py"])
        self.case.advance_until(self.holder.started.is_set)

    def submit(self, tasks, *, mode="pr", issue_intake=False, hold=False, minutes=1):
        project = self.controller.create({
            "title": "One minute", "goal": "Use an available edit claim", "profile": "primary",
            "mode": mode, "issue_intake": issue_intake,
            "max_minutes": minutes, "stack": len(tasks) > 1, "tasks": tasks,
        }, source_session="second-chat")
        self.controller.project_action(project["id"], "approve", 1, hold=hold)
        return project["id"]

    def project(self, project):
        with self.controller.connect() as db:
            return self.controller.row(db, "projects", project)

    def test_competing_claim_preserves_the_new_window_and_active_deadline_stays_hard(self):
        self.hold_orders()
        project = self.submit([{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}])
        self.controller.project_action(project, "approve", 1, repeat=True)
        queued = self.project(project)
        self.assertEqual(queued["status"], "queued")
        self.assertIsNotNone(queued["queued_at"])
        self.assertIsNone(queued["approved_at"])
        self.assertIn("edit path", queued["queue_error"])
        free_memory = 0
        self.case.live.capacity = Capacity({"headroom_mib": 100, "pool_mib": 1000, "model_mib": 300,
                                            "verifier_mib": 200}, lambda: free_memory)
        self.controller.step()
        self.assertIn("capacity", self.project(project)["queue_error"])
        free_memory = 1000
        future = time.time() + 100
        with patch("factory.engine.time.time", return_value=future):
            self.controller.step()
            self.assertIsNone(deadline(self.project(project)))
            self.assertIn("edit path", self.project(project)["queue_error"])
            self.holder.release.set()
            begins = self.case.live.gates["totals"] = builds.BuilderGate()
            self.case.advance_until(begins.started.is_set)
            active = self.project(project)
            self.assertEqual(active["approved_at"], future)
            self.assertEqual(deadline(active), future + 60)
            self.assertIsNone(active["budget_renewed_at"])
            with patch("factory.engine.time.time", return_value=future + 61):
                begins.release.set()
                with self.controller.connect() as db:
                    run = db.execute("SELECT id FROM runs WHERE project_id=?", (project,)).fetchone()[0]
                self.case.advance_until(lambda: self.case.row(run)["budget_stage"] == "build")
                self.controller.project_action(project, "approve", 1, repeat=True)
                self.assertEqual(deadline(self.project(project)), future + 60)
                self.assertEqual(self.case.row(run)["budget_stage"], "build")

    def test_disjoint_root_can_start_but_a_blocked_tasks_dependent_cannot(self):
        self.hold_orders()
        blocked = {**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}
        disjoint = {**demo.TASKS[2], "write_paths": ["tags.py"]}
        waiting = self.submit([blocked, {**disjoint, "depends": [blocked["key"]]}])
        ready = self.submit([blocked, {**disjoint, "depends": []}])
        self.assertIsNone(self.project(waiting)["approved_at"])
        self.assertEqual(self.project(ready)["status"], "active")
        self.assertIsNone(self.project(ready)["queued_at"])

    def test_changed_approval_remains_blocked_after_paths_become_available(self):
        self.hold_orders()
        project = self.submit([{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}])
        self.controller.step()
        current = self.controller.routing_is_current
        with patch.object(self.controller, "routing_is_current",
                          side_effect=lambda entry: entry["id"] != project and current(entry)):
            self.holder.release.set()
            self.case.advance_until(lambda: self.project(project)["status"] == "queue_blocked")
        result = self.project(project)
        self.assertIsNone(result["approved_at"])
        self.assertIn("changed", result["queue_error"])

    def test_immediate_issue_consumer_owns_intake_ahead_of_an_older_queue_entry(self):
        self.case.live.config = {"github_issue_label": "factory-ready"}
        issue = {"number": 24, "title": "Order issue", "body": "Check totals", "url": "https://example.org/24"}
        self.case.live.intake_issues = lambda: [issue]
        self.case.live.verify_checks = [*self.case.live.verify_checks,
                                        {"name": "Issue check", "command": ["true"], "task_keys": ["issue-24"]}]
        tasks = [{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}]
        queued = self.submit(tasks, mode="auto", issue_intake=True, hold=True)
        sent = self.submit(tasks, mode="auto", issue_intake=True)
        self.assertTrue(self.controller.step())
        self.controller.poll_issues()
        self.assertEqual([task["key"] for task in self.project(sent)["tasks"]], ["totals", "issue-24"])
        self.assertEqual([task["key"] for task in self.project(queued)["tasks"]], ["totals"])
        with self.assertRaisesRegex(Conflict, "already feed"):
            self.controller.project_action(queued, "approve", 1, repeat=True)

    def test_auto_accepts_new_tasks_and_unlimited_pr_starts_while_paths_are_held(self):
        self.hold_orders()
        tasks = [{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}]
        auto = self.submit(tasks, mode="auto")
        received = self.controller.receive(auto, "operator:next", {**demo.TASKS[2], "depends": []})
        self.assertEqual(received, {"task_key": "tags", "duplicate": False})
        unlimited = self.submit(tasks, minutes=0)
        self.assertEqual(self.project(unlimited)["status"], "active")
        self.assertIsNone(self.project(unlimited)["queued_at"])

    def test_capacity_queued_pr_gets_a_builder_while_disjoint_auto_work_stays_runnable(self):
        initial = {**demo.TASKS[2], "depends": [], "write_paths": ["tags.py"]}
        feed = [f"feed-{index}" for index in range(5)]
        self.case.live.verify_checks = [*self.case.live.verify_checks, *(
            {"name": key, "task_keys": [key], "command": ["true"]} for key in feed)]
        self.case.live.gates["tags"] = builds.BuilderGate()
        auto = self.submit([initial], mode="auto")
        self.case.live.fixture_edits["tags"] = "tags.py"
        self.case.advance_until(lambda: self.project(auto)["status"] == "active")
        target = {**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}
        with patch.object(self.controller, "model_capacity_ready", return_value=False):
            waiting = self.submit([target])
        self.assertIsNone(self.project(waiting)["approved_at"])
        self.assertIn("capacity", self.project(waiting)["queue_error"])
        self.assertEqual(self.controller.next_run()[1]["id"], auto)
        with self.controller.connect() as db:
            run = db.execute("SELECT id FROM runs WHERE project_id=?", (waiting,)).fetchone()[0]
        gate = self.case.live.gates["totals"] = builds.BuilderGate()
        # Keep feeding independent runnable roots while the controller admits and dispatches this PR.
        for name in feed:
            path = f"{name}.txt"
            self.case.live.fixture_edits[name] = path
            self.controller.receive(auto, name, {**initial, "key": name, "write_paths": [path]})
            self.assertIsNotNone(self.controller.next_run(running=self.controller.active_side_stages()))
            self.controller.step()
            self.assertEqual(self.project(waiting)["status"], "active")
            if gate.started.is_set():
                break
        self.assertTrue(gate.started.wait(2))
        self.assertEqual(self.case.row(run)["state"], "build")
        self.assertEqual(self.project(waiting)["status"], "active")

    def test_last_free_slot_cannot_start_a_queued_pr_clock_without_its_builder(self):
        self.case.live.verify_checks += [{"name": "parked check", "task_keys": ["parked"], "command": ["true"]}]
        self.hold_orders()
        other = self.case.live.gates["tags"] = builds.BuilderGate()
        self.case.live.fixture_edits["tags"] = "tags.py"
        self.case.approve(2, "backup", paths=["tags.py"])
        self.case.advance_until(other.started.is_set)

        older = self.case.live.gates["totals"] = builds.BuilderGate()
        self.case.live.fixture_edits["totals"] = "invoice.py"
        older_project = self.submit([{**demo.TASKS[0], "depends": [], "write_paths": ["invoice.py"]}],
                                    mode="auto", minutes=10)
        self.assertTrue(self.controller.step())  # Pin the older, disjoint root.
        self.assertFalse(older.started.is_set())
        parked = self.case.live.gates["parked"] = builds.BuilderGate()
        self.case.live.fixture_edits["parked"] = "parked.txt"
        with patch.object(self.controller, "model_capacity_ready", return_value=False):
            project = self.submit([{**demo.TASKS[0], "key": "parked", "depends": [], "write_paths": ["parked.txt"]}])
        self.assertIsNone(deadline(self.project(project)))
        self.assertEqual(self.controller.next_run(running=self.controller.active_side_stages())[1]["id"], older_project)

        now = [time.time()]
        resolve = self.controller.resolve_queued_base

        def slow_base(queued, task, dep):
            self.assertEqual(queued["id"], project)
            self.assertIsNone(deadline(self.project(project)))
            now[0] += 100
            return resolve(queued, task, dep)

        with (patch("factory.engine.time.time", side_effect=lambda: now[0]),
              patch.object(self.controller, "resolve_queued_base", side_effect=slow_base)):
            self.assertTrue(self.controller.step())
            self.assertTrue(parked.started.wait(2))
            self.assertFalse(older.started.is_set())
            self.assertEqual(deadline(self.project(project)), now[0] + 60)
            next_timed = self.submit([{**demo.TASKS[1], "depends": [], "write_paths": ["next.txt"]}])
            self.assertIsNone(deadline(self.project(next_timed)))
            parked.release.set()
            self.case.advance_until(older.started.is_set)
            self.assertIsNone(deadline(self.project(next_timed)))
            with self.controller.connect() as db:
                queued_run = db.execute("SELECT id FROM runs WHERE project_id=?", (project,)).fetchone()[0]
                self.assertFalse(any(writer["run_id"] == queued_run for writer in self.controller.repository_writers(db)))

    def test_claim_taken_during_base_preflight_keeps_the_pr_parked(self):
        board = Collaboration(self.controller)

        def act(actor, action, **fields):
            return board.act("owner", "other-chat", actor, {"action": action, **fields},
                             operator=action == "create")["task"]

        task = act("operator", "create", title="Other edit", description="Update orders")["id"]
        investigate = act("investigator", "claim", role="investigator", task_id=task)["claim"]
        act("investigator", "handoff", task_id=task, fence=investigate["fence"], outcome="ready",
            summary="Reproduced", evidence=[{"kind": "reproduction", "reference": "orders fixture"}])
        with patch.object(self.controller, "model_capacity_ready", return_value=False):
            project = self.submit([{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}])
        self.controller.project_action(project, "approve", 1, repeat=True)
        self.assertIsNone(deadline(self.project(project)))
        resolve = self.controller.resolve_queued_base

        def claim_during_preflight(*args):
            base = resolve(*args)
            claims.append(act("other-builder", "claim", task_id=task, role="builder")["claim"])
            return base

        claims = []
        with patch.object(self.controller, "resolve_queued_base", side_effect=claim_during_preflight):
            self.assertFalse(self.controller.step())
        self.assertIsNone(deadline(self.project(project)))
        self.assertIn("edit path", self.project(project)["queue_error"])
        self.assertFalse(self.controller.side_stages)

        claim, = claims
        act("other-builder", "release", task_id=task, fence=claim["fence"])
        starts = self.case.live.gates["totals"] = builds.BuilderGate()
        self.case.advance_until(starts.started.is_set)
        self.assertIsNotNone(deadline(self.project(project)))

    def test_rejected_dispatch_returns_the_claim_without_starting_the_window(self):
        with patch.object(self.controller, "model_capacity_ready", return_value=False):
            project = self.submit([{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}])
        with (patch.object(self.controller.side_executor, "submit", side_effect=RuntimeError("fixture unavailable")),
              self.assertRaisesRegex(RuntimeError, "fixture unavailable")):
            self.controller.step()
        parked = self.project(project)
        self.assertEqual(parked["status"], "queued")
        self.assertIsNone(deadline(parked))
        with self.controller.connect() as db:
            self.assertEqual(self.controller.repository_writers(db), [])
        starts = self.case.live.gates["totals"] = builds.BuilderGate()
        self.case.advance_until(starts.started.is_set)
        self.assertIsNotNone(deadline(self.project(project)))

    def test_board_claim_after_base_pinning_waits_inside_the_active_window(self):
        board = Collaboration(self.controller)

        def act(actor, action, **fields):
            return board.act("owner", "other-chat", actor, {"action": action, **fields},
                             operator=action == "create")["task"]

        task = act("operator", "create", title="Other edit", description="Update orders")["id"]
        claim = act("investigator", "claim", role="investigator", task_id=task)["claim"]
        act("investigator", "handoff", task_id=task, fence=claim["fence"], outcome="ready", summary="Reproduced",
            evidence=[{"kind": "reproduction", "reference": "orders fixture"}])
        project = self.submit([{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}])
        self.assertTrue(self.controller.step())
        with self.controller.connect() as db:
            run = db.execute("SELECT id FROM runs WHERE project_id=?", (project,)).fetchone()[0]
        self.assertEqual(self.case.row(run)["state"], "build")
        end = deadline(self.project(project))
        self.assertTrue(act("other-builder", "claim", task_id=task, role="builder", lease_seconds=180)["claim"])
        self.assertFalse(self.controller.step())
        self.assertTrue(self.case.row(run)["repository_wait"])
        with patch("factory.engine.time.time", return_value=end + 1):
            self.assertTrue(self.controller.step())
        self.assertEqual(self.case.row(run)["budget_stage"], "build")
        self.assertEqual(self.case.live.built, [])
        self.assertEqual(deadline(self.project(project)), end)
