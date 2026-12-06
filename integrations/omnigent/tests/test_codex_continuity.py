"""Keep one completed rollout while preserving the private job boundary."""
import errno
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from factory.omnigent_runner import OmnigentRunner
from omnigent_factory_extension.codex_continuity import (
    JOB_HISTORY, record_context, retain_context, seed_context,
)


class CodexContinuityTest(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.runner = OmnigentRunner.__new__(OmnigentRunner)
        self.runner.spool = self.root
        self.route = SimpleNamespace(id="codex", agent_id="approved", workspace_id="workspace", user_id="user")
        self.scope = ("1" * 12, 0, "3" * 40, "builder")
        self.context = self.runner.worker_context_path(self.scope, SimpleNamespace(route=self.route, model="model"))
        self.thread = "01a2461f-d3a9-7ef0-8edd-b1c27bbf10c4"
        self.relative = Path(f"sessions/2026/12/05/rollout-2026-12-05T07-13-40-{self.thread}.jsonl")

    def job(self, identity):
        account = self.root / identity / "account"
        home = account / "codex"
        home.mkdir(mode=0o700, parents=True)
        return account.parent, home

    def test_only_retains_confirmed_thread_and_removes_its_context_with_run(self):
        first, home = self.job("a" * 32)
        rollout = home / self.relative
        rollout.parent.mkdir(parents=True)
        rollout.write_text("prior task and prior edits\n")
        rollout.chmod(0o600)
        (home / "auth.json").write_text("excluded from retained conversation")
        record_context(first / "account", self.thread, str(rollout), {"total_tokens": 25})
        self.assertTrue(retain_context(first, self.context))
        self.assertNotIn(b"excluded", self.context.read_bytes())

        next_job, next_home = self.job("b" * 32)
        os.link(self.context, next_job / JOB_HISTORY)
        receipt = seed_context(next_job, next_home)
        self.assertEqual(receipt, {"thread": self.thread, "rollout": str(self.relative), "usage": {"total_tokens": 25}})
        self.assertEqual((next_home / self.relative).read_text(), "prior task and prior edits\n")
        self.assertFalse((next_home / "auth.json").exists())
        other_thread = "01a2461f-d3a9-7ef0-8edd-b1c27bbf10c5"
        record_context(next_job / "account", other_thread,
                       str(next_home / str(self.relative).replace(self.thread, other_thread)), {"total_tokens": 40})
        with self.assertRaisesRegex(ValueError, "did not continue"):
            retain_context(next_job, self.context)
        self.runner.delete_worker_contexts([self.scope[0]])
        self.assertFalse(self.context.exists())

    def test_context_scope_keeps_roles_attempts_bases_accounts_and_models_separate(self):
        account = SimpleNamespace(route=self.route, model="model")
        for column, value in enumerate(["2" * 12, 1, "4" * 40, "reviewer"]):
            scope = list(self.scope)
            scope[column] = value
            self.assertNotEqual(self.runner.worker_context_path(scope, account), self.context)
        account.model = "different"
        self.assertNotEqual(self.runner.worker_context_path(self.scope, account), self.context)
        account.model = "model"
        self.route.user_id = "different"
        self.assertNotEqual(self.runner.worker_context_path(self.scope, account), self.context)

    def test_completed_read_only_review_survives_an_oversized_rollout(self):
        self.check_review_retention(cleanup_denied=False)

    def test_completed_review_survives_denied_retirement_of_its_seed(self):
        with self.assertLogs("factory.omnigent_runner", level="WARNING") as messages:
            self.check_review_retention(cleanup_denied=True)
        self.assertIn(f"errno {errno.EACCES}", messages.output[0])

    def test_completed_read_only_review_survives_a_full_context_volume(self):
        self.check_review_retention(cleanup_denied=False, write_denied=True)

    def test_reviewer_worker_failure_does_not_try_optional_retention(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        job, _ = self.job("a" * 32)
        self.runner.timeout = 5
        self.runner.control = Mock()
        self.runner.control.create.return_value = job
        self.runner.control.state.return_value = {"state": "fenced"}
        self.runner.fence = Mock()
        self.runner.cancellable = AsyncMock(side_effect=RuntimeError("Fixture verdict unavailable"))

        with patch("omnigent_factory_extension.codex_continuity.retain_context") as retain:
            with self.assertRaisesRegex(RuntimeError, "Omnigent reviewer failed"):
                self.runner._build(job.name, workspace, "Current verification", lambda: False, None, None,
                                   "reviewer", True, None, {}, None, None, context=self.context)
        retain.assert_not_called()
        self.runner.fence.assert_called_once_with(job.name)

    def check_review_retention(self, *, cleanup_denied, write_denied=False):
        workspace = self.root / "workspace"
        workspace.mkdir()
        first, home = self.job("a" * 32)
        rollout = home / self.relative
        rollout.parent.mkdir(parents=True)
        rollout.write_bytes(b"previous turn")
        rollout.chmod(0o600)
        record_context(first / "account", self.thread, str(rollout), {})
        self.assertTrue(retain_context(first, self.context))

        job, home = self.job("b" * 32)
        rollout = home / self.relative
        rollout.parent.mkdir(parents=True)
        rollout.write_bytes(b"x" * 101)
        rollout.chmod(0o600)
        record_context(job / "account", self.thread, str(rollout), {})
        self.runner.timeout = 5
        self.runner.control = Mock()
        self.runner.control.create.return_value = job
        self.runner.control.state.return_value = {"state": "fenced"}
        self.runner.fence = Mock()
        verdict = {"verdict": "challenge", "finding": "Current candidate misses the required case."}
        self.runner.cancellable = AsyncMock(return_value={"reply": verdict})
        unlink = Path.unlink
        replace = Path.replace

        def store(path, target):
            if write_denied and target == self.context:
                raise OSError(errno.ENOSPC, "Fixture context volume is full")
            return replace(path, target)

        def retire(path, *args, **kwargs):
            if cleanup_denied and path == self.context:
                raise PermissionError(errno.EACCES, "Retirement unavailable")
            return unlink(path, *args, **kwargs)

        limit = 200 if write_denied else 100
        with (patch("omnigent_factory_extension.codex_continuity.MAX_ROLLOUT", limit),
              patch.object(Path, "unlink", retire), patch.object(Path, "replace", store)):
            result = self.runner._build(job.name, workspace, "Current verification", lambda: False, None, None,
                                        "reviewer", True, None, {}, None, None, context=self.context)
        self.assertEqual(result, {"reply": verdict, "context_resumed": True, "context_unavailable": True})
        self.assertEqual(self.context.exists(), cleanup_denied)
        self.runner.fence.assert_called_once_with(job.name)
