"""Trusted-side Codex AppServer stdio client for one isolated Factory job.

The launcher owns account configuration, the isolated job, and the worker
fence. This client owns only its already-open AppServer attachment.
"""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from io import TextIOBase
import json
import math
import os
import re
from selectors import DefaultSelector, EVENT_READ, EVENT_WRITE
from subprocess import Popen, TimeoutExpired
import time
from typing import Literal

from .codex_credentials import DISABLED_OAUTH_ENDPOINT

WORKSPACE = "/workspace"
MAX_LINE = 1024 * 1024
MAX_PROMPT = 128 * 1024
MAX_ASSISTANT_TEXT = 128 * 1024
MAX_RETAINED_TOOL_EVENTS = 256
MAX_TOOL_EVENTS_PER_TURN = 4096
MAX_CHILD_TURNS = 256
POLL_SECONDS = 0.1
TERMINATE_SECONDS = 2.0
WORKSPACE_POLICY = {"type": "externalSandbox", "networkAccess": "restricted"}
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
ENVIRONMENT_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
USAGE_FIELDS = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "totalTokens": "total_tokens",
    "cachedInputTokens": "cached_input_tokens",
    "reasoningOutputTokens": "reasoning_output_tokens",
}
TURN_EVENTS = {
    "thread/settings/updated", "thread/environment/disconnected", "thread/tokenUsage/updated",
    "item/started", "item/completed", "turn/started", "turn/completed",
}
TOOL_KINDS = {
    "commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall", "webSearch",
    "imageView", "imageGeneration", "collabAgentToolCall", "subAgentActivity",
}
TOOL_STATUS = {"inProgress", "completed", "failed", "declined", "interrupted"}
ROLLING_RATE_LIMIT = "account/rateLimits/updated"
REACHED_RATE_LIMITS = {
    "rate_limit_reached", "workspace_owner_credits_depleted", "workspace_member_credits_depleted",
    "workspace_owner_usage_limit_reached", "workspace_member_usage_limit_reached",
}
ERROR_CODES = {
    "usageLimitExceeded", "rateLimitExceeded", "unauthorized", "apiKeySpendLimitExceeded",
    "projectSpendLimitExceeded", "organizationSpendLimitExceeded", "contextWindowExceeded",
    "policyCapacityUnavailable", "inferenceHookDenied", "sandboxError", "modelNotFound",
}
ACCOUNT_PLANS = {
    "free", "go", "plus", "pro", "prolite", "promax", "team", "business", "ent26",
    "self_serve_business_prolite", "self_serve_business_usage_based", "enterprise",
    "enterprise_cbp_automation", "enterprise_cbp_usage_based", "edu", "edu_plus", "edu_pro", "sci", "sci_plus",
}


class CodexProtocolError(RuntimeError):
    """The selected AppServer did not confirm this job's expected protocol."""


class CodexDeadlineExceeded(TimeoutError):
    """The local AppServer clock expired."""


class CodexTurnDeadlineExceeded(TimeoutError):
    """The local clock expired after the AppServer accepted the turn."""


class CodexCancelled(RuntimeError):
    """The caller cancelled the job and its AppServer attachment was closed."""


class CodexToolEventLimit(CodexProtocolError):
    """The turn exceeded the volume of tool activity the broker can forward."""

    def __init__(self):
        super().__init__(f"The Factory Codex turn exceeded {MAX_TOOL_EVENTS_PER_TURN} tool activity events")


class CodexAccountPreflightFailed(CodexProtocolError):
    """Subscription authorization or quota requires an operator decision."""

    def __init__(self, code: Literal["authorization", "quota", "quota_unknown"]):
        self.code = code
        messages = {
            "authorization": "Codex could not confirm the approved ChatGPT account",
            "quota": "Codex included usage is at its pause threshold or unavailable",
            "quota_unknown": "Codex could not confirm included usage and its limit",
        }
        super().__init__(messages[code])


class CodexTurnFailed(CodexProtocolError):
    def __init__(self, status, error):
        self.status = status if isinstance(status, str) and status in {"failed", "interrupted"} else "unknown"
        reported = error.get("codexErrorInfo") if isinstance(error, dict) else None
        self.code = reported if isinstance(reported, str) and reported in ERROR_CODES else None
        self.refresh_refused = (
            self.status == "failed" and reported == "other"
            and error.get("message") == f"error sending request for url ({DISABLED_OAUTH_ENDPOINT}/)"
        )
        super().__init__(f"Codex turn did not complete ({self.status})")


@dataclass(frozen=True, repr=False)
class CodexAccountExpectation:
    workspace_id: str
    user_id: str
    pause_at_used_percent: int
    model: str | None = None
    allow_prepaid_credits: bool = False

    def __post_init__(self):
        if not _identifier(self.workspace_id) or not _identifier(self.user_id):
            raise ValueError("Specify the approved ChatGPT workspace and user IDs")
        if type(self.pause_at_used_percent) is not int or not 1 <= self.pause_at_used_percent <= 100:
            raise ValueError("Specify a Codex usage threshold between 1 and 100 percent")
        if type(self.allow_prepaid_credits) is not bool:
            raise ValueError("Specify whether prepaid Codex credit use is approved")


@dataclass(frozen=True)
class CodexToolEvent:
    event: str
    kind: str
    item_id: str
    status: str | None = None
    exit_code: int | None = None
    file_count: int | None = None
    action: str | None = None
    path: str | None = None
    agents: tuple[str, ...] = ()
    completed_agents: tuple[str, ...] = ()
    agent_name: str | None = None
    agent_model: str | None = None

    @property
    def started_agents(self):
        if self.event == "completed" and self.status == "completed" and self.action in ("spawnAgent", "started"):
            return self.agents
        return ()


@dataclass(frozen=True)
class CodexTurnResult:
    thread_id: str
    turn_id: str
    text: str
    usage: dict[str, int]
    tool_events: tuple[CodexToolEvent, ...]
    model: str | None = None
    omitted_tool_events: int = 0
    public_search_used: bool = False


def _identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def _object(value, description):
    if not isinstance(value, dict):
        raise CodexProtocolError(f"Invalid Codex {description}")
    return value


def _tool_event(method, item):
    kind, identity, status = item.get("type"), item.get("id"), item.get("status")
    if not isinstance(kind, str) or kind not in TOOL_KINDS or not _identifier(identity):
        return None
    exit_code = item.get("exitCode")
    changes = item.get("changes")
    action = path = agent_name = agent_model = None
    agents = completed_agents = ()
    if kind == "collabAgentToolCall" and item.get("tool") in (
        "spawnAgent", "sendInput", "resumeAgent", "wait", "closeAgent", "sendMessage",
        "followupTask", "interruptAgent", "listAgents",
    ):
        action = item["tool"]
        if isinstance(receivers := item.get("receiverThreadIds"), list):
            agents = tuple(receiver for receiver in receivers[:5] if _identifier(receiver))
        if isinstance(states := item.get("agentsStates"), dict):
            completed_agents = tuple(thread for thread in agents if isinstance(states.get(thread), dict)
                                     and states[thread].get("status") == "completed")
    elif kind == "subAgentActivity" and item.get("kind") in ("started", "interacted", "interrupted", "completed"):
        action = item["kind"]
        thread = item.get("agentThreadId")
        if _identifier(thread):
            agents = (thread,)
            if action == "completed":
                completed_agents = agents
        if method == "item/completed":
            status = "completed"
        agent_path = item.get("agentPath")
        if isinstance(agent_path, str) and re.fullmatch(r"/root(?:/[A-Za-z0-9_]{1,48}){1,5}", agent_path):
            agent_name = agent_path.rsplit("/", 1)[1].replace("_", " ")
        model = item.get("model")
        if _identifier(model):
            agent_model = model
    elif kind == "commandExecution":
        actions = item.get("commandActions")
        if isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict):
            parsed = actions[0]
            if parsed.get("type") in ("read", "listFiles", "search"):
                action = parsed["type"]
                raw_path = parsed.get("path")
                if isinstance(raw_path, str) and raw_path.startswith(WORKSPACE + "/"):
                    relative = raw_path.removeprefix(WORKSPACE + "/")
                    if re.fullmatch(r"[a-zA-Z0-9_./-]{1,160}", relative) and ".." not in relative.split("/"):
                        path = relative
    return CodexToolEvent(
        method.removeprefix("item/"),
        kind,
        identity,
        status if isinstance(status, str) and status in TOOL_STATUS else None,
        exit_code if kind == "commandExecution" and type(exit_code) is int and -1 <= exit_code <= 255 else None,
        len(changes) if kind == "fileChange" and isinstance(changes, list) else None,
        action,
        path,
        agents,
        completed_agents if method == "item/completed" else (),
        agent_name,
        agent_model,
    )


def _usage_totals(params, bucket="total"):
    envelope = params.get("tokenUsage")
    total = envelope.get(bucket) if isinstance(envelope, dict) else None
    if not isinstance(total, dict):
        return {}
    counts = {
        name: total[key] for key, name in USAGE_FIELDS.items()
        if type(total.get(key)) is int and 0 <= total[key] < 2**53
    }
    incoming, outgoing, combined = (counts.get(key, 0) for key in ("input_tokens", "output_tokens", "total_tokens"))
    # Codex can fill the total with the context limit and clear the usage
    # components when it handles a context-window error.
    if not {"input_tokens", "output_tokens", "total_tokens"} <= counts.keys() or not 0 < incoming + outgoing <= combined:
        return {}
    if counts.get("cached_input_tokens", 0) > incoming:
        counts.pop("cached_input_tokens")
    if counts.get("reasoning_output_tokens", 0) > outgoing:
        counts.pop("reasoning_output_tokens")
    return counts


def _latest_request_usage(params, maximum_tokens):
    envelope = params.get("tokenUsage")
    if not isinstance(envelope, dict):
        return {}
    last = envelope.get("last")
    window = envelope.get("modelContextWindow")
    request = last.get("totalTokens") if isinstance(last, dict) else None
    detail = {}
    if type(window) is int and 0 < window < 2**53:
        detail["context_window"] = window
    if type(request) is int and 0 < request <= maximum_tokens:
        detail["last_request_tokens"] = request
    return detail


def _reported_window_usage(bucket):
    windows = (bucket.get(period) for period in ("primary", "secondary"))
    return [
        window.get("usedPercent") if isinstance(window, dict) else None
        for window in windows if window is not None
    ]


def _reached_rate_limit(bucket):
    reached = bucket.get("rateLimitReachedType")
    return (
        isinstance(reached, str) and reached in REACHED_RATE_LIMITS
    ) or bucket.get("spendControlReached") is True


def _credit_balance(bucket):
    credits = bucket.get("credits") if bucket else None
    if not isinstance(credits, dict) or credits.get("unlimited") is not False:
        return None
    value = credits.get("balance")
    if (type(credits.get("hasCredits")) is not bool or not isinstance(value, str)
            or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,18})?", value)):
        return None
    return value


def _has_prepaid_credits(bucket):
    balance = _credit_balance(bucket)
    return balance is not None and bucket["credits"]["hasCredits"] and float(balance) > 0


def _hard_limit(bucket):
    reached = bucket.get("rateLimitReachedType")
    return bucket.get("spendControlReached") is True or (
        _reached_rate_limit(bucket) and reached != "rate_limit_reached"
    )


def _pause_on_rolling_limit(params, expectation, prepaid_confirmed):
    # This event belongs to the token stream of the job's dedicated thread.
    # It carries neither account identity nor proof that ordinary usage recovered.
    bucket = params.get("rateLimits") if isinstance(params, dict) else None
    if not isinstance(bucket, dict) or bucket.get("limitId") not in (None, "codex"):
        return prepaid_confirmed
    if _hard_limit(bucket):
        raise CodexAccountPreflightFailed("quota")
    if bucket.get("credits") is not None:
        prepaid_confirmed = expectation.allow_prepaid_credits and _has_prepaid_credits(bucket)
    reached = _reached_rate_limit(bucket) or any(
        type(used) is int and used >= expectation.pause_at_used_percent
        for used in _reported_window_usage(bucket)
    )
    if reached and not prepaid_confirmed:
        raise CodexAccountPreflightFailed("quota")
    return prepaid_confirmed


def _codex_limit_bucket(report):
    buckets = report.get("rateLimitsByLimitId")
    bucket = report.get("rateLimits") if buckets is None else (
        buckets.get("codex") if isinstance(buckets, dict) else None
    )
    return bucket if isinstance(bucket, dict) and bucket.get("limitId") in (None, "codex") else None


def _check_included_usage(report, expectation):
    account_id = report.get("accountId")
    if not _identifier(account_id):
        raise CodexAccountPreflightFailed("quota_unknown")
    if account_id != expectation.workspace_id:
        raise CodexAccountPreflightFailed("authorization")
    ordinary = report.get("ordinaryUsageAllowed")
    bucket = _codex_limit_bucket(report)
    if bucket is None:
        if ordinary is False:
            raise CodexAccountPreflightFailed("quota")
        raise CodexAccountPreflightFailed("quota_unknown")
    reached = bucket.get("rateLimitReachedType")
    spend_control = bucket.get("spendControlReached")
    if _hard_limit(bucket):
        raise CodexAccountPreflightFailed("quota")
    if reached not in (None, "rate_limit_reached") or (spend_control is not None and spend_control is not False):
        raise CodexAccountPreflightFailed("quota_unknown")

    used = _reported_window_usage(bucket)
    prepaid = expectation.allow_prepaid_credits and _has_prepaid_credits(bucket)
    if ordinary is False or reached == "rate_limit_reached":
        if prepaid:
            return True
        raise CodexAccountPreflightFailed("quota")
    if ordinary is not True or not used or any(type(value) is not int or value < 0 for value in used):
        raise CodexAccountPreflightFailed("quota_unknown")
    if max(used) >= expectation.pause_at_used_percent and not prepaid:
        raise CodexAccountPreflightFailed("quota")
    return prepaid


def _chatgpt_account_ids(account):
    identity = account.get("account")
    if not isinstance(identity, dict) or identity.get("type") != "chatgpt":
        return None
    route = account.get("workspaceRouting")
    workspace_id = route.get("chatgptAccountId") if isinstance(route, dict) else None
    user_id = account.get("userId")
    return (workspace_id, user_id) if _identifier(workspace_id) and _identifier(user_id) else None


def _account_status(account, expectation):
    identity = account.get("account")
    if "account" in account and identity is None:
        return "signed_out"
    if not isinstance(identity, dict) or not isinstance(identity.get("type"), str):
        return "unknown"
    if identity["type"] != "chatgpt":
        return "unexpected_account"
    identities = _chatgpt_account_ids(account)
    if identities is None:
        return "unknown"
    if identities != (expectation.workspace_id, expectation.user_id):
        return "unexpected_account"
    return "connected"


def account_probe_status(status, *, plan=None, limit_status="unknown", limits=(),
                         ordinary_usage_allowed=None, observed_at=None):
    """Create a status envelope containing only the public account fields."""
    return {
        "status": status, "limit_status": limit_status, "limits": list(limits),
        "ordinary_usage_allowed": ordinary_usage_allowed, "plan": plan, "observed_at": observed_at,
    }


def _bounded_integer(value, minimum, maximum):
    return value if type(value) is int and minimum <= value <= maximum else None


def _public_limits(bucket):
    if bucket is None:
        return []
    limits = []
    for name in ("primary", "secondary"):
        window = bucket.get(name)
        if not isinstance(window, dict):
            continue
        used = _bounded_integer(window.get("usedPercent"), 0, 2**31 - 1)
        if used is None:
            continue
        limits.append({
            "name": name, "used_percent": used,
            "resets_at": _bounded_integer(window.get("resetsAt"), 1, 2**53 - 1),
            "window_minutes": _bounded_integer(window.get("windowDurationMins"), 1, 2**31 - 1),
        })
    return limits


class CodexSplitAppServer:
    """Run sequential turns on an owned, piped AppServer subprocess.

    Use binary stdin/stdout and redirect stderr away from a pipe. A cancellation
    predicate can be checked from a thread. Closing the attachment never serves
    as proof that its launcher has fenced the job's separate executor.
    """

    def __init__(self, process: Popen[bytes], environment_id: str, *,
                 cancelled: Callable[[], bool] = lambda: False, timeout: float = 180,
                 account_expectation: CodexAccountExpectation | None = None):
        if (
            not isinstance(environment_id, str) or not ENVIRONMENT_ID.fullmatch(environment_id)
            or environment_id.casefold() == "local"
        ):
            raise ValueError("Choose one non-local Codex execution environment")
        if (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 0 < timeout <= 3600
        ):
            raise ValueError("Codex timeout must be greater than zero and at most one hour")
        if (
            process.stdin is None or process.stdout is None or process.stderr is not None
            or isinstance(process.stdin, TextIOBase) or isinstance(process.stdout, TextIOBase)
        ):
            raise ValueError("AppServer requires binary stdin/stdout and independently redirected stderr")
        if account_expectation is not None and not isinstance(account_expectation, CodexAccountExpectation):
            raise ValueError("Specify an immutable Codex account expectation")
        self.process = process
        self.environment_id = environment_id
        self.cancelled = cancelled
        self.timeout = timeout
        self._account_expectation = account_expectation
        self._prepaid_confirmed = False
        self._input = process.stdin.fileno()
        self._output = process.stdout.fileno()
        self._response = bytearray()
        self._request_id = 0
        self._closed = False
        self._thread_id = None
        self._thread_model: str | None = None
        self._turn_policy_confirmed = False
        self._previous_usage = dict.fromkeys(USAGE_FIELDS.values(), 0)
        for descriptor in (self._input, self._output):
            os.set_blocking(descriptor, False)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=TERMINATE_SECONDS)
                except TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=TERMINATE_SECONDS)
        except (OSError, TimeoutExpired) as error:
            raise CodexProtocolError("The Codex process did not terminate cleanly") from error
        finally:
            self.process.stdin.close()
            self.process.stdout.close()

    @contextmanager
    def _operation(self):
        if self._closed:
            raise CodexProtocolError("The Codex attachment is closed")
        try:
            yield
        except BaseException as error:
            try:
                self.close()
            except CodexProtocolError as close_error:
                error.add_note(str(close_error))
            raise

    def _remaining(self, deadline):
        if self.cancelled():
            raise CodexCancelled("Codex job cancelled")
        elapsed = deadline - time.monotonic()
        if elapsed <= 0:
            raise CodexDeadlineExceeded("Codex AppServer deadline elapsed")
        return elapsed

    def _wait(self, selector, deadline):
        while not selector.select(min(self._remaining(deadline), POLL_SECONDS)):
            pass
        self._remaining(deadline)

    def _read(self, deadline):
        with DefaultSelector() as selector:
            selector.register(self._output, EVENT_READ)
            while True:
                self._remaining(deadline)
                newline = self._response.find(b"\n")
                if newline >= 0:
                    if newline > MAX_LINE:
                        raise CodexProtocolError("Codex AppServer response exceeded its size limit")
                    line = self._response[:newline]
                    del self._response[:newline + 1]
                    break
                if len(self._response) > MAX_LINE:
                    raise CodexProtocolError("Codex AppServer response exceeded its size limit")
                self._wait(selector, deadline)
                try:
                    chunk = os.read(self._output, 32 * 1024)
                except BlockingIOError:
                    continue
                except OSError as error:
                    raise CodexProtocolError("Could not read the Codex AppServer") from error
                if not chunk:
                    raise CodexProtocolError("Codex AppServer exited before finishing")
                self._response.extend(chunk)
        try:
            message = json.loads(line)
        except (ValueError, RecursionError) as error:
            raise CodexProtocolError("Codex AppServer sent invalid JSON") from error
        message = _object(message, "AppServer message")
        if "method" in message and "id" in message:
            raise CodexProtocolError("A Codex server request requires operator attention")
        if (
            self._thread_id is not None and self._account_expectation is not None
            and message.get("method") == ROLLING_RATE_LIMIT
        ):
            self._prepaid_confirmed = _pause_on_rolling_limit(
                message.get("params"), self._account_expectation, self._prepaid_confirmed,
            )
        return message

    def _write(self, message, deadline):
        data = memoryview(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        if len(data) - 1 > MAX_LINE:
            raise CodexProtocolError("Codex AppServer request exceeded its size limit")
        with DefaultSelector() as selector:
            selector.register(self._input, EVENT_WRITE)
            while data:
                self._wait(selector, deadline)
                try:
                    data = data[os.write(self._input, data):]
                except BlockingIOError:
                    continue
                except OSError as error:
                    raise CodexProtocolError("Could not write to the Codex AppServer") from error

    def _request(self, method, params, deadline, pending=None):
        self._request_id += 1
        self._write({"id": self._request_id, "method": method, "params": params}, deadline)
        while True:
            message = self._read(deadline)
            if "id" not in message:
                method_name = message.get("method")
                if pending is not None and isinstance(method_name, str) and method_name in TURN_EVENTS:
                    if len(pending) >= 16:
                        raise CodexProtocolError("Too many Codex notifications before the turn started")
                    pending.append(message)
                continue
            if type(message["id"]) is not int or message["id"] != self._request_id:
                raise CodexProtocolError("Unexpected Codex AppServer response ID")
            if "error" in message:
                raise CodexProtocolError(f"Codex AppServer rejected {method}")
            return _object(message.get("result"), "AppServer result")

    def _environment(self):
        return {"environmentId": self.environment_id, "cwd": WORKSPACE,
                "runtimeWorkspaceRoots": [WORKSPACE]}

    def _scope(self):
        return {
            "cwd": WORKSPACE, "runtimeWorkspaceRoots": [WORKSPACE],
            "environments": [self._environment()], "approvalPolicy": "never",
        }

    def _confirm_scope(self, settings, policy):
        if (
            settings.get("cwd") != WORKSPACE
            or settings.get("environments") != [self._environment()]
            or policy != WORKSPACE_POLICY
            or settings.get("approvalPolicy") != "never"
        ):
            raise CodexProtocolError("Codex did not confirm the restricted execution environment")

    def _initialize(self, deadline):
        self._request("initialize", {
            "clientInfo": {"name": "factory", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }, deadline)
        self._write({"method": "initialized"}, deadline)

    def _read_account(self, deadline):
        return self._request("account/read", {"refreshToken": False}, deadline)

    def _read_account_limits(self, deadline):
        return self._request("account/rateLimits/read", {
            "excludeResetCreditDetails": True, "supportsLunaReserve": False,
        }, deadline)

    def _verify_model(self, model, deadline):
        cursor = None
        for _ in range(4):
            params = {"limit": 100, "includeHidden": False}
            if cursor:
                params["cursor"] = cursor
            result = self._request("model/list", params, deadline)
            entries = result.get("data")
            if not isinstance(entries, list) or len(entries) > 100:
                break
            if any(isinstance(item, dict) and item.get("hidden") is False and item.get("model") == model
                   for item in entries):
                return
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not 0 < len(cursor) <= 2048:
                break
        raise CodexProtocolError("The approved model is absent from the account's visible Codex catalog")

    def _verify_account(self, expectation, deadline):
        try:
            account = self._read_account(deadline)
        except (CodexProtocolError, TimeoutError):
            raise CodexAccountPreflightFailed("authorization") from None
        if _account_status(account, expectation) != "connected":
            raise CodexAccountPreflightFailed("authorization")
        try:
            report = self._read_account_limits(deadline)
        except (CodexProtocolError, TimeoutError):
            raise CodexAccountPreflightFailed("quota_unknown") from None
        self._prepaid_confirmed = _check_included_usage(report, expectation)

    def probe_account(self):
        """Observe the pinned account and included quota without creating a thread."""
        expectation = self._account_expectation
        if expectation is None or self._thread_id is not None:
            raise CodexProtocolError("Use a dedicated attachment with an approved Codex account")
        with self._operation():
            deadline = time.monotonic() + self.timeout
            self._initialize(deadline)
            account = self._read_account(deadline)
            status = _account_status(account, expectation)
            observed_at = int(time.time()) if status != "unknown" else None
            if status != "connected":
                return account_probe_status(status, observed_at=observed_at)
            raw_plan = account["account"].get("planType")
            plan = raw_plan if isinstance(raw_plan, str) and raw_plan in ACCOUNT_PLANS else None
            try:
                report = self._read_account_limits(deadline)
            except (CodexProtocolError, TimeoutError):
                return account_probe_status(status, plan=plan, observed_at=observed_at)
            account_id = report.get("accountId")
            if not _identifier(account_id):
                return account_probe_status(status, plan=plan, observed_at=observed_at)
            if account_id != expectation.workspace_id:
                return account_probe_status("unexpected_account", observed_at=observed_at)
            prepaid = False
            try:
                prepaid = _check_included_usage(report, expectation)
            except CodexAccountPreflightFailed as error:
                limit_status = "low" if error.code == "quota" else "unknown"
            else:
                limit_status = "reported"
            ordinary = report.get("ordinaryUsageAllowed")
            bucket = _codex_limit_bucket(report)
            snapshot = account_probe_status(
                status, plan=plan, limit_status=limit_status, limits=_public_limits(bucket),
                ordinary_usage_allowed=ordinary if type(ordinary) is bool else None, observed_at=observed_at,
            )
            balance = _credit_balance(bucket)
            if balance is not None:
                snapshot["credit_balance"] = balance
            if prepaid:
                snapshot["credit_usage_allowed"] = True
            return snapshot

    def identify_account(self):
        """Return only stable IDs for an explicit owner setup invocation."""
        if self._thread_id is not None:
            raise CodexProtocolError("Use a separate attachment to identify the setup account")
        with self._operation():
            deadline = time.monotonic() + self.timeout
            self._initialize(deadline)
            identities = _chatgpt_account_ids(self._read_account(deadline))
            if identities is None:
                return {"status": "unknown"}
            workspace_id, user_id = identities
            return {"workspace_id": workspace_id, "user_id": user_id}

    @property
    def usage_baseline(self):
        return self._previous_usage

    def start(self, *, persistent=False, context=None) -> str:
        """Start or resume a thread using this job's pinned execution environment."""
        if self._thread_id is not None:
            raise CodexProtocolError("This Codex attachment already owns a thread")
        with self._operation():
            deadline = time.monotonic() + self.timeout
            self._initialize(deadline)
            if self._account_expectation is not None:
                self._verify_account(self._account_expectation, deadline)
            model = self._account_expectation.model if self._account_expectation else None
            route = {}
            if model:
                self._verify_model(model, deadline)
                route = {"model": model, "modelProvider": "openai"}
            params = {**self._scope(), **route, "sandbox": "read-only", "allowProviderModelFallback": False}
            if context:
                result = self._request("thread/resume", {
                    **params, "threadId": context["thread"], "excludeTurns": True,
                }, deadline)
                self._previous_usage = context["usage"]
            else:
                result = self._request("thread/start", {**params, "ephemeral": not persistent}, deadline)
            if model and (result.get("model") != model or result.get("modelProvider") != "openai"):
                raise CodexProtocolError("Codex did not confirm the approved model and provider")
            thread = _object(result.get("thread"), "thread")
            if (
                result.get("cwd") != WORKSPACE or result.get("approvalPolicy") != "never"
                or result.get("sandbox") != {"type": "readOnly", "networkAccess": False}
                or thread.get("cwd") != WORKSPACE or thread.get("environments") != [self._environment()]
                or not _identifier(thread.get("id"))
                or (context and thread["id"] != context["thread"])
            ):
                raise CodexProtocolError("Codex returned an unexpected thread configuration")
            self._thread_id = thread["id"]
            self.rollout = thread.get("path")
            confirmed_model = result.get("model")
            self._thread_model = confirmed_model if _identifier(confirmed_model) else None
        return self._thread_id

    def _turn_event(self, raw):
        if "id" in raw:
            raise CodexProtocolError("Unexpected Codex AppServer response outside a request")
        method = raw.get("method")
        if not isinstance(method, str) or method not in TURN_EVENTS:
            return None, None
        params = _object(raw.get("params"), "event payload")
        thread = params.get("threadId")
        if thread != self._thread_id:
            if method in {"turn/started", "thread/tokenUsage/updated"} and _identifier(thread):
                return method, params
            return None, None
        if method == "thread/environment/disconnected":
            raise CodexProtocolError("The Codex execution environment disconnected")
        if method == "thread/settings/updated":
            settings = _object(params.get("threadSettings"), "thread settings")
            self._confirm_scope(settings, settings.get("sandboxPolicy"))
            self._turn_policy_confirmed = True
            return None, None
        return method, params

    def turn(self, prompt: str, *,
             on_event: Callable[[CodexToolEvent], None] | None = None,
             on_usage: Callable[[dict[str, int]], None] | None = None,
             deadline_at: float | None = None) -> CodexTurnResult:
        if self._thread_id is None:
            raise CodexProtocolError("Start the isolated Codex thread before prompting")
        if (
            not isinstance(prompt, str) or not prompt.strip()
            or len(prompt.encode("utf-8", errors="replace")) > MAX_PROMPT
        ):
            raise ValueError("Codex requires one nonempty bounded text prompt")
        with self._operation():
            timeout = self.timeout if deadline_at is None else min(self.timeout, deadline_at - time.time())
            deadline = time.monotonic() + timeout
            self._remaining(deadline)
            pending = []
            result = self._request("turn/start", {
                **self._scope(), "threadId": self._thread_id,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
                "sandboxPolicy": WORKSPACE_POLICY,
            }, deadline, pending)
            turn = _object(result.get("turn"), "turn")
            turn_id = turn.get("id")
            if not _identifier(turn_id):
                raise CodexProtocolError("Codex returned an invalid turn ID")
            try:
                return self._finish_turn(turn_id, iter(pending), deadline, on_event, on_usage)
            except CodexDeadlineExceeded:
                raise CodexTurnDeadlineExceeded("Codex AppServer turn deadline elapsed") from None

    def _finish_turn(self, turn_id, pending, deadline, on_event, on_usage):
        text, final_text, totals = "", None, {}
        usage_details = {}
        usage_samples = 0
        peak_request = 0
        tool_events = []
        tool_event_count = 0
        public_search_used = False
        children = set()
        child_turns = set()
        child_baselines = {}
        child_totals = {}

        def turn_usage():
            return {name: amount - self._previous_usage[name] for name, amount in totals.items()
                    if name in self._previous_usage}

        def report_usage():
            if on_usage is None:
                return
            usage = {**turn_usage(), **usage_details}
            if usage_samples:
                usage["usage_samples"] = usage_samples
            observed = []
            for thread in children.intersection(child_totals):
                baseline = child_baselines[thread]
                sample = {field: amount - baseline[field] for field, amount in child_totals[thread].items()
                          if field in baseline}
                if sample.get("cached_input_tokens", 0) > sample["input_tokens"]:
                    sample.pop("cached_input_tokens")
                if sample["total_tokens"]:
                    observed.append(sample)
            if observed:
                for field in ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens"):
                    if any(field in sample for sample in observed):
                        usage[f"subagent_{field}"] = sum(sample.get(field, 0) for sample in observed)
                usage["subagents_usage_reported"] = len(observed)
                usage["subagents_cache_reported"] = sum("cached_input_tokens" in sample for sample in observed)
            on_usage(usage)

        while True:
            self._remaining(deadline)
            raw = next(pending, None)
            if raw is None:
                raw = self._read(deadline)
            method, params = self._turn_event(raw)
            if method is None:
                continue
            thread = params.get("threadId")
            if thread != self._thread_id:
                if method == "turn/started":
                    child_turn = _object(params.get("turn"), "started turn").get("id")
                    if _identifier(child_turn) and len(child_turns) < MAX_CHILD_TURNS:
                        child_turns.add((thread, child_turn))
                elif _identifier(child_turn := params.get("turnId")) and (thread, child_turn) in child_turns:
                    # Native totals include the child's history. Only accept usage
                    # from turns observed starting during this parent turn.
                    sample = _usage_totals(params)
                    previous = child_totals.get(thread, {})
                    if (sample.get("total_tokens", 0) > previous.get("total_tokens", 0)
                            and all(sample.get(field, amount) >= amount for field, amount in previous.items())):
                        if not previous:
                            last = _usage_totals(params, "last")
                            child_baselines[thread] = {
                                field: amount - last.get(field, 0) if last.get(field, 0) <= amount else amount
                                for field, amount in sample.items()
                            }
                        child_totals[thread] = sample
                        if thread in children:
                            report_usage()
                continue
            if method == "turn/completed":
                turn = _object(params.get("turn"), "completed turn")
                if turn.get("id") == turn_id:
                    break
                continue
            if params.get("turnId") != turn_id:
                continue
            if method == "thread/tokenUsage/updated":
                sample = _usage_totals(params)
                previous = totals.get("total_tokens", self._previous_usage.get("total_tokens", 0))
                if sample.get("total_tokens", 0) <= previous or any(
                    amount < totals.get(name, self._previous_usage.get(name, 0)) for name, amount in sample.items()
                ):
                    continue
                totals = sample
                usage_samples += 1
                usage_details = _latest_request_usage(params, sample["total_tokens"] - previous)
                peak_request = max(peak_request, usage_details.get("last_request_tokens", 0))
                if peak_request:
                    usage_details["peak_request_tokens"] = peak_request
                report_usage()
            elif method in {"item/started", "item/completed"}:
                item = _object(params.get("item"), "turn item")
                if method == "item/completed" and item.get("type") == "agentMessage":
                    if item.get("phase") != "commentary":
                        candidate = item.get("text")
                        if not isinstance(candidate, str) or len(candidate.encode(
                            "utf-8", errors="replace"
                        )) > MAX_ASSISTANT_TEXT:
                            raise CodexProtocolError("Codex assistant text exceeded its size limit")
                        text = candidate
                        if item.get("phase") == "final_answer":
                            final_text = candidate
                else:
                    event = _tool_event(method, item)
                    if event:
                        tool_event_count += 1
                        if tool_event_count > MAX_TOOL_EVENTS_PER_TURN:
                            raise CodexToolEventLimit()
                        if len(tool_events) < MAX_RETAINED_TOOL_EVENTS:
                            tool_events.append(event)
                        if event.kind == "webSearch" and event.event == "completed" and event.status in {None, "completed"}:
                            public_search_used = True
                        if on_event is not None:
                            on_event(event)
                        new_children = set(event.started_agents) - children
                        children.update(new_children)
                        if new_children.intersection(child_totals):
                            report_usage()

        if turn.get("status") != "completed":
            raise CodexTurnFailed(turn.get("status"), turn.get("error"))
        if not self._turn_policy_confirmed:
            raise CodexProtocolError("Codex did not confirm the turn's execution policy")
        self._remaining(deadline)
        usage = turn_usage()
        # If no usage was emitted, we cannot safely derive deltas from a later
        # resumed thread until that app-server exposes a fresh absolute total.
        self._previous_usage = totals
        return CodexTurnResult(
            self._thread_id, turn_id, text if final_text is None else final_text, usage, tuple(tool_events),
            model=self._thread_model, omitted_tool_events=tool_event_count - len(tool_events),
            public_search_used=public_search_used,
        )
