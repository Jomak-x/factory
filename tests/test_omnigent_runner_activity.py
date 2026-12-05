"""Optional activity reporting leaves a fenced worker handback intact."""
from pathlib import Path
from sqlite3 import OperationalError, SQLITE_BUSY
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, call, Mock

from factory.omnigent_runner import OmnigentRunner


class WorkerActivityTests(TestCase):
    def test_terminal_activity_retries_a_busy_observational_write(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            workspace, job = root / "workspace", root / "job"
            workspace.mkdir()
            job.mkdir()
            runner = object.__new__(OmnigentRunner)
            runner.timeout = 2
            runner.control = Mock()
            runner.control.create.return_value = job
            runner.control.state.return_value = {"state": "fenced"}
            runner.fence = Mock()
            runner.cancellable = AsyncMock(return_value={"reply": {}})
            totals = {"model_requests": 2, "usage_reports": 2, "input_tokens": 20, "output_tokens": 5}
            budget = Mock()
            budget.lease_usage.return_value = totals
            account = SimpleNamespace(policy=SimpleNamespace(neon_budget=budget))
            busy = OperationalError("database is locked")
            busy.sqlite_errorcode = SQLITE_BUSY
            on_activity = Mock(side_effect=[busy, None])

            result = runner._build(
                "test-job", workspace, "Approved task", lambda: False, None, account,
                "reviewer", True, None, {}, None, None, lease=Mock(), on_activity=on_activity,
            )

            self.assertEqual(result["usage"], totals)
            self.assertEqual(on_activity.call_args_list, [call(totals), call(totals)])

    def test_failed_activity_io_does_not_interrupt_turn_or_handoff(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            workspace, job = root / "workspace", root / "job"
            workspace.mkdir()
            job.mkdir()
            (workspace / "orders.py").write_text("Initial workspace\n")
            runner = object.__new__(OmnigentRunner)
            runner.timeout = 2
            runner.control = Mock()
            runner.control.create.return_value = job
            runner.control.state.return_value = {"state": "fenced"}
            runner.fence = Mock()

            async def turn(*args, **kwargs):
                sealed = job / "sealed"
                sealed.mkdir()
                (sealed / "orders.py").write_text("Fenced candidate\n")
                return {"reply": {}}

            runner.create_and_run = turn
            totals = {"model_requests": 2, "usage_reports": 2, "input_tokens": 20, "output_tokens": 5}
            budget = Mock()
            budget.lease_usage.side_effect = [OperationalError("database is locked"), totals, totals]
            account = SimpleNamespace(route=SimpleNamespace(kind="paid"), policy=SimpleNamespace(neon_budget=budget))
            lease = Mock()
            lease.worker_config.return_value = {}
            on_activity = Mock(side_effect=OSError("activity destination unavailable"))

            result = runner._build(
                "test-job", workspace, "Approved task", lambda: False, None, account,
                "builder", False, None, {}, None, None, lease=lease, on_activity=on_activity,
            )

            self.assertEqual(result["usage"], totals)
            self.assertEqual((workspace / "orders.py").read_text(), "Fenced candidate\n")
            runner.fence.assert_called_once_with("test-job")
            on_activity.assert_called_once_with(totals)
            self.assertFalse(job.exists())
