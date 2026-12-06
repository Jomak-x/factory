"""Pooled Send offs wait for an executable root before starting their hard time window."""
import time
from unittest import TestCase
from unittest.mock import patch

from factory import demo
from factory.capacity import Capacity
from factory.engine import deadline
import test_parallel_builds as builds


class QueueAdmissionTests(TestCase):
    def setUp(self):
        self.case = builds.ParallelBuildTests()
        self.case.start(reservations=True, workers=3)
        self.addCleanup(self.case.doCleanups)
        self.controller = self.case.controller
        self.holder = self.case.live.gates["names"] = builds.BuilderGate()
        self.case.live.fixture_edits["names"] = "orders.py"
        self.case.approve(1, "backup", paths=["orders.py"])

    def submit(self, tasks):
        project = self.controller.create({
            "title": "One minute", "goal": "Use an available edit claim", "mode": "pr", "profile": "primary",
            "max_minutes": 1, "stack": len(tasks) > 1, "tasks": tasks,
        }, source_session="second-chat")
        self.controller.project_action(project["id"], "approve", 1)
        return project["id"]

    def project(self, project):
        with self.controller.connect() as db:
            return self.controller.row(db, "projects", project)

    def test_competing_claim_preserves_the_new_window_and_active_deadline_stays_hard(self):
        project = self.submit([{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}])
        self.case.advance_until(self.holder.started.is_set)
        self.controller.step()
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
        blocked = {**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}
        disjoint = {**demo.TASKS[2], "write_paths": ["tags.py"]}
        waiting = self.submit([blocked, {**disjoint, "depends": [blocked["key"]]}])
        ready = self.submit([blocked, {**disjoint, "depends": []}])
        self.case.advance_until(self.holder.started.is_set)
        self.case.advance_until(lambda: self.project(ready)["approved_at"] is not None)
        self.assertIsNone(self.project(waiting)["approved_at"])
        self.assertEqual(self.project(ready)["status"], "active")

    def test_changed_approval_remains_blocked_after_paths_become_available(self):
        project = self.submit([{**demo.TASKS[0], "depends": [], "write_paths": ["orders.py"]}])
        self.case.advance_until(self.holder.started.is_set)
        self.controller.step()
        current = self.controller.routing_is_current
        with patch.object(self.controller, "routing_is_current",
                          side_effect=lambda entry: entry["id"] != project and current(entry)):
            self.holder.release.set()
            self.case.advance_until(lambda: self.project(project)["status"] == "queue_blocked")
        result = self.project(project)
        self.assertIsNone(result["approved_at"])
        self.assertIn("changed", result["queue_error"])
