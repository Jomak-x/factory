"""Worker launch is independent from optional Omnigent project metadata."""

import os
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from httpx import ConnectError, MockTransport, Response

from factory.gitops import Interrupted
from factory.omnigent_runner import OmnigentRunner, response_json


class WorkerReceiptTests(TestCase):
    def test_accepts_pretty_printed_and_final_decisions(self):
        for text in (
            '{\n  "approach": "adapt"\n}',
            'Research complete.\n{"approach": "adapt"}',
            'Research complete.\n```json\n{\n  "approach": "adapt"\n}\n```',
        ):
            with self.subTest(text=text):
                item = {"type": "message", "content": [{"type": "output_text", "text": text}]}
                self.assertEqual(response_json([item]), {"approach": "adapt"})

    def test_earlier_decision_is_not_a_final_receipt(self):
        item = {"type": "message", "content": [
            {"type": "output_text", "text": '{"approach": "reuse"}\nI still need to review the tests.'},
        ]}
        self.assertEqual(response_json([item]), {})


class ReviewAttachmentTests(TestCase):
    draft = "https://github.com/Example-Owner/Factory/pull/23"

    def attach_with_reported_url(self, url):
        runner = object.__new__(OmnigentRunner)
        runner.repository = "Example-Owner/Factory"
        runner.review_session_id = "review"
        runner.url = "http://127.0.0.1:3010"
        runner.ui_url = "https://omnigent.example"
        runner.api_token = Mock(return_value="test-token")
        runner.review_transport = MockTransport(
            lambda request: Response(200, json={"data": [{"url": url}]})
        )
        return runner.attach_pr(self.draft)

    def test_confirms_normalized_github_repository_case(self):
        self.assertEqual(self.attach_with_reported_url("https://github.com/example-owner/factory/pull/23"), {
            "review_session_id": "review",
            "review_session_url": "https://omnigent.example/c/review",
        })

    def test_requires_exact_host_path_and_pull_request(self):
        for address in (
            "https://github.example/example-owner/factory/pull/23",
            "http://github.com/example-owner/factory/pull/23",
            "https://github.com/example-owner/other/pull/23",
            "https://github.com/example-owner/factory/PULL/23",
            "https://github.com/example-owner/factory/pull/24",
        ):
            with self.subTest(address=address), self.assertRaisesRegex(RuntimeError, "did not confirm"):
                self.attach_with_reported_url(address)


class OmnigentError(Exception):
    pass


class WorkerPlacementTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"FACTORY_OMNIGENT_API_TOKEN": ""}))
        self.enterContext(patch.dict(sys.modules, {"omnigent_client": SimpleNamespace(OmnigentError=OmnigentError)}))
        self.source_id = "a" * 32
        self.worker_id = "b" * 32
        self.host_id = "approved-factory-host"
        self.session = SimpleNamespace(
            id=self.worker_id, status="idle", sandbox_status=None, host_id=self.host_id, runner_id="fenced-runner"
        )
        self.client = SimpleNamespace(
            info=AsyncMock(return_value={"request_managed_sandbox_host_id": True}),
            sessions=SimpleNamespace(
                create_from_agent_id=AsyncMock(return_value=self.session),
                get=AsyncMock(),
                set_project=AsyncMock(),
            ),
        )
        self.runner = object.__new__(OmnigentRunner)
        self.runner.agent_id = "managed-agent"
        self.runner.split_codex = False
        self.runner.accounts_credential = None
        self.runner.record_sendoff_launch = Mock()
        self.runner.url = "http://127.0.0.1:3010"
        self.runner.ui_url = "https://omnigent.example"
        connection = AsyncMock()
        connection.__aenter__.return_value = self.client
        self.runner.client_factory = Mock(return_value=connection)
        self.runner.control = Mock()
        self.runner.control.state.return_value = {"state": "running"}
        self.runner.complete_turn = AsyncMock(return_value={"reply": {}, "usage": {"total_tokens": 11}})

    async def run_worker(self):
        return await self.runner.create_and_run(
            self.host_id, "Approved task", None, role="reviewer",
            source_chat=self.source_id, task_title="Check the candidate",
        )

    async def test_filing_happens_after_validated_launch(self):
        source = SimpleNamespace(project_id="project-current", labels={"omni_project": "legacy"})
        self.client.sessions.get.side_effect = [source, self.session]

        async def check_filing(session_id, project_id):
            self.assertEqual((session_id, project_id), (self.worker_id, "project-current"))
            self.client.sessions.create_from_agent_id.assert_awaited_once()
            self.runner.control.state.assert_called_once()
            self.runner.complete_turn.assert_not_awaited()

        self.client.sessions.set_project.side_effect = check_filing
        receipt = await self.run_worker()
        self.client.sessions.create_from_agent_id.assert_awaited_once_with(
            "managed-agent", title="Reviewer · Check the candidate", host_id=self.host_id, host_type="managed",
            sandbox_provider="factorydocker",
            labels={"factory_source_chat": self.source_id, "factory_worker_role": "reviewer"},
        )
        self.client.sessions.set_project.assert_awaited_once()
        self.assertEqual(receipt["usage"]["total_tokens"], 11)

    async def test_session_persists_source_sendoff_and_run_identity(self):
        self.client.sessions.get.side_effect = [SimpleNamespace(project_id=None, labels={}), self.session]
        placement = {
            "factory_sendoff_id": "a" * 12,
            "factory_sendoff_title": "Run acceptance checks",
            "factory_run_id": "b" * 12,
        }

        async def create_worker(*args, **kwargs):
            self.runner.record_sendoff_launch.assert_called_once_with("a" * 12, "b" * 12, self.host_id)
            return self.session

        self.client.sessions.create_from_agent_id.side_effect = create_worker
        await self.runner.create_and_run(
            self.host_id, "Approved task", None, role="reviewer", source_chat=self.source_id,
            task_title="Check the candidate", sendoff_labels=placement,
        )
        self.assertEqual(self.client.sessions.create_from_agent_id.await_args.kwargs["labels"], {
            "factory_source_chat": self.source_id, "factory_worker_role": "reviewer", **placement,
        })

    async def test_foreign_project_does_not_relaunch_worker_or_drop_receipt(self):
        source = SimpleNamespace(project_id="foreign-project", labels={})
        self.client.sessions.get.side_effect = [source, self.session]
        self.client.sessions.set_project.side_effect = OmnigentError("project not found")
        receipt = await self.run_worker()
        self.client.sessions.create_from_agent_id.assert_awaited_once()
        self.runner.complete_turn.assert_awaited_once()
        self.assertEqual(receipt["session_url"], f"https://omnigent.example/c/{self.worker_id}")

    async def test_source_lookup_failure_and_legacy_project_label(self):
        for source, expected in (
            (ConnectError("metadata unavailable"), {}),
            (SimpleNamespace(labels={"omni_project": "Legacy project"}), {"omni_project": "Legacy project"}),
        ):
            with self.subTest(source=source):
                self.client.sessions.get.side_effect = [source, self.session]
                await self.run_worker()
                self.assertEqual(self.client.sessions.create_from_agent_id.await_args.kwargs["labels"], {
                    "factory_source_chat": self.source_id,
                    "factory_worker_role": "reviewer",
                    **expected,
                })
        self.client.sessions.set_project.assert_not_awaited()

    async def test_cancel_during_optional_source_lookup_prevents_launch(self):
        stopped = False

        async def read_source(*args, **kwargs):
            nonlocal stopped
            stopped = True
            return SimpleNamespace(project_id="project-current", labels={})

        self.client.sessions.get.side_effect = read_source
        with self.assertRaises(Interrupted):
            await self.runner.create_and_run(
                self.host_id, "Approved task", None, source_chat=self.source_id, interrupted=lambda: stopped,
            )
        self.client.sessions.create_from_agent_id.assert_not_awaited()
