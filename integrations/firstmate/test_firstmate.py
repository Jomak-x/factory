"""Exercise the agent policy and staging adapter with no provider calls."""

import asyncio
import hashlib
import json
import os
import socket
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import httpx
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from factory.app import make_app
from omnigent.inner.codex_executor import populate_codex_skills_from_bundle
from omnigent.policies.function import FunctionPolicy
from omnigent.policies.types import EvaluationContext, Phase, PolicyAction
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server.routes._sessions import orchestration
from omnigent.spec import load
from omnigent_factory_extension.firstmate_ledger import MAX_EVENTS, MAX_TAIL_BYTES, read_fleet_activity
from omnigent_factory_extension.firstmate_policy import AUTO_REQUESTED, check_firstmate_scope

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "integrations/firstmate/agent"
SKILL_NAME = "diagnostic-reasoning"
SKILL_SHA256 = "74083d93a321efe5ab2675b44b6b85b7956f695c6204ac7000f9aaae4ed609de"
LICENSE_SHA256 = "945016bd37e1ba7211622ef60ee1d23ab727896ba7710edd21e8fbe983863969"
CHAT = "0123456789abcdef0123456789abcdef"
OTHER_CHAT = "0123456789abcdef0123456789abcdea"
TOKEN = "firstmate-fixture-stage-token"
PASSWORD = "firstmate-fixture-owner-password"
TOOL = "stage_firstmate_plan"
FLEET_TOOL = "firstmate_fleet_status"
PROPOSAL = {
    "title": "Improve the totals report",
    "goal": "Keep invoice totals accurate.",
    "tasks": [{"key": "totals", "title": "Fix totals", "description": "Run the totals test."}],
}
FOLLOW_ON = {
    "key": "tags", "title": "Compare order tags consistently", "description": "Run the tag test.",
    "depends": ["totals"],
}


def ledger_record(event, task="fix-login", written_at=1790132857, **fields):
    return json.dumps({"v": 1, "ts": written_at, "event": event, "task": task, **fields}).encode() + b"\n"


def private_export(directory, contents):
    path = Path(directory) / "fleet-ledger.jsonl"
    path.write_bytes(contents)
    path.chmod(0o600)
    return path


class FirstmateLedgerTest(unittest.TestCase):
    def test_returns_recent_documented_events_without_worker_text_or_urls(self):
        reported = ledger_record("task.status", state="working", text="private raw status", key="decision")
        with TemporaryDirectory() as directory:
            path = private_export(directory, b"".join([
                reported,
                ledger_record("task.dispatched", kind="ship", project="webapp"),
                reported,
                ledger_record("task.status", state=None),
                ledger_record("task.pr_ready", written_at=1790133410, pr="https://github.com/fixture/private/pull/7"),
                ledger_record("task.unrecognized"),
                ledger_record("task.status", task="../invalid", state="done"),
                ledger_record("task.status", task="legacy", v=2, state="done"),
                b'{"v":1,"ts":',
            ]))
            receipt = read_fleet_activity(str(path))

        self.assertEqual(receipt.status, "available")
        self.assertTrue(receipt.incomplete_tail)
        self.assertFalse(receipt.truncated)
        self.assertEqual([event.event for event in receipt.events], [
            "task.pr_ready", "task.status", "task.status", "task.dispatched",
        ])
        self.assertEqual([event.state for event in receipt.events[1:3]], ["unknown", "working"])
        self.assertEqual(receipt.events[-1].kind, "ship")
        result = receipt.model_dump_json()
        self.assertNotIn("private raw status", result)
        self.assertNotIn("https://", result)
        self.assertNotIn("legacy", result)

    def test_reports_byte_and_event_limits_and_handles_an_unfinished_tail(self):
        with TemporaryDirectory() as directory:
            records = b"".join(ledger_record("task.dispatched", task=f"task-{index}", kind="scout")
                               for index in range(MAX_EVENTS + 1))
            path = private_export(directory, records)
            receipt = read_fleet_activity(str(path))
            self.assertTrue(receipt.truncated)
            self.assertEqual(len(receipt.events), MAX_EVENTS)
            self.assertEqual(receipt.events[0].task, f"task-{MAX_EVENTS}")
            path.write_bytes(ledger_record("task.status", task="older", state="done")
                             + b"x" * MAX_TAIL_BYTES + b"\n" + ledger_record("task.cleaned_up"))
            receipt = read_fleet_activity(str(path))
            self.assertTrue(receipt.truncated)
            self.assertEqual([event.task for event in receipt.events], ["fix-login"])
            path.write_bytes(b"x" * (MAX_TAIL_BYTES + 1))
            receipt = read_fleet_activity(str(path))
            self.assertTrue(receipt.incomplete_tail)
            self.assertTrue(receipt.truncated)
            self.assertFalse(receipt.events)

    def test_preserves_unconfigured_and_unavailable_states(self):
        self.assertEqual(read_fleet_activity("").status, "not_configured")
        self.assertEqual(read_fleet_activity("relative/ledger").status, "unavailable")
        with TemporaryDirectory() as directory:
            path = private_export(directory, ledger_record("task.cleaned_up"))
            link = path.with_name("ledger-link")
            link.symlink_to(path)
            self.assertEqual(read_fleet_activity(str(link)).status, "unavailable")
            path.chmod(0o644)
            self.assertEqual(read_fleet_activity(str(path)).status, "unavailable")


class FirstmateBundleTest(unittest.TestCase):
    def test_wrapped_codex_loads_only_the_pinned_planning_skill(self):
        spec = load(BUNDLE, expand_env=False)
        [skill] = spec.skills
        self.assertEqual(skill.name, SKILL_NAME)
        self.assertFalse(skill.user_invocable)
        self.assertEqual(spec.skills_filter, [SKILL_NAME])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            host_home = root / "host"
            codex_home = root / "session"
            for name in (SKILL_NAME, "unrelated-skill"):
                host_skill = host_home / ".codex" / "skills" / name
                host_skill.mkdir(parents=True)
                (host_skill / "SKILL.md").write_text("Host fixture skill\n")
            with patch.dict(os.environ, {"HOME": str(host_home)}):
                populate_codex_skills_from_bundle(codex_home, BUNDLE, spec.skills_filter, copy_skills=True)
            [installed] = (codex_home / "skills").iterdir()
            self.assertEqual(installed.name, SKILL_NAME)
            self.assertEqual(hashlib.sha256((installed / "SKILL.md").read_bytes()).hexdigest(), SKILL_SHA256)
            self.assertEqual(hashlib.sha256((installed / "LICENSE").read_bytes()).hexdigest(), LICENSE_SHA256)


class FirstmatePolicyTest(unittest.IsolatedAsyncioTestCase):
    async def test_tool_proxy_enforces_the_planning_profile_before_dispatch(self):
        spec = load(BUNDLE, expand_env=False)
        policy = FunctionPolicy(spec.guardrails.policies[0], check_firstmate_scope)
        store = Mock()

        async def evaluate(session_id, _spec, _store, _conversation, context):
            engine = PolicyEngine(
                policies=[policy], label_defs={}, ask_timeout=60,
                conversation_id=session_id, initial_labels={}, conversation_store=store,
            )
            return engine, await engine.evaluate(context)

        with (
            patch.dict(os.environ, {"FACTORY_FIRSTMATE_SOURCE_SESSION": CHAT}),
            patch.object(orchestration, "_load_agent_spec_for_session", return_value=spec),
            patch.object(orchestration, "_evaluate_policy_with_fresh_engine", side_effect=evaluate),
        ):
            for session_id, name, arguments, allowed in (
                (CHAT, "sys_session_rename", {"title": "Fixture"}, False),
                (CHAT, "sys_space_create", {"name": "Fixture"}, False),
                (CHAT, "sys_cancel_task", {}, False),
                (CHAT, "unrelated__search", {}, False),
                (CHAT, "load_skill", {"name": "unrelated-skill"}, False),
                (CHAT, "load_skill", {}, False),
                (OTHER_CHAT, "load_skill", {"name": SKILL_NAME}, True),
                (CHAT, TOOL, {"proposal": PROPOSAL}, True),
                (CHAT, f"factory__{TOOL}", {"proposal": PROPOSAL}, True),
                (CHAT, FLEET_TOOL, {}, True),
                (CHAT, f"factory__{FLEET_TOOL}", {}, True),
                (OTHER_CHAT, f"factory__{TOOL}", {"proposal": PROPOSAL}, False),
                (OTHER_CHAT, f"factory__{FLEET_TOOL}", {}, False),
            ):
                with self.subTest(session_id=session_id, name=name, arguments=arguments):
                    execute = AsyncMock(return_value={"result": {"content": []}})
                    response = await orchestration._handle_mcp_tools_call(
                        1, session_id, {"name": name, "arguments": arguments},
                        store, Mock(), None, execute_tool=execute,
                    )
                    payload = json.loads(response.body)
                    if allowed:
                        self.assertIn("result", payload)
                        execute.assert_awaited_once_with(arguments)
                    else:
                        execute.assert_not_awaited()
                        self.assertIn("Denied by policy", payload["error"]["message"])

    async def test_user_can_stage_one_auto_plan_only_in_bound_chat(self):
        with patch.dict(os.environ, {"FACTORY_FIRSTMATE_SOURCE_SESSION": CHAT}):
            spec = load(BUNDLE, expand_env=False)
            self.assertEqual(spec.executor.config["harness"], "codex")
            self.assertTrue(spec.executor.config["disable_native_tools"])
            self.assertEqual(spec.executor.auth.name, "factory-codex-subscription")
            self.assertIsNone(spec.os_env)
            self.assertFalse(spec.spawn)
            self.assertEqual(set(spec.mcp_servers[0].tools), {TOOL, FLEET_TOOL})
            policy = FunctionPolicy(spec.guardrails.policies[0], check_firstmate_scope)

            def engine(chat_id, store):
                return PolicyEngine(
                    policies=[policy], label_defs={}, ask_timeout=60,
                    conversation_id=chat_id, initial_labels={}, conversation_store=store,
                )

            store = Mock()
            bound = engine(CHAT, store)
            wrong_chat = engine(OTHER_CHAT, Mock())
            auto = EvaluationContext(
                phase=Phase.TOOL_CALL, tool_name=f"factory__{TOOL}",
                content={"name": f"factory__{TOOL}", "arguments": {
                    "proposal": {**PROPOSAL, "auto_flag": "/auto"},
                }},
            )
            fleet = EvaluationContext(
                phase=Phase.TOOL_CALL, tool_name=f"factory__{FLEET_TOOL}",
                content={"name": f"factory__{FLEET_TOOL}", "arguments": {}},
            )
            self.assertEqual((await wrong_chat.evaluate(fleet)).action, PolicyAction.DENY)
            self.assertEqual((await bound.evaluate(auto)).action, PolicyAction.DENY)
            await wrong_chat.evaluate(EvaluationContext(Phase.REQUEST, "/auto Fix totals"))
            self.assertEqual((await wrong_chat.evaluate(auto)).action, PolicyAction.DENY)
            await bound.evaluate(EvaluationContext(
                Phase.REQUEST, {"user_content": "Discuss /auto with me", "attachments": []},
            ))
            self.assertEqual((await bound.evaluate(auto)).action, PolicyAction.DENY)

            await bound.evaluate(EvaluationContext(Phase.REQUEST, "/auto Fix totals"))
            store.set_session_state.assert_called_with(CHAT, {AUTO_REQUESTED: True})
            self.assertEqual((await bound.evaluate(fleet)).action, PolicyAction.ALLOW)
            self.assertEqual((await bound.evaluate(auto)).action, PolicyAction.ALLOW)
            store.set_session_state.assert_called_with(CHAT, {})
            self.assertEqual((await bound.evaluate(auto)).action, PolicyAction.DENY)


class FirstmateMcpTest(unittest.IsolatedAsyncioTestCase):
    async def test_bound_proposals_remain_inactive_until_owner_sends_exact_revision(self):
        with TemporaryDirectory() as directory, socket.socket() as listener, patch.dict(os.environ, {
            "FACTORY_USER": "factory", "FACTORY_PASSWORD": PASSWORD, "FACTORY_STAGE_TOKEN": TOKEN,
        }):
            listener.bind(("127.0.0.1", 0))
            origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            ledger = private_export(directory, ledger_record("task.status", state="working", text="private content"))
            app = make_app(root=directory, config={}, worker=False)
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        self.assertFalse(serving.done())
                        await asyncio.sleep(0.025)
                await self.check_adapter(origin, app.state.service, ledger)
            finally:
                server.should_exit = True
                await asyncio.wait_for(serving, 10)

    async def check_adapter(self, origin, controller, ledger):
        stage_params = StdioServerParameters(
            command=sys.executable, args=["-m", "omnigent_factory_extension.firstmate_mcp"],
            env={
                "PYTHONPATH": str(ROOT / "integrations/omnigent/src"), "NO_PROXY": "127.0.0.1",
                "FACTORY_URL": origin, "FACTORY_STAGE_TOKEN": TOKEN, "FACTORY_FIRSTMATE_SOURCE_SESSION": CHAT,
                "FACTORY_FIRSTMATE_LEDGER": str(ledger),
            },
        )
        async with stdio_client(stage_params) as (rx, tx), ClientSession(rx, tx) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            self.assertEqual(set(tools), {TOOL, FLEET_TOOL})
            self.assertTrue(tools[FLEET_TOOL].annotations.readOnlyHint)
            activity = await session.call_tool(FLEET_TOOL)
            self.assertFalse(activity.isError, activity.content)
            self.assertEqual(activity.structuredContent["events"][0]["state"], "working")
            self.assertNotIn("private content", activity.model_dump_json())
            for proposal in (
                {**PROPOSAL, "source_session": OTHER_CHAT},
                {**PROPOSAL, "mode": "auto"},
                {**PROPOSAL, "auto_flag": "yes"},
                {**PROPOSAL, "goal": "Install and run NO-MISTAKES first"},
                {**PROPOSAL, "tasks": PROPOSAL["tasks"] * 7},
            ):
                rejected = await session.call_tool(TOOL, {"proposal": proposal})
                self.assertTrue(rejected.isError, rejected.content)

            plan = await session.call_tool(TOOL, {"proposal": PROPOSAL})
            self.assertFalse(plan.isError, plan.content)
            self.assertEqual(plan.structuredContent["mode"], "plan")
            auto = await session.call_tool(TOOL, {"proposal": {
                **PROPOSAL, "tasks": [*PROPOSAL["tasks"], FOLLOW_ON], "auto_flag": "/auto",
            }})
            self.assertFalse(auto.isError, auto.content)
            self.assertEqual(auto.structuredContent["mode"], "auto")

        chat_api = f"/api/factory-chat/{CHAT}"
        send = {
            "action": "send", "project_id": auto.structuredContent["id"],
            "revision": auto.structuredContent["revision"],
        }
        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            unprivileged = await client.post(chat_api, json=send, headers={"Authorization": f"Bearer {TOKEN}"})
            self.assertEqual(unprivileged.status_code, 401)

        async with httpx.AsyncClient(base_url=origin, auth=("factory", PASSWORD), trust_env=False) as client:
            pending = (await client.post(chat_api, json={"action": "state"})).json()["projects"]
            self.assertEqual({project["mode"] for project in pending}, {"plan", "auto"})
            self.assertTrue(all(project["status"] == "planning" for project in pending))
            self.assertTrue(all(task["run"] is None for project in pending for task in project["tasks"]))
            self.assertTrue(all(project["source_session"] == CHAT for project in pending))
            self.assertTrue(all(project.get("chat_snapshot") for project in pending))

            wrong_chat = await client.post(f"/api/factory-chat/{OTHER_CHAT}", json=send)
            self.assertEqual(wrong_chat.status_code, 404)
            stale = await client.post(chat_api, json={**send, "revision": send["revision"] + 1})
            self.assertEqual(stale.status_code, 409)
            sent = await client.post(chat_api, json=send)
            self.assertEqual(sent.status_code, 200, sent.text)
            approved = next(project for project in sent.json()["projects"] if project["id"] == send["project_id"])
            self.assertEqual(approved["mode"], "auto")
            self.assertEqual(approved["approved_revision"], send["revision"])
            self.assertEqual(approved["max_tasks"], 6)
            self.assertEqual(approved["max_minutes"], 30)
            self.assertEqual(approved["tasks"][0]["run"]["state"], "queued")

            def run_fixture():
                for _ in range(100):
                    if not controller.step():
                        return
                self.fail("Bounded Auto fixture did not settle")

            await asyncio.to_thread(run_fixture)
            projects = (await client.post(chat_api, json={"action": "state"})).json()["projects"]
            completed = next(project for project in projects if project["id"] == send["project_id"])
            parent, child = [task["run"] for task in completed["tasks"]]
            self.assertEqual((parent["state"], child["state"]), ("draft", "draft"))
            self.assertEqual(child["base_sha"], parent["candidate_sha"])
            for run in (parent, child):
                self.assertEqual(run["pr"]["commit"], run["candidate_sha"])
                self.assertTrue(any(event["kind"] == "verification" for event in run["events"]))
