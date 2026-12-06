"""Trusted ACP adapter for one approved prompt and its separate Codex executor."""

import asyncio
from contextlib import nullcontext, suppress
from dataclasses import dataclass
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
from threading import Event
import time
from uuid import uuid4

from acp import run_agent
from acp.exceptions import RequestError
from acp.schema import (
    AgentCapabilities, AgentMessageChunk, ConfigOptionUpdate, Implementation, InitializeResponse,
    NewSessionResponse, PromptResponse, SessionConfigOptionSelect, SessionConfigSelectOption,
    TextContentBlock, ToolCallProgress, ToolCallStart, Usage,
)
from .codex_credentials import (
    CODEX_BINARY, CREDENTIALS_DIRECTORY, FILE_STORE_CONFIG, CodexCredentialsBusy,
    CodexCredentialsUnavailable, codex_process_env, codex_turn_lease, validate_egress_proxy,
)
from .codex_continuity import record_context, validate_context
from .codex_split_appserver import (
    CodexAccountExpectation, CodexAccountPreflightFailed, CodexAppServerDeadline, CodexCancelled, CodexProtocolError,
    CodexSplitAppServer, CodexToolEventLimit, CodexTurnFailed,
)
from .codex_split_pause import (
    TURN_DEADLINE_MESSAGE, record_account_pause, record_public_search, record_turn_deadline, record_worker_activity,
)
from .worker_control import JOB_DEADLINE_FILE, validate_split_subscription


CONTROL = Path("/run/factory-account")
WORKSPACE = "/workspace"
# Leave six seconds for AppServer shutdown and two for reporting the result.
CLEANUP_SECONDS = 8
TOOL_LABELS = {"commandExecution": ("Run command in worker", "execute"),
               "fileChange": ("Apply patch in worker", "edit"),
               "webSearch": ("Search public sources", "other"),
               "collabAgentToolCall": ("Coordinate a Codex subagent", "other"),
               "subAgentActivity": ("Codex subagent activity", "other")}
SUBAGENT_LABELS = {"spawnAgent": "Start Codex subagent", "sendInput": "Send work to Codex subagent",
                   "resumeAgent": "Resume Codex subagent", "wait": "Wait for Codex subagents",
                   "closeAgent": "Close Codex subagent", "sendMessage": "Message Codex subagent",
                   "followupTask": "Assign follow-up to Codex subagent", "interruptAgent": "Interrupt Codex subagent",
                   "listAgents": "List Codex subagents"}
SUBAGENT_ACTIVITY_LABELS = {"started": "Started Codex subagent", "interacted": "Messaged Codex subagent",
                            "interrupted": "Interrupted Codex subagent", "completed": "Completed Codex subagent"}
COMMAND_LABELS = {"read": "Read repository file", "listFiles": "List repository files", "search": "Search repository"}


def _valid_expiry(value):
    return type(value) in (int, float) and 0 < value < math.inf


def _read_job_deadline(directory, job_id):
    try:
        descriptor = os.open(directory / JOB_DEADLINE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as receipt:
            info = os.fstat(receipt.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or not 0 < info.st_size <= 256):
                raise ValueError("Invalid Codex job deadline")
            data = json.loads(receipt.read(256))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise ValueError("Invalid Codex job deadline") from None
    if (not isinstance(data, dict) or data.keys() != {"job_id", "expires"}
            or data["job_id"] != job_id or not _valid_expiry(data["expires"])):
        raise ValueError("Invalid Codex job deadline")
    return data["expires"]


@dataclass(frozen=True)
class Binding:
    job_id: str
    prompt_sha256: str
    timeout_seconds: int
    egress_proxy: str | None
    account: CodexAccountExpectation | None = None
    no_delegation: bool = False
    continuity: bool = False
    context: dict | None = None
    expires: float | None = None

    @classmethod
    def load(cls, directory=CONTROL):
        path = directory / "factory-job.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
            raise ValueError("No trusted Codex job binding is available")
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or set(data) - {
            "job_id", "prompt_sha256", "timeout_seconds", "egress_proxy", "subscription", "no_delegation",
            "continuity", "context", "expires",
        }:
            raise ValueError("Invalid Codex job binding")
        job_id, digest = data.get("job_id"), data.get("prompt_sha256")
        timeout = data.get("timeout_seconds", 180)
        expires = data.get("expires")
        proxy = data.get("egress_proxy")
        no_delegation = data.get("no_delegation", False)
        continuity = data.get("continuity", False)
        context = validate_context(data["context"]) if "context" in data else None
        if (not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{32}", job_id)
                or (directory / "job-id").read_text() != f"{job_id}\n"
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or type(timeout) is not int or not 10 <= timeout <= 1800
                or (expires is not None and not _valid_expiry(expires))
                or type(no_delegation) is not bool or type(continuity) is not bool
                or (continuity and no_delegation) or (context is not None and not continuity)):
            raise ValueError("Invalid Codex job binding")
        if proxy is not None:
            validate_egress_proxy(proxy)
        account = None
        if "subscription" in data:
            subscription = data["subscription"]
            validate_split_subscription(subscription)
            if not proxy:
                raise ValueError("A Codex subscription job requires approved account routing")
            account = CodexAccountExpectation(**subscription)
        deadline = _read_job_deadline(directory, job_id)
        if deadline is not None:
            if expires is not None and deadline != expires:
                raise ValueError("Invalid Codex job deadline")
            expires = deadline
        return cls(job_id, digest, timeout, proxy, account, no_delegation, continuity, context, expires)

    def start_app_server(self, *, credential_lease=None):
        # Codex reads a per-job config from its supported application-home setting.
        # Start from an explicit environment. The Omnigent host token belongs to the
        # control runner and must never reach the app-server or its tool messages.
        if (self.account is not None) != (credential_lease is not None):
            raise CodexCredentialsUnavailable()
        # Keep the selected model's native backend. The pinned CLI maps the
        # sibling cap to both backends and applies the depth limit only to V1.
        command = [CODEX_BINARY]
        if self.no_delegation:
            command.extend(("-c", "agents.enabled=false"))
        else:
            command.extend(("-c", "agents.enabled=true", "-c", "agents.max_concurrent_threads_per_session=5",
                            "-c", "agents.max_depth=1"))
        lease_descriptors = ()
        if credential_lease is not None:
            command.extend(("-c", FILE_STORE_CONFIG))
            lease_descriptors = (credential_lease.descriptor,)
        return subprocess.Popen(
            [*command, "app-server", "--listen", "stdio://"], cwd=WORKSPACE,
            env=codex_process_env(CONTROL / "codex", egress_proxy=self.egress_proxy,
                                  refreshless=credential_lease is not None and credential_lease.snapshot is not None),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
            pass_fds=lease_descriptors, umask=0o077,
        )


class FactoryCodexAgent:
    """One ACP session, one server-approved prompt, and no reverse ACP requests."""

    def __init__(self, binding, *, client_factory=CodexSplitAppServer, start_process=None):
        self.binding = binding
        self.client_factory = client_factory
        self.start_process = start_process or binding.start_app_server
        self.connection = None
        self.session_id = None
        self.consumed = False
        self.cancelled = Event()
        self.started_tools = set()

    def on_connect(self, connection):
        self.connection = connection

    async def initialize(self, protocol_version, **_):
        if protocol_version != 1:
            raise RequestError.invalid_params()
        return InitializeResponse(
            protocol_version=1,
            agent_info=Implementation(name="factory-codex-split", version="1.0.0"),
            agent_capabilities=AgentCapabilities(load_session=False),
            auth_methods=[],
        )

    async def new_session(self, cwd, additional_directories=None, mcp_servers=None,
                          system_prompt=None, config_options=None, **_):
        if (self.session_id or cwd != WORKSPACE or additional_directories
                or mcp_servers or system_prompt is not None or config_options):
            raise RequestError.invalid_params()
        self.session_id = uuid4().hex
        return NewSessionResponse(session_id=self.session_id)

    async def cancel(self, session_id, **_):
        if session_id == self.session_id:
            self.cancelled.set()

    async def close_session(self, session_id, **_):
        await self.cancel(session_id)

    async def _tool_update(self, event):
        title, kind = TOOL_LABELS.get(event.kind, ("Worker tool", "other"))
        if event.kind == "collabAgentToolCall":
            title = SUBAGENT_LABELS.get(event.action, title)
        elif event.kind == "subAgentActivity":
            title = SUBAGENT_ACTIVITY_LABELS.get(event.action, title)
            title = " · ".join(filter(None, (title, event.agent_name, event.agent_model)))
        elif event.kind == "commandExecution" and event.action:
            title = COMMAND_LABELS.get(event.action, title)
            if event.path:
                title += f" · {event.path}"
        if event.item_id not in self.started_tools:
            self.started_tools.add(event.item_id)
            await self.connection.session_update(self.session_id, ToolCallStart(
                session_update="tool_call", tool_call_id=event.item_id, title=title,
                kind=kind, status="in_progress",
            ))
        if event.event == "completed":
            complete = event.status == "completed" or (event.kind == "webSearch" and event.status is None)
            status = "completed" if complete else "failed"
            await self.connection.session_update(self.session_id, ToolCallProgress(
                session_update="tool_call_update", tool_call_id=event.item_id, status=status,
            ))

    def _run(self, text, on_event):
        if self.cancelled.is_set():
            raise CodexCancelled("The Factory job was canceled")
        lease_scope = (codex_turn_lease(CREDENTIALS_DIRECTORY, lifetime=2 * self.binding.timeout_seconds)
                       if self.binding.account else nullcontext())
        try:
            with lease_scope as lease:
                if lease is None:
                    process = self.start_process()
                else:
                    lease.link_into(CONTROL / "codex")
                    process = self.start_process(credential_lease=lease)
                try:
                    with self.client_factory(
                        process, f"factory-{self.binding.job_id}", cancelled=self.cancelled.is_set,
                        timeout=self.binding.timeout_seconds, account_expectation=self.binding.account,
                    ) as client:
                        if self.binding.continuity:
                            client.start(persistent=True, context=self.binding.context)
                        else:
                            client.start()
                        activity = {"tool_calls": 0, "commands": 0, "patches": 0,
                                    "subagents_started": 0, "subagents_completed": 0}
                        usage_snapshot = {}
                        active_tools = {}
                        started_agents = set()
                        completed_agents = set()
                        agent_models = {}

                        def report():
                            snapshot = {**activity, **usage_snapshot}
                            if completed_agents and agent_models:
                                snapshot["subagent_models"] = sorted({
                                    agent_models[agent] for agent in completed_agents if agent in agent_models
                                })[:5]
                            if active_tools:
                                snapshot["active_tool"] = next(reversed(active_tools.values()))
                            try:
                                record_worker_activity(CONTROL, self.binding.job_id, snapshot)
                            except OSError:
                                pass

                        def usage_update(usage):
                            nonlocal usage_snapshot
                            usage_snapshot = usage
                            report()

                        def tool_update(event):
                            if event.event == "started":
                                active_tools[event.item_id] = event.kind
                            else:
                                active_tools.pop(event.item_id, None)
                                if event.kind != "subAgentActivity":
                                    activity["tool_calls"] += 1
                                if event.kind == "commandExecution":
                                    activity["commands"] += 1
                                elif event.kind == "fileChange":
                                    activity["patches"] += 1
                                started_agents.update(event.started_agents)
                                activity["subagents_started"] = len(started_agents)
                                completed_agents.update(agent for agent in event.completed_agents if agent in started_agents)
                                activity["subagents_completed"] = len(completed_agents)
                                if event.agent_model:
                                    agent_models.update({agent: event.agent_model for agent in event.agents
                                                         if agent in started_agents})
                            report()
                            on_event(event)

                        remaining = None
                        if self.binding.expires is not None:
                            remaining = self.binding.expires - time.time() - CLEANUP_SECONDS
                            if remaining <= 0:
                                raise TimeoutError("The Factory job time budget elapsed during setup")
                        try:
                            result = client.turn(text, on_event=tool_update, on_usage=usage_update, timeout=remaining)
                        except CodexAppServerDeadline:
                            result = None
                        except CodexTurnFailed as error:
                            if lease is not None and lease.snapshot is not None and error.refresh_refused:
                                raise CodexAccountPreflightFailed("authorization") from None
                            raise
                finally:
                    if process.poll() is None:
                        process.kill()
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            raise CodexProtocolError("The Codex attachment has not stopped") from None
                if result is not None:
                    if lease is not None:
                        lease.require_auth()
                    if self.binding.continuity:
                        record_context(CONTROL, result.thread_id, client.rollout, client.usage_baseline)
                    return result
        except CodexCredentialsUnavailable:
            raise CodexAccountPreflightFailed("authorization") from None
        with suppress(OSError):
            record_turn_deadline(CONTROL, self.binding.job_id)
        raise RequestError(-32010, TURN_DEADLINE_MESSAGE, {"reason": "turn_deadline"}) from None

    async def prompt(self, session_id, prompt, **_):
        if (self.consumed or session_id != self.session_id or len(prompt) != 1
                or not isinstance(prompt[0], TextContentBlock) or not self.connection):
            raise RequestError.invalid_params()
        value = prompt[0].text
        if not hmac.compare_digest(hashlib.sha256(value.encode()).hexdigest(), self.binding.prompt_sha256):
            raise RequestError.invalid_params()
        self.consumed = True
        loop = asyncio.get_running_loop()

        def on_event(event):
            update = asyncio.run_coroutine_threadsafe(self._tool_update(event), loop)
            update.result(timeout=5)

        try:
            result = await asyncio.to_thread(self._run, value, on_event)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        except CodexCredentialsBusy as error:
            record_account_pause(CONTROL, self.binding.job_id, "account_busy")
            raise RequestError(-32010, str(error), {"reason": "account_busy"}) from None
        except CodexAccountPreflightFailed as error:
            record_account_pause(CONTROL, self.binding.job_id, error.code)
            raise RequestError(-32010, str(error), {"reason": error.code}) from None
        except CodexTurnFailed as error:
            if self.binding.account and error.code in {"usageLimitExceeded", "rateLimitExceeded", "unauthorized"}:
                reason = "authorization" if error.code == "unauthorized" else "quota"
                record_account_pause(CONTROL, self.binding.job_id, reason)
            raise RequestError(-32010, "Factory Codex did not complete the turn",
                               {"reason": error.code or "unknown"}) from None
        except CodexToolEventLimit as error:
            raise RequestError(-32010, str(error)) from None
        except (CodexCancelled, CodexProtocolError, TimeoutError, OSError, ValueError):
            raise RequestError(-32010, "The approved Factory Codex turn did not finish") from None
        if self.binding.account and result.public_search_used:
            record_public_search(CONTROL, self.binding.job_id)
        await self.connection.session_update(self.session_id, AgentMessageChunk(
            session_update="agent_message_chunk", content=TextContentBlock(type="text", text=result.text),
        ))
        if result.model is not None:
            await self.connection.session_update(self.session_id, ConfigOptionUpdate(config_options=[
                SessionConfigOptionSelect(id="model", category="model", name="Model", current_value=result.model,
                                          options=[SessionConfigSelectOption(value=result.model, name=result.model)]),
            ]))
        usage = None
        if {"input_tokens", "output_tokens", "total_tokens"} <= result.usage.keys():
            incoming = result.usage["input_tokens"]
            cached = result.usage.get("cached_input_tokens")
            if type(cached) is not int or not 0 <= cached <= incoming:
                cached = None
            # Omnigent's ACP bridge expects ordinary input and cache reads as
            # disjoint buckets. Factory's activity receipt keeps the raw count.
            usage = Usage(input_tokens=incoming - (cached or 0), output_tokens=result.usage["output_tokens"],
                          total_tokens=result.usage["total_tokens"],
                          cached_read_tokens=cached,
                          thought_tokens=result.usage.get("reasoning_output_tokens"))
        return PromptResponse(stop_reason="end_turn", usage=usage)


async def _serve():
    agent = FactoryCodexAgent(Binding.load())
    try:
        await run_agent(agent, stdio_buffer_limit_bytes=512 * 1024)
    finally:
        agent.cancelled.set()


def main():
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
