"""Managed sandbox, exact handoff, cancellation and PR association checks."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import tempfile
from threading import Barrier
import time
from types import SimpleNamespace
import uuid
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from deploy.smoke import fixture_container_user
from factory.gitops import Interrupted, WorkerFenceError
from factory.omnigent_runner import FencedBuildFailure, FencedTurnDeadline, OmnigentRunner, response_json
from factory.accounts import AccountPause
from omnigent_factory_extension.codex_split_appserver import MAX_PROMPT
from omnigent_factory_extension.codex_split_pause import record_account_pause, record_turn_deadline
from omnigent_factory_extension.worker_control import WorkerControl

HOST = "0" * 32


class WorkerControlTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.control = WorkerControl(Path(self.directory.name), ["docker"])
        self.job = self.control.create(HOST, expires=time.time() + 30)
        self.snapshot = self.job / "snapshot"
        self.snapshot.mkdir()
        (self.snapshot / "app.py").write_text("candidate\n")

    def test_claim_is_single_use_and_fence_releases_only_owned_lease(self):
        calls = []
        running = False

        def docker(*args, extra_env=None, timeout=15):
            nonlocal running
            calls.append(args)
            if args[0] == "run":
                self.assertIn(f"type=bind,src={self.snapshot},dst=/workspace", args)
                self.assertNotIn("host-test-token", args)
                self.assertEqual(extra_env, {"OMNIGENT_HOST_TOKEN": "host-test-token"})
                running = True
                return SimpleNamespace(returncode=0)
            if args[0] == "inspect":
                return SimpleNamespace(returncode=0 if running else 1, stdout=self.control.label,
                                       stderr="" if running else "No such object")
            self.assertEqual(args[0], "rm")
            self.assertTrue(self.snapshot.is_dir())
            running = False
            return SimpleNamespace(returncode=0)

        with patch.object(self.control, "call", side_effect=docker):
            self.control.launch(HOST, ["image"], {"OMNIGENT_HOST_TOKEN": "host-test-token"})
            with self.assertRaisesRegex(RuntimeError, "already claimed"):
                self.control.launch(HOST, ["image"], {})
            self.control.fence(HOST)
            with self.assertRaisesRegex(RuntimeError, "already claimed"):
                self.control.launch(HOST, ["image"], {})

        self.assertEqual([call[0] for call in calls], ["run", "inspect", "rm", "inspect"])
        self.assertEqual(self.control.state(self.job)["state"], "fenced")
        self.assertEqual((self.job / "sealed" / "app.py").read_text(), "candidate\n")
        self.assertFalse(self.snapshot.exists())

    def test_failed_fence_leaves_workspace_untouched(self):
        with patch.object(self.control, "call", return_value=SimpleNamespace(
            returncode=0, stdout="different-lease",
        )):
            with self.assertRaisesRegex(RuntimeError, "confirm"):
                self.control.fence(HOST)
        self.assertTrue(self.snapshot.is_dir())
        self.assertFalse((self.job / "sealed").exists())
        self.assertEqual(self.control.state(self.job)["state"], "revoked")

    def test_unconfirmed_split_broker_blocks_handback_and_allows_recovery(self):
        host_id = "2" * 32
        job = self.control.create(host_id, expires=time.time() + 30, split_route="codex",
                                  prompt_sha256="a" * 64)
        snapshot = job / "snapshot"
        snapshot.mkdir()
        broker = self.control.broker_name(host_id)
        running = {self.control.name(host_id), broker, self.control.executor_name(host_id)}
        broker_available = False

        def docker(*args):
            name = args[-1]
            if args[0] == "rm":
                running.remove(name)
                return SimpleNamespace(returncode=0)
            if name == broker and not broker_available:
                return SimpleNamespace(returncode=1, stderr="Daemon did not confirm this container")
            if name in running:
                return SimpleNamespace(returncode=0, stdout=self.control.label)
            return SimpleNamespace(returncode=1, stderr="No such object")

        with patch.object(self.control, "call", side_effect=docker):
            with self.assertRaisesRegex(RuntimeError, "confirm"):
                self.control.fence(host_id)
            self.assertEqual(running, {broker})
            self.assertTrue(snapshot.is_dir())
            broker_available = True
            self.control.fence(host_id)

        self.assertFalse(running)
        self.assertFalse(snapshot.exists())
        self.assertTrue((job / "sealed").is_dir())

    def test_read_only_job_mount_is_enforced_by_docker(self):
        other_host = "1" * 32
        job = self.control.create(other_host, expires=time.time() + 30, read_only=True)
        snapshot = job / "snapshot"
        snapshot.mkdir()
        with patch.object(self.control, "call", return_value=SimpleNamespace(returncode=0)) as docker:
            self.control.launch(other_host, ["image"], {})
        self.assertIn(f"type=bind,src={snapshot},dst=/workspace,readonly", docker.call_args.args)


class ProviderTests(unittest.TestCase):
    def test_provider_keeps_exact_host_routing_and_launch_credential_separate(self):
        try:
            from omnigent.community.sandbox.factorydocker import FactoryDockerLauncher, ProviderConfig
        except ImportError:
            self.skipTest("Matching Omnigent provider API is unavailable")
        with tempfile.TemporaryDirectory() as spool:
            launcher = FactoryDockerLauncher(config=ProviderConfig(
                spool=Path(spool), worker_image="sha256:" + "0" * 64,
                worker_network="factory-private", worker_user="1000:1000",
                owner="test-owner", worker_server_url="http://omnigent:6767",
            ))
            launcher.bind_owner("test-owner")
            with patch.object(launcher.control, "launch") as launch:
                path = launcher.start_host(
                    "reserved-id", token="scoped-fixture-token", host_id=HOST, host_name="managed-00000000",
                    server_url="https://omni.example",
                    host_config={"host": {"slice_key_enabled": True, "recover_interrupted_sessions": True}},
                )
                host_id, args, env = launch.call_args.args
            self.assertEqual(path, "/workspace")
            self.assertEqual(host_id, HOST)
            self.assertIn("OMNIGENT_HOST_SLICE_KEY_ENABLED=1", args)
            self.assertIn("compress=false", args)
            self.assertNotIn("scoped-fixture-token", args)
            self.assertEqual(env, {"OMNIGENT_HOST_TOKEN": "scoped-fixture-token"})


class RunnerTests(unittest.TestCase):
    def test_plain_text_reply_has_no_structured_result(self):
        reply = response_json([{
            "type": "message",
            "content": [{"type": "output_text", "text": "Implemented the change."}],
        }])
        self.assertEqual(reply, {})

    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        self.spool = root / "spool"
        self.spool.mkdir(mode=0o700)
        self.workspace = root / "data" / "workspace"
        self.workspace.mkdir(parents=True)
        (self.workspace / ".git").mkdir()
        (self.workspace / "app.py").write_text("base\n")
        self.live = SimpleNamespace(
            repository="org/project", repo_path=root / "data" / "repository",
            timeout=10, docker=["docker"],
        )
        self.config = {
            "url": "https://omnigent.example",
            "agent_id": "registered_builder", "spool": str(self.spool),
            "review_session_id": "conv_review",
        }

    def test_ui_can_use_plain_http_only_at_the_same_loopback_origin(self):
        url = "http://127.0.0.1:13012"
        for ui_url in (None, url, url + "/"):
            options = {"url": url}
            if ui_url is not None:
                options["ui_url"] = ui_url
            runner = OmnigentRunner({**self.config, **options}, self.live, client_factory=object())
            self.assertEqual(runner.ui_url, url)
        for ui_url in ("http://localhost:13012", "http://127.0.0.1:13013", "http://omni.example:13012"):
            with self.subTest(ui_url=ui_url), self.assertRaisesRegex(ValueError, "private HTTPS"):
                OmnigentRunner({**self.config, "url": url, "ui_url": ui_url}, self.live, client_factory=object())
        public = "https://omni.example"
        runner = OmnigentRunner({**self.config, "url": url, "ui_url": public}, self.live, client_factory=object())
        self.assertEqual(runner.ui_url, public)

    def test_omni_accounts_does_not_fall_back_to_static_token(self):
        config = {**self.config, "url": "http://127.0.0.1:13012",
                  "accounts_credentials_file": str(self.spool.parent / "accounts.json")}
        with patch.dict(os.environ, {"FACTORY_OMNIGENT_API_TOKEN": "test-token"}):
            with self.assertRaisesRegex(ValueError, "either.*credential file or.*static token"):
                OmnigentRunner(config, self.live, client_factory=object())

    def test_sdk_managed_builder_binds_exact_host_and_hands_back_fenced_snapshot(self):
        try:
            from omnigent_client import OmnigentClient
        except ImportError:
            self.skipTest("Matching Omnigent SDK and server schema are unavailable")
        calls = []
        context = {}
        session_url = []
        host_status = {"running": False}

        async def http(request):
            path = request.url.path
            calls.append((request.method, path))
            if path == "/v1/info":
                return httpx.Response(200, json={"request_managed_sandbox_host_id": True})
            if path == "/v1/sessions":
                payload = json.loads(request.content)
                host_id = payload.pop("host_id")
                self.assertEqual(payload, {
                    "agent_id": "registered_builder", "host_type": "managed",
                    "sandbox_provider": "factorydocker", "title": "Factory builder",
                })
                context["host"] = host_id
                runner.control.launch(host_id, ["pinned-image"], {})
                return httpx.Response(201, json={
                    "id": "conv_build", "agent_id": "registered_builder", "created_at": 0,
                    "status": "launching",
                })
            if path == "/v1/sessions/conv_build":
                self.assertEqual(session_url, ["https://omnigent.example/c/conv_build"])
                return httpx.Response(200, json={
                    "id": "conv_build", "agent_id": "registered_builder", "created_at": 0,
                    "status": "idle", "host_id": context["host"], "runner_id": "runner_a",
                    "workspace": "/workspace",
                })
            if path.endswith("/events"):
                snapshot = runner.control.job(context["host"]) / "snapshot"
                self.assertFalse((snapshot / ".git").exists())
                self.assertIn("approved task", request.content.decode())
                (snapshot / "app.py").write_text("candidate\n")
                return httpx.Response(202, json={"queued": False})
            if path.endswith("/stream"):
                frames = [
                    {"type": "session.status", "conversation_id": "conv_build", "status": "idle"},
                    {"type": "response.completed", "response": {
                        "id": "resp_build", "status": "completed", "model": "test", "created_at": 0,
                        "output": [{"type": "message", "content": [{
                            "type": "output_text", "text": "Done",
                        }]}],
                    }},
                ]
                lines = "".join(
                    f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n" for frame in frames
                )
                return httpx.Response(200, text=lines, headers={"Content-Type": "text/event-stream"})
            self.fail(f"Unexpected request: {request.method} {path}")

        def docker(*args, extra_env=None, timeout=15):
            if args[0] == "run":
                host_status["running"] = True
            elif args[0] == "inspect":
                running = host_status["running"]
                return SimpleNamespace(returncode=0 if running else 1, stdout=runner.control.label,
                                       stderr="" if running else "No such object")
            else:
                self.assertEqual(args[0], "rm")
                self.assertEqual((self.workspace / "app.py").read_text(), "base\n")
                host_status["running"] = False
            return SimpleNamespace(returncode=0)

        runner = OmnigentRunner(
            self.config, self.live, client_factory=lambda *args, **kw: OmnigentClient(
                *args, **kw, transport=httpx.MockTransport(http)
            ),
        )
        with patch.object(runner.control, "call", side_effect=docker):
            result = runner.build(self.workspace, "Implement approved task", lambda: False,
                                  on_session=session_url.append)
        self.assertEqual(result["session_id"], "conv_build")
        self.assertIsNone(result["rebuttal"])
        self.assertEqual((self.workspace / "app.py").read_text(), "candidate\n")
        self.assertTrue((self.workspace / ".git").is_dir())
        self.assertFalse(host_status["running"])
        self.assertEqual(list(self.spool.iterdir()), [])
        self.assertEqual(calls[-2:], [("GET", "/v1/sessions/conv_build/stream"),
                                      ("POST", "/v1/sessions/conv_build/events")])

    def test_paid_pi_requires_exact_host_receipt_capability_before_admission(self):
        for capability in ({}, {"factory_pi_terminal_receipt_v1": False},
                           {"factory_pi_terminal_receipt_v1": 1}, {"factory_pi_terminal_receipt_v1": "true"}):
            with self.subTest(capability=capability):
                account = SimpleNamespace(route=SimpleNamespace(kind="paid", provider="neon", agent_id="pi"))
                sessions = SimpleNamespace(create_from_agent_id=AsyncMock(), get=AsyncMock(), post_event=AsyncMock())
                info = AsyncMock(return_value={"request_managed_sandbox_host_id": True, **capability})

                @asynccontextmanager
                async def client_factory(*_args, **_options):
                    yield SimpleNamespace(info=info, sessions=sessions)

                runner = OmnigentRunner(self.config, self.live, client_factory=client_factory)
                with self.assertRaisesRegex(RuntimeError, "Upgrade the Omnigent host"):
                    asyncio.run(runner.create_and_run(HOST, "Approved review", None, account, role="reviewer"))
                info.assert_awaited_once_with()
                sessions.create_from_agent_id.assert_not_awaited()
                sessions.get.assert_not_awaited()
                sessions.post_event.assert_not_awaited()

    def test_paid_pi_admits_an_approved_profile_on_a_receipt_capable_host(self):
        account = SimpleNamespace(model="neon/approved", route=SimpleNamespace(
            kind="paid", provider="neon", agent_id="pi",
        ))
        sessions = SimpleNamespace(
            create_from_agent_id=AsyncMock(return_value=SimpleNamespace(id="conv_pi")),
            get=AsyncMock(return_value=SimpleNamespace(
                status="idle", sandbox_status=None, host_id=HOST, runner_id="runner_pi", agent_id="pi",
            )),
        )
        info = AsyncMock(return_value={"request_managed_sandbox_host_id": True, "factory_pi_terminal_receipt_v1": True})

        @asynccontextmanager
        async def client_factory(*_args, **_options):
            yield SimpleNamespace(info=info, sessions=sessions)

        runner = OmnigentRunner(self.config, self.live, client_factory=client_factory)
        with (
            patch.object(runner.control, "state", return_value={"state": "running", "neon": {"model": "approved"}}),
            patch.object(runner, "session_agent", return_value={"id": "pi", "harness": "pi-native"}),
            patch.object(runner, "complete_turn", return_value={"reply": {"verdict": "accept"}, "usage": {}}),
        ):
            result = asyncio.run(runner.create_and_run(HOST, "Approved review", None, account, role="reviewer"))
        info.assert_awaited_once_with()
        sessions.create_from_agent_id.assert_awaited_once_with(
            "pi", title="Factory reviewer", host_id=HOST, host_type="managed", sandbox_provider="factorydocker",
        )
        self.assertEqual(result["reply"], {"verdict": "accept"})

    def test_live_runner_rejects_the_local_codex_fixture_provider(self):
        config = {**self.config, "split_codex": True}
        with self.assertRaisesRegex(ValueError, "credential-free fixture"):
            OmnigentRunner(config, self.live, client_factory=object)

    def test_managed_stop_blocks_session_creation_and_prompt_submission(self):
        for stop_after in ("info", "launch_guard", "stream"):
            with self.subTest(stop_after=stop_after):
                stopped = False
                running = False
                host_id = None
                admitting = False

                async def info():
                    nonlocal stopped
                    stopped = stop_after == "info"
                    return {"request_managed_sandbox_host_id": True}

                async def create(_agent, **options):
                    nonlocal host_id
                    self.assertTrue(admitting)
                    host_id = options["host_id"]
                    runner.control.launch(host_id, ["pinned-image"], {})
                    return SimpleNamespace(id="conv_worker")

                async def get(*_args, **_options):
                    self.assertFalse(admitting)
                    return SimpleNamespace(sandbox_status=None, status="idle", host_id=host_id, runner_id="runner")

                async def stream(_session):
                    nonlocal stopped
                    if stop_after == "stream":
                        stopped = True
                    yield SimpleNamespace(type="session.status", status="idle")
                    yield SimpleNamespace(type="response.completed", response=SimpleNamespace(
                        id="resp_worker", status="completed", output=[],
                    ))

                sessions = SimpleNamespace(
                    create_from_agent_id=AsyncMock(side_effect=create), get=get, stream=stream, post_event=AsyncMock(),
                )

                @asynccontextmanager
                async def client_factory(*_args, **_options):
                    yield SimpleNamespace(info=info, sessions=sessions)

                @asynccontextmanager
                async def guard_launch(_interrupted):
                    nonlocal admitting
                    if stop_after == "launch_guard":
                        raise Interrupted()
                    admitting = True
                    try:
                        yield
                    finally:
                        admitting = False

                def docker(*args, **_options):
                    nonlocal running
                    if args[0] == "inspect":
                        return SimpleNamespace(returncode=0 if running else 1, stdout=runner.control.label,
                                               stderr="" if running else "No such object")
                    self.assertIn(args[0], {"run", "rm"})
                    running = args[0] == "run"
                    return SimpleNamespace(returncode=0)

                runner = OmnigentRunner(self.config, self.live, client_factory=client_factory)
                with (
                    patch.object(runner.control, "call", side_effect=docker),
                    patch.object(runner, "fence", wraps=runner.fence) as fence,
                ):
                    with self.assertRaises(Interrupted):
                        runner.build(self.workspace, "Approved prompt", lambda: stopped, worker_launch_guard=guard_launch)
                if stop_after != "stream":
                    sessions.create_from_agent_id.assert_not_awaited()
                else:
                    sessions.create_from_agent_id.assert_awaited_once()
                sessions.post_event.assert_not_awaited()
                fence.assert_called_once()
                self.assertFalse(running)
                self.assertEqual(list(self.spool.iterdir()), [])
                self.assertEqual((self.workspace / "app.py").read_text(), "base\n")

    def test_managed_stop_rejects_completion_between_cancellation_polls(self):
        runner = OmnigentRunner(self.config, self.live, client_factory=object)
        stopped = False

        async def completed(*_args, **_options):
            nonlocal stopped
            stopped = True
            return {"reply": {"done": True}}

        with patch.object(runner, "create_and_run", side_effect=completed):
            with self.assertRaises(Interrupted):
                asyncio.run(runner.cancellable(HOST, "Approved prompt", lambda: stopped, None))

    def test_split_codex_matches_the_completed_turn_when_output_is_omitted(self):
        async def events(_):
            yield SimpleNamespace(type="session.status", status="idle")
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(
                id="resp_current", status="completed", output=[], usage={"input_tokens": 2},
            ))

        def message(response_id, text):
            return {"type": "message", "role": "assistant", "response_id": response_id,
                    "content": [{"type": "output_text", "text": text}]}

        client = SimpleNamespace(sessions=SimpleNamespace(
            stream=events, post_event=AsyncMock(), list_items=AsyncMock(return_value=SimpleNamespace(data=[
                message("resp_unrelated", '{"result":"unrelated"}'),
                message("resp_current", '{"result":"current"}'),
            ])),
        ))
        result = asyncio.run(OmnigentRunner.complete_turn(
            client, "conv_worker", "Approved prompt", native_codex=False, split_codex=True,
        ))
        self.assertEqual(result, {"reply": {"result": "current"}, "usage": {"input_tokens": 2}})
        client.sessions.list_items.assert_awaited_once_with("conv_worker", order="desc", limit=50)

    def test_split_codex_completed_response_normalizes_disjoint_input_and_cache(self):
        for incoming in (2, 7):
            with self.subTest(incoming=incoming):
                async def events(_):
                    yield SimpleNamespace(type="session.status", status="idle")
                    yield SimpleNamespace(type="response.completed", response=SimpleNamespace(
                        id="resp_current", status="completed",
                        output=[{"type": "message", "content": [{"type": "output_text", "text": '{"done":true}'}]}],
                        usage=SimpleNamespace(input_tokens=incoming, output_tokens=4, total_tokens=11,
                                              cache_read_input_tokens=5),
                    ))

                client = SimpleNamespace(sessions=SimpleNamespace(stream=events, post_event=AsyncMock()))
                turn = asyncio.run(OmnigentRunner.complete_turn(
                    client, "conv_worker", "Approved prompt", native_codex=False, split_codex=True,
                ))
                self.assertEqual(turn["reply"], {"done": True})
                self.assertEqual(turn["usage"], {
                    "input_tokens": 7, "cached_input_tokens": 5, "output_tokens": 4, "total_tokens": 11,
                })

    @staticmethod
    def pi_status(status, turn_id, completed_output_sha256=None, *, outcome=None):
        from omnigent_client._sessions import _try_parse_envelope

        return _try_parse_envelope(json.dumps({
            "type": "session.status", "conversation_id": "conv_worker", "status": status,
            "response_id": turn_id, "completed_output_sha256": completed_output_sha256,
            "pi_turn_outcome": outcome,
        }))

    def test_pi_ignores_queue_ack_and_waits_for_the_exact_completed_native_response(self):
        stale_turn, current_turn = "pi-1780000000000-1", "pi-1780000000001-2"
        approved_reply = json.dumps({"verdict": "accept"})
        completed = sha256(approved_reply.encode()).hexdigest()

        async def events(_):
            yield self.pi_status("running", stale_turn)
            # Omnigent acknowledges the queued terminal prompt before Pi starts it.
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(
                id="queue_ack", status="completed", output=[], usage=None,
            ))
            yield self.pi_status("running", current_turn)
            yield self.pi_status("idle", stale_turn, "b" * 64, outcome="completed")
            yield self.pi_status("failed", stale_turn, outcome="failed")
            yield self.pi_status("idle", current_turn)  # preliminary subagent.status
            client.sessions.list_items.assert_not_awaited()
            yield self.pi_status("idle", current_turn, completed, outcome="completed")

        def item(response_id, text):
            return {"type": "message", "role": "assistant", "response_id": response_id,
                    "content": [{"type": "output_text", "text": text}]}

        client = SimpleNamespace(sessions=SimpleNamespace(
            stream=events, post_event=AsyncMock(), list_items=AsyncMock(return_value=SimpleNamespace(data=[
                item("pi-turn-1-1780000000001-3", approved_reply),
                item("pi-turn-1-1780000000000-2", '{"verdict":"stale"}'),
            ])),
        ))
        account = SimpleNamespace(route=SimpleNamespace(kind="paid", provider="neon"))
        result = asyncio.run(OmnigentRunner.complete_turn(client, "conv_worker", "Approved review", account))
        self.assertEqual(result, {"reply": {"verdict": "accept"}, "usage": {}})
        client.sessions.post_event.assert_awaited_once()
        client.sessions.list_items.assert_awaited_once_with("conv_worker", order="desc", limit=50)

    def test_pi_refuses_a_second_native_turn_or_an_unretained_reply(self):
        turn = "pi-1780000000001-1"
        for observed_start, terminal, reason in (
            (True, self.pi_status("running", "pi-1780000000002-2"), "More than one Pi turn"),
            (True, self.pi_status("idle", turn, "b" * 64, outcome="completed"), "No assistant response matched"),
            (True, self.pi_status("idle", turn, outcome="completed"), "did not report verifiable final output"),
            (True, self.pi_status("idle", turn, outcome="cancelled"), "reported a cancelled turn"),
            (False, self.pi_status("idle", turn, outcome="completed"), "reported an outcome before its turn start"),
        ):
            with self.subTest(reason=reason):
                async def events(_):
                    yield self.pi_status("idle", None)
                    if observed_start:
                        yield self.pi_status("running", turn)
                    yield terminal
                    self.fail("A confirmed invalid terminal event should fail promptly")

                client = SimpleNamespace(sessions=SimpleNamespace(
                    stream=events, post_event=AsyncMock(), list_items=AsyncMock(return_value=SimpleNamespace(data=[])),
                ))
                account = SimpleNamespace(route=SimpleNamespace(kind="paid", provider="neon"))
                with self.assertRaisesRegex(RuntimeError, reason):
                    asyncio.run(OmnigentRunner.complete_turn(client, "conv_worker", "Approved review", account))

    def test_stale_worker_activity_cannot_replace_completed_response_usage(self):
        runner = OmnigentRunner({**self.config, "split_codex": True}, self.live,
                                client_factory=object, allow_split_fixture=True)
        account = SimpleNamespace(route=SimpleNamespace(id="codex", kind="subscription"))
        early = {"input_tokens": 7, "cached_input_tokens": 5, "output_tokens": 4, "total_tokens": 11}
        final = {"input_tokens": 20, "output_tokens": 6, "total_tokens": 26}

        async def completed(*args, poll_activity, **kwargs):
            poll_activity()
            return {"usage": final}

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        for last in (early, OSError("receipt unavailable"), final):
            with self.subTest(last=last), patch.object(runner, "cancellable", side_effect=completed), patch.object(
                runner.control, "call", return_value=absent,
            ), patch("omnigent_factory_extension.codex_split_pause.read_worker_activity", side_effect=[early, last]):
                seen = []
                result = runner.build(self.workspace, "Approved prompt", lambda: False, account=account,
                                      read_only=True, on_activity=seen.append)
                self.assertEqual(seen[0], early)
                self.assertEqual(result["usage"], final)

    def test_dedicated_helper_requires_single_worker_codex_binding(self):
        runner = OmnigentRunner({**self.config, "split_codex": True}, self.live,
                                client_factory=object, allow_split_fixture=True)
        account = SimpleNamespace(route=SimpleNamespace(id="codex", kind="subscription"))

        async def run_helper(host_id, prompt, interrupted, on_session, **options):
            state = runner.control.state(runner.control.job(host_id))
            self.assertEqual(options["role"], "helper")
            self.assertIs(state["read_only"], True)
            self.assertIs(state["no_delegation"], True)
            return {"reply": {"findings": "Fixture finding"}}

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        with patch.object(runner, "cancellable", side_effect=run_helper) as run, patch.object(
            runner.control, "call", return_value=absent,
        ):
            with self.assertRaisesRegex(ValueError, "read-only split Codex"):
                runner.build(self.workspace, "Approved prompt", lambda: False, account=account, role="helper")
            with self.assertRaisesRegex(ValueError, "read-only split Codex"):
                runner.build(self.workspace, "Approved prompt", lambda: False, role="helper", read_only=True)
            result = runner.build(self.workspace, "Approved prompt", lambda: False, account=account,
                                  role="helper", read_only=True)
            run.assert_awaited_once()
        self.assertEqual(result["reply"], {"findings": "Fixture finding"})

    def test_multiple_managed_turns_can_reach_the_same_login(self):
        runner = OmnigentRunner({**self.config, "split_codex": "subscription"}, self.live, client_factory=object)
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", workspace_id="workspace", user_id="user",
                                  broker=SimpleNamespace(allow_prepaid_credits=False)),
            model="gpt-6.2-sol",
            policy=SimpleNamespace(low_percent=98),
        )
        overlap = Barrier(2, timeout=4)

        def run(host, workspace, instructions, interrupted, on_session, account, role, read_only,
                capture_interrupted, binding, *placement, **options):
            overlap.wait()
            self.assertEqual(binding["split_subscription"]["user_id"], "user")
            return host

        with patch.object(runner, "_build", side_effect=run), ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(runner.build, self.workspace, f"Job {index}", lambda: False, account=account)
                    for index in range(2)]
            self.assertNotEqual(jobs[0].result(), jobs[1].result())

    def test_split_broker_quota_receipt_preserves_the_fenced_workspace(self):
        runner = OmnigentRunner({**self.config, "split_codex": True}, self.live,
                                client_factory=object, allow_split_fixture=True)
        account = SimpleNamespace(route=SimpleNamespace(id="codex", kind="subscription"),
                                  snapshot={"status": "connected", "limit_status": "reported"})

        async def update(host_id, prompt, interrupted, on_session, **_):
            job = runner.control.job(host_id)
            (job / "snapshot" / "app.py").write_text("partial candidate\n")
            account_dir = job / "account"
            account_dir.mkdir(mode=0o700)
            record_account_pause(account_dir, host_id, "quota")
            raise RuntimeError("Omnigent returned a generic ACP failure")

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        with patch.object(runner, "cancellable", side_effect=update), patch.object(runner.control, "call", return_value=absent):
            with self.assertRaises(AccountPause) as paused:
                runner.build(self.workspace, "Approved prompt", lambda: False, account=account)
        self.assertEqual(paused.exception.reason, "quota")
        self.assertEqual(paused.exception.snapshot["limit_status"], "low")
        self.assertEqual((self.workspace / "app.py").read_text(), "partial candidate\n")
        self.assertTrue((self.workspace / ".git").is_dir())
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_only_exact_broker_deadline_claims_a_fenced_builder_continuation(self):
        runner = OmnigentRunner({**self.config, "split_codex": "subscription"}, self.live, client_factory=object)
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", workspace_id="workspace",
                                  user_id="user", broker=SimpleNamespace(allow_prepaid_credits=False)),
            model="fixture-codex", policy=SimpleNamespace(low_percent=98),
        )
        eligible = []

        async def fail(host_id, prompt, interrupted, on_session, **_):
            self.assertEqual(eligible, ["builder"] if role == "builder" else [])
            job = runner.control.job(host_id)
            (job / "snapshot" / "app.py").write_text("rejected work" if unsafe else "partial work")
            (job / "account").mkdir(mode=0o700)
            record_turn_deadline(job / "account", host_id if exact else "e" * 32)
            if unsafe:
                (job / "snapshot" / "unsafe").symlink_to("app.py")
            raise RuntimeError("Generic transport failure")

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        with patch.object(runner, "cancellable", side_effect=fail), patch.object(runner.control, "call", return_value=absent):
            for exact, unsafe, role, expected in ((False, False, "builder", FencedBuildFailure),
                                                  (True, False, "repair", FencedBuildFailure),
                                                  (True, False, "builder", FencedTurnDeadline),
                                                  (True, True, "builder", RuntimeError)):
                eligible.clear()
                with self.subTest(exact=exact, unsafe=unsafe, role=role), self.assertRaises(expected) as error:
                    runner.build(self.workspace, "Approved prompt", lambda: False, account=account, role=role,
                                 on_deadline_recovery=lambda: eligible.append(role))
                self.assertIs(type(error.exception), expected)
        self.assertEqual((self.workspace / "app.py").read_text(), "partial work")
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_continuation_preserves_the_account_stop_when_taking_over_the_fenced_workspace(self):
        runner = OmnigentRunner({**self.config, "split_codex": "subscription", "timeout_seconds": 30},
                                self.live, client_factory=object)
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", workspace_id="workspace",
                                  user_id="user", broker=SimpleNamespace(allow_prepaid_credits=False)),
            model="fixture-codex", policy=SimpleNamespace(low_percent=98), snapshot={"id": "codex"},
        )
        stopped = False

        async def stop(host_id, prompt, interrupted, on_session, **_):
            nonlocal stopped
            job = runner.control.job(host_id)
            (job / "snapshot" / "app.py").write_text("partial work")
            account_dir = job / "account"
            account_dir.mkdir(mode=0o700)
            record_account_pause(account_dir, host_id, "quota")
            stopped = takeover
            if reject_snapshot:
                (job / "snapshot" / "unsafe").symlink_to("app.py")
            raise failure

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        for failure, reject_snapshot, takeover, fail_cleanup, capture in (
            (RuntimeError("Model transport stopped"), False, True, False, True),
            (Interrupted(), False, True, False, True), (Interrupted(), True, True, False, True),
            (RuntimeError("Model transport stopped"), True, False, False, True),
            (Interrupted(), False, True, False, False),
            (RuntimeError("Model transport stopped"), True, False, True, True),
        ):
            stopped = False
            (self.workspace / "app.py").write_text("retained checkpoint")
            remove_tree = shutil.rmtree

            def remove(path):
                if fail_cleanup and Path(path).parent == self.spool:
                    raise OSError("Fixture cleanup failed")
                remove_tree(path)

            with (self.subTest(failure=type(failure).__name__, reject_snapshot=reject_snapshot,
                               takeover=takeover, fail_cleanup=fail_cleanup, capture=capture),
                  patch.object(runner, "cancellable", side_effect=stop),
                  patch.object(runner.control, "call", return_value=absent),
                  patch("factory.omnigent_runner.shutil.rmtree", side_effect=remove), self.assertRaises(AccountPause)):
                runner.build(self.workspace, "Approved prompt", lambda: stopped, account=account,
                             continuation_deadline=time.time() + 20, capture_interrupted=lambda: capture)
            self.assertEqual((self.workspace / "app.py").read_text(),
                             "retained checkpoint" if reject_snapshot else "partial work")
            self.assertEqual(len(list(self.spool.iterdir())), int(fail_cleanup))

    def test_continuation_preserves_an_unreadable_broker_stop_as_uncertain(self):
        runner = OmnigentRunner({**self.config, "split_codex": "subscription", "timeout_seconds": 30},
                                self.live, client_factory=object)
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", workspace_id="workspace",
                                  user_id="user", broker=SimpleNamespace(allow_prepaid_credits=False)),
            model="fixture-codex", policy=SimpleNamespace(low_percent=98), snapshot={"id": "codex"},
        )

        async def stop(host_id, _prompt, _interrupted, _on_session, **_):
            job = runner.control.job(host_id)
            (job / "snapshot" / "app.py").write_text("latest fenced work")
            account_dir = job / "account"
            account_dir.mkdir(mode=0o700)
            record_account_pause(account_dir, host_id, "quota")
            (account_dir / "account-pause.json").write_text("{interrupted fixture write")
            raise RuntimeError("Fixture broker stopped")

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        with (patch.object(runner, "cancellable", side_effect=stop),
              patch.object(runner.control, "call", return_value=absent), self.assertRaises(AccountPause) as pause):
            runner.build(self.workspace, "Approved prompt", lambda: False, account=account,
                         continuation_deadline=time.time() + 20)
        self.assertEqual(pause.exception.reason, "stop_unconfirmed")
        self.assertEqual((self.workspace / "app.py").read_text(), "latest fenced work")

    def test_cleanup_failure_does_not_discard_a_validated_continuation_handback(self):
        runner = OmnigentRunner({**self.config, "split_codex": "subscription", "timeout_seconds": 30},
                                self.live, client_factory=object)
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", workspace_id="workspace",
                                  user_id="user", broker=SimpleNamespace(allow_prepaid_credits=False)),
            model="fixture-codex", policy=SimpleNamespace(low_percent=98), snapshot={"id": "codex"},
        )
        stopped = False
        remove_tree = shutil.rmtree

        def remove(path):
            if Path(path).parent == self.spool:
                raise OSError("Fixture cleanup failed")
            remove_tree(path)

        async def finish(host_id, prompt, interrupted, on_session, **_):
            nonlocal stopped
            job = runner.control.job(host_id)
            (job / "snapshot" / "app.py").write_text("validated handback")
            if outcome is FencedTurnDeadline:
                (job / "account").mkdir(mode=0o700)
                record_turn_deadline(job / "account", host_id)
                raise RuntimeError("Fixture turn failed")
            if outcome is Interrupted:
                stopped = True
                raise Interrupted()
            return {}

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        for outcome in (None, Interrupted, FencedTurnDeadline):
            stopped = False
            expires = None if outcome is FencedTurnDeadline else time.time() + 20
            with (self.subTest(outcome=outcome), patch.object(runner, "cancellable", side_effect=finish),
                  patch.object(runner.control, "call", return_value=absent),
                  patch("factory.omnigent_runner.shutil.rmtree", side_effect=remove)):
                if outcome is None:
                    self.assertEqual(runner.build(self.workspace, "Approved prompt", lambda: stopped, account=account,
                                                  continuation_deadline=expires, capture_interrupted=lambda: True), {})
                else:
                    with self.assertRaises(outcome):
                        runner.build(self.workspace, "Approved prompt", lambda: stopped, account=account,
                                     continuation_deadline=expires, capture_interrupted=lambda: True)
            self.assertEqual((self.workspace / "app.py").read_text(), "validated handback")
            retained, = self.spool.iterdir()
            self.assertEqual(runner.control.state(retained)["state"], "fenced")
            remove_tree(retained)

    def test_local_cleanup_error_does_not_discard_an_installed_continuation(self):
        runner = OmnigentRunner({**self.config, "split_codex": "subscription", "timeout_seconds": 30},
                                self.live, client_factory=object)
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", workspace_id="workspace",
                                  user_id="user", broker=SimpleNamespace(allow_prepaid_credits=False)),
            model="fixture-codex", policy=SimpleNamespace(low_percent=98), snapshot={"id": "codex"},
        )
        remove_tree = shutil.rmtree

        def remove(path):
            if Path(path).name.startswith(".handoff-"):
                raise OSError("Fixture controller cleanup failed")
            remove_tree(path)

        async def finish(host_id, prompt, interrupted, on_session, **_):
            snapshot = runner.control.job(host_id) / "snapshot"
            (snapshot / "app.py").write_text("installed handback")
            return {}

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        with (patch.object(runner, "cancellable", side_effect=finish),
              patch.object(runner.control, "call", return_value=absent),
              patch("factory.live.shutil.rmtree", side_effect=remove)):
            self.assertEqual(runner.build(self.workspace, "Approved prompt", lambda: False, account=account,
                                          continuation_deadline=time.time() + 20), {})
        self.assertEqual((self.workspace / "app.py").read_text(), "installed handback")
        self.assertTrue((self.workspace / ".git").is_dir())
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_continuation_uses_remaining_time_for_spool_and_runner(self):
        runner = OmnigentRunner({**self.config, "split_codex": "subscription", "timeout_seconds": 30},
                                self.live, client_factory=object)
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", workspace_id="workspace",
                                  user_id="user", broker=SimpleNamespace(allow_prepaid_credits=False)),
            model="fixture-codex", policy=SimpleNamespace(low_percent=98),
        )
        remaining = time.time() + 20

        async def complete(host_id, prompt, interrupted, on_session, *, expires_at, **_):
            state = runner.control.state(runner.control.job(host_id))
            self.assertEqual(expires_at, remaining)
            self.assertEqual(state["expires"], remaining)
            self.assertLess(state["turn_deadline_at"], state["expires"])
            return {}

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        with patch.object(runner, "cancellable", side_effect=complete), patch.object(runner.control, "call", return_value=absent):
            self.assertEqual(runner.build(self.workspace, "Approved prompt", lambda: False, account=account,
                                          continuation_deadline=remaining), {})
            with self.assertRaisesRegex(RuntimeError, "remaining project time"):
                runner.build(self.workspace, "Approved prompt", lambda: False, account=account,
                             continuation_deadline=time.time() + 2)
            self.assertEqual(list(self.spool.iterdir()), [])

    def test_first_turn_keeps_its_normal_timeout_when_the_project_cannot_fit_a_continuation(self):
        runner = OmnigentRunner({**self.config, "split_codex": "subscription", "timeout_seconds": 30},
                                self.live, client_factory=object)
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", workspace_id="workspace",
                                  user_id="user", broker=SimpleNamespace(allow_prepaid_credits=False)),
            model="fixture-codex", policy=SimpleNamespace(low_percent=98),
        )
        eligible = []

        async def complete(host_id, prompt, interrupted, on_session, **options):
            state = runner.control.state(runner.control.job(host_id))
            self.assertNotIn("turn_deadline_at", state)
            self.assertNotIn("expires_at", options)
            return {}

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        with patch.object(runner, "cancellable", side_effect=complete), patch.object(runner.control, "call", return_value=absent):
            self.assertEqual(runner.build(self.workspace, "Approved prompt", lambda: False, account=account,
                                          project_deadline=time.time() + 25,
                                          on_deadline_recovery=lambda: eligible.append(True)), {})
        self.assertEqual(eligible, [True])

    def test_split_codex_rejects_oversized_prompt_before_launch(self):
        runner = OmnigentRunner({**self.config, "split_codex": True}, self.live,
                                client_factory=object, allow_split_fixture=True)
        account = SimpleNamespace(route=SimpleNamespace(id="codex", kind="subscription"))
        exact = "é" * (MAX_PROMPT // 2)
        with patch.object(runner, "_build", return_value={}) as launch:
            with self.assertRaisesRegex(ValueError, "Codex prompt is too large"):
                runner.build(self.workspace, exact + "x", lambda: False, account=account)
            launch.assert_not_called()
            runner.build(self.workspace, exact, lambda: False, account=account)
            self.assertEqual(launch.call_args.args[2], exact)

    def test_failed_builder_imports_only_validated_source_after_fencing(self):
        runner = OmnigentRunner(self.config, self.live, client_factory=object)
        private = "fixture-token-in-sdk-error"

        async def fail(host_id, prompt, interrupted, on_session):
            job = runner.control.job(host_id)
            (job / "snapshot" / "app.py").write_text("valid partial source\n")
            (job / "snapshot" / "new.py").write_text("retained new source\n")
            account = job / "account"
            account.mkdir()
            (account / "signed.json").write_text(private)
            (job / "snapshot" / ".git").mkdir()
            (job / "snapshot" / ".git" / "private").write_text(private)
            raise RuntimeError(private)

        with patch.object(runner, "cancellable", side_effect=fail), patch.object(
            runner.control, "call", return_value=SimpleNamespace(returncode=1, stderr="No such object")
        ) as stop:
            with self.assertRaises(FencedBuildFailure) as failure:
                runner.build(self.workspace, "task", lambda: False)
        self.assertEqual(stop.call_count, 2)
        self.assertNotIn(private, str(failure.exception))
        self.assertEqual((self.workspace / "app.py").read_text(), "valid partial source\n")
        self.assertEqual((self.workspace / "new.py").read_text(), "retained new source\n")
        self.assertFalse((self.workspace / "account").exists())
        self.assertFalse((self.workspace / ".git" / "private").exists())
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_failed_builder_rejects_unsafe_output_and_preserves_input(self):
        runner = OmnigentRunner(self.config, self.live, client_factory=object)

        async def fail(host_id, prompt, interrupted, on_session):
            snapshot = runner.control.job(host_id) / "snapshot"
            (snapshot / "app.py").write_text("discard\n")
            (snapshot / "unsafe").symlink_to(self.workspace / "app.py")
            raise RuntimeError("sensitive failure detail")

        with patch.object(runner, "cancellable", side_effect=fail), patch.object(
            runner.control, "call", return_value=SimpleNamespace(returncode=1, stderr="No such object")
        ):
            with self.assertRaises(RuntimeError) as failure:
                runner.build(self.workspace, "task", lambda: False)
        self.assertNotIsInstance(failure.exception, FencedBuildFailure)
        self.assertNotIn("sensitive failure detail", str(failure.exception))
        self.assertEqual((self.workspace / "app.py").read_text(), "base\n")
        self.assertFalse((self.workspace / "unsafe").exists())
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_failed_builder_without_confirmed_fence_keeps_the_workspace_quarantined(self):
        runner = OmnigentRunner(self.config, self.live, client_factory=object)

        async def fail(host_id, prompt, interrupted, on_session):
            (runner.control.job(host_id) / "snapshot" / "app.py").write_text("partial source\n")
            raise RuntimeError("transport failed")

        with patch.object(runner, "cancellable", side_effect=fail), patch.object(
            runner.control, "call", side_effect=RuntimeError("Docker could not confirm the worker stopped")
        ):
            with self.assertRaises(WorkerFenceError):
                runner.build(self.workspace, "task", lambda: False)
        self.assertEqual((self.workspace / "app.py").read_text(), "base\n")
        quarantined = next(self.spool.iterdir())
        self.assertEqual(runner.control.state(quarantined)["state"], "revoked")
        self.assertEqual((quarantined / "snapshot" / "app.py").read_text(), "partial source\n")

    def test_cancel_fences_without_importing_changes(self):
        runner = OmnigentRunner(self.config, self.live, client_factory=object)

        async def cancel(host_id, prompt, interrupted, on_session):
            job = runner.control.job(host_id)
            (job / "snapshot" / "app.py").write_text("discard\n")
            raise Interrupted()

        absent = SimpleNamespace(returncode=1, stderr="No such object")
        with patch.object(runner, "cancellable", side_effect=cancel):
            with patch.object(runner.control, "call", return_value=absent):
                with self.assertRaises(Interrupted):
                    runner.build(self.workspace, "task", lambda: False)
            with patch.object(runner.control, "call", side_effect=RuntimeError("timeout")):
                with self.assertRaises(WorkerFenceError):
                    runner.build(self.workspace, "task", lambda: False)

        self.assertEqual((self.workspace / "app.py").read_text(), "base\n")
        quarantined = next(self.spool.iterdir())
        self.assertEqual((quarantined / "snapshot" / "app.py").read_text(), "discard\n")
        with patch.object(runner.control, "call", return_value=absent):
            runner.clean_orphans()
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_explicit_takeover_returns_only_the_fenced_workspace(self):
        runner = OmnigentRunner(self.config, self.live, client_factory=object)

        async def cancel(host_id, prompt, interrupted, on_session):
            job = runner.control.job(host_id)
            (job / "snapshot" / "app.py").write_text("partial takeover edit\n")
            raise Interrupted()

        with patch.object(runner, "cancellable", side_effect=cancel), patch.object(
            runner.control, "call", return_value=SimpleNamespace(returncode=1, stderr="No such object")
        ):
            with self.assertRaises(Interrupted):
                runner.build(self.workspace, "task", lambda: False, capture_interrupted=lambda: True)
        self.assertEqual((self.workspace / "app.py").read_text(), "partial takeover edit\n")
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_attach_rechecks_native_link(self):
        calls = []
        pr = "https://github.com/org/project/pull/98"

        def http(request):
            calls.append((request.method, request.url.path))
            if request.method == "POST":
                self.assertEqual(json.loads(request.content), {"url": pr, "action": "attach"})
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"data": [{"url": pr}]})

        runner = OmnigentRunner(self.config, self.live, client_factory=object,
                                review_transport=httpx.MockTransport(http))
        with self.assertRaisesRegex(ValueError, "configured repository"):
            runner.attach_pr("https://github.com/different/project/pull/98")
        receipt = runner.attach_pr(pr)
        self.assertEqual(receipt["review_session_id"], "conv_review")
        self.assertEqual(receipt["review_session_url"], "https://omnigent.example/c/conv_review")
        self.assertEqual(calls, [("POST", "/v1/sessions/conv_review/resources/github/prs"),
                                 ("GET", "/v1/sessions/conv_review/pull-requests")])


class DockerFenceSmoke(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("FACTORY_OMNIGENT_DOCKER_IMAGE"), "set an installed Python image")
    def test_real_docker_worker_stops_before_candidate_is_copied(self):
        image = os.environ["FACTORY_OMNIGENT_DOCKER_IMAGE"]
        socket_path = os.environ.get("FACTORY_OMNIGENT_DOCKER_SOCKET")
        docker = ["docker"]
        if socket_path:
            docker += ["--host", socket_path]
        worker_user = fixture_container_user(socket_path)
        with tempfile.TemporaryDirectory() as root:
            control = WorkerControl(Path(root), docker)
            host_id = uuid.uuid4().hex
            job = control.create(host_id, expires=time.time() + 30)
            (job / "snapshot").mkdir()
            try:
                control.launch(host_id, [
                    "--pull", "never", "--network", "none", "--cap-drop", "ALL", "--read-only",
                    "--user", worker_user, image, "python", "-c",
                    "from pathlib import Path; import time; Path('/workspace/receipt').write_text('written'); time.sleep(60)",
                ], {})
                for _ in range(80):
                    if (job / "snapshot" / "receipt").exists():
                        break
                    time.sleep(0.1)
                self.assertTrue((job / "snapshot" / "receipt").exists())
            finally:
                control.fence(host_id)
            self.assertFalse((job / "snapshot").exists())
            self.assertEqual((job / "sealed" / "receipt").read_text(), "written")
            self.assertFalse(control._remove(host_id))


if __name__ == "__main__":
    unittest.main()
