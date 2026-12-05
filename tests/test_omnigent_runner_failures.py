"""A failed managed turn keeps its useful diagnosis and still cleans up."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock

from factory.omnigent_runner import OmnigentRunner


class ManagedWorkerFailureTests(TestCase):
    def test_reviewer_failure_reports_the_safe_phase_after_fencing(self):
        for error, expected in (
            (None, "The Omnigent reviewer completed without a request recorded by the approved Neon gateway."),
            (TimeoutError("private transport evidence"), "The Omnigent reviewer exceeded its time budget."),
            (RuntimeError("private transport evidence"), "The Omnigent reviewer failed. Inspect its session."),
        ):
            with self.subTest(expected=expected), TemporaryDirectory() as scratch:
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
                runner.cancellable = AsyncMock(return_value={"reply": {}}, side_effect=error)
                budget = Mock()
                budget.lease_usage.return_value = {"model_requests": 0}
                account = SimpleNamespace(
                    model="neon/fixture", neon_cap_cents=300, budget_scope="fixture:1",
                    policy=SimpleNamespace(neon_budget=budget),
                )

                with self.assertRaises(RuntimeError) as raised:
                    runner._build(
                        "test-job", workspace, "Approved task", lambda: False, None, account,
                        "reviewer", True, None, {}, None, None, lease=Mock(),
                    )

                self.assertEqual(str(raised.exception), expected)
                runner.fence.assert_called_once_with("test-job")
                self.assertFalse(job.exists())
