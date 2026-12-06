"""Optional managed Omnigent build runner. Docker is the write fence."""
import asyncio
from contextlib import aclosing, nullcontext, suppress
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
from sqlite3 import Error as SQLiteError
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
import stat
from threading import Lock
import time
from urllib.parse import quote, urlsplit
import uuid

from .accounts import AccountPause, CODEX_QUOTA_ERROR, reported_usage
from .gitops import Interrupted, WorkerFenceError
from .neon_budget import BudgetDenied, NeonGatewayUnavailable


LOGGER = logging.getLogger(__name__)
# Account for AppServer termination before the broker publishes the receipt.
CODEX_TURN_RECEIPT_MARGIN_SECONDS = 8


class OmnigentFenceError(WorkerFenceError):
    """The managed worker could not be fenced and needs operator attention."""


class FencedBuildFailure(RuntimeError):
    """A failed builder returned a validated workspace after the writer stopped."""


class FencedTurnDeadline(FencedBuildFailure):
    """The trusted split Codex broker attested a turn deadline and the workspace was sealed."""

    def __init__(self, host_id):
        super().__init__("The split Codex builder reached its turn deadline.")
        self.host_id = host_id


class MissingNeonUsage(RuntimeError):
    """The completed Pi turn has no request recorded on its approved lease."""


class MissingPiTerminalReceiptSupport(RuntimeError):
    """The Omnigent host cannot attest completion of a paid Pi turn."""


def endpoint(value, *, local=False):
    url = urlsplit(value)
    if (
        not url.hostname or url.username or url.password or url.query or url.fragment
        or not (url.scheme == "https" or (
            local and url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"}
        ))
    ):
        raise ValueError("Use a private HTTPS Omnigent URL")
    return value.rstrip("/")


class AccountsCredential:
    """Keep renewable Accounts credentials in the controller only."""

    def __init__(self, url, credential_file, data_root, spool):
        url = endpoint(url, local=True)
        origin = urlsplit(url)
        if origin.hostname not in {"127.0.0.1", "::1"} or origin.path not in {"", "/"}:
            raise ValueError("Omnigent Accounts login requires a literal loopback API origin")
        if not isinstance(credential_file, str):
            raise ValueError("Use an absolute private Omnigent Accounts credential file")
        self.path = Path(credential_file)
        if not self.path.is_absolute() or any(self.path.is_relative_to(root) for root in (data_root, spool)):
            raise ValueError("Keep the absolute Omnigent Accounts credential file outside controller data and spool")
        self.login_url = f"{url}/auth/login"
        self.username = self.read()["username"]
        self.lock = Lock()
        self.bearer = None
        self.expires_at = 0
        self.refresh_margin = 0

    def read(self):
        message = "Use a controller-owned mode-0600 Omnigent Accounts credential file in a private directory"
        try:
            directory = self.path.parent.stat()
            if (self.path.resolve(strict=True) != self.path or directory.st_uid != os.getuid()
                    or stat.S_IMODE(directory.st_mode) & 0o077):
                raise ValueError(message)
            with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                    raise ValueError(message)
                raw = stream.read(8193)
            if len(raw) > 8192:
                raise ValueError(message)
            login = json.loads(raw)
        except (OSError, RuntimeError, ValueError):
            raise ValueError(message) from None
        if (not isinstance(login, dict) or set(login) != {"username", "password"}
                or not isinstance(login["username"], str) or not 1 <= len(login["username"]) <= 128
                or not re.fullmatch(r"[a-z0-9][a-z0-9._@-]*", login["username"])
                or not isinstance(login["password"], str) or not 1 <= len(login["password"]) <= 1024):
            raise ValueError("Configure a canonical username and password in the Omnigent Accounts credential file")
        return login

    def token(self, minimum_lifetime=0):
        import httpx

        with self.lock:
            if self.bearer and self.expires_at - time.monotonic() > minimum_lifetime + self.refresh_margin:
                return self.bearer
            login = self.read()
            if login["username"] != self.username:
                raise RuntimeError("Omnigent Accounts credential principal changed")
            issued_after = time.monotonic()
            message = "Could not renew the controller's Omnigent Accounts token"
            try:
                with httpx.Client(timeout=5, follow_redirects=False, trust_env=False,
                                  headers={"Accept-Encoding": "identity"}) as client:
                    with client.stream("POST", self.login_url, json=login) as response:
                        if response.status_code != 200:
                            raise RuntimeError(message)
                        raw = bytearray()
                        for chunk in response.iter_raw():
                            if len(raw) + len(chunk) > 16384 or time.monotonic() > issued_after + 10:
                                raise RuntimeError(message)
                            raw.extend(chunk)
                result = json.loads(raw)
            except (httpx.HTTPError, ValueError):
                raise RuntimeError(message) from None
            if not isinstance(result, dict) or not isinstance(result.get("user"), dict):
                raise RuntimeError(message)
            token = result.get("token")
            lifetime = result.get("expires_in")
            if (result["user"].get("id") != self.username or not isinstance(token, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}", token)
                    or type(lifetime) is not int or lifetime <= 0):
                raise RuntimeError(message)
            expires_at = issued_after + min(lifetime, 86400)
            if expires_at - time.monotonic() <= minimum_lifetime:
                raise RuntimeError("The Omnigent Accounts token expires before the required operation can finish")
            self.bearer = token
            self.expires_at = expires_at
            self.refresh_margin = min(300, lifetime / 10)
            return token


def response_text(output):
    return "".join(
        block["text"]
        for item in output if item.get("type") == "message"
        for block in item.get("content", [])
        if block.get("type") == "output_text" and isinstance(block.get("text"), str)
    )


def response_json(output):
    text = response_text(output).strip()
    if not text:
        return {}
    lines = text.splitlines()
    candidates = [text, lines[-1]]
    if lines[-1].strip() == "```":
        for index in range(len(lines) - 2, -1, -1):
            fence = lines[index].strip()
            if fence.startswith("```"):
                if fence in {"```", "```json"}:
                    candidates.append("\n".join(lines[index + 1:-1]))
                break
    for candidate in candidates:
        try:
            reply = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        return reply if isinstance(reply, dict) else {}
    return {}


def split_codex_usage(value):
    """Normalize the Omnigent ACP cache buckets to Factory's inclusive input."""
    usage = reported_usage(value)
    cached = (value.get("cache_read_input_tokens") if isinstance(value, dict)
              else getattr(value, "cache_read_input_tokens", None))
    incoming, output, total = (usage.get(key) for key in ("input_tokens", "output_tokens", "total_tokens"))
    if incoming is None or type(cached) is not int or not 0 < cached < 2**53 - incoming:
        return usage
    combined = incoming + cached
    if total and output is not None and combined + output > total:
        # A prior split worker can have reported inclusive input alongside the
        # cache bucket. Preserve that count when the provider total confirms it.
        if incoming + output != total or cached > incoming:
            return usage
        combined = incoming
    return {**usage, "input_tokens": combined, "cached_input_tokens": cached}


class OmnigentRunner:
    def __init__(self, config, live, *, client_factory=None, review_transport=None,
                 allow_split_fixture=False):
        from omnigent_factory_extension.worker_control import WorkerControl

        self.review_transport = review_transport
        self.repository = live.repository
        self.client_factory = client_factory
        self.record_sendoff_launch = None
        self.url = endpoint(config["url"], local=True)
        ui_url = config.get("ui_url", self.url)
        api, ui = urlsplit(self.url), urlsplit(ui_url)
        same_local_origin = (api.scheme == ui.scheme == "http" and api.hostname == ui.hostname
                             and (api.port or 80) == (ui.port or 80))
        self.ui_url = endpoint(ui_url, local=same_local_origin)
        self.agent_id = config["agent_id"]
        if not isinstance(self.agent_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,150}", self.agent_id):
            raise ValueError("Invalid registered Omnigent agent ID")
        self.review_session_id = config.get("review_session_id")
        if self.review_session_id is not None and (
            not isinstance(self.review_session_id, str) or
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,180}", self.review_session_id)
        ):
            raise ValueError("Invalid Omnigent review session ID")
        self.timeout = int(config.get("timeout_seconds", live.timeout))
        if not 10 <= self.timeout <= 1800:
            raise ValueError("Omnigent build timeout must be 10 to 1800 seconds")
        split = config.get("split_codex", False)
        self.subscription_split = split == "subscription"
        if type(split) is not bool and not self.subscription_split:
            raise ValueError('split_codex must be false or "subscription" in a live configuration')
        if split is True and not allow_split_fixture:
            raise ValueError("The split Codex provider is available only to the credential-free fixture")
        self.split_codex = self.subscription_split or split is True
        self.public_research = config.get("public_research", self.subscription_split)
        if type(self.public_research) is not bool or (self.public_research and not self.subscription_split):
            raise ValueError("Public research requires the split Codex subscription route")
        self.spool = Path(config["spool"]).expanduser().resolve(strict=True)
        data_root = live.repo_path.parent.resolve()
        if self.spool.is_relative_to(data_root) or data_root.is_relative_to(self.spool):
            raise ValueError("Use an Omnigent worker spool separate from controller data")
        self.accounts_credential = None
        credential_file = config.get("accounts_credentials_file")
        static_token = os.environ.get("FACTORY_OMNIGENT_API_TOKEN", "").strip()
        if credential_file is not None:
            if static_token:
                raise ValueError("Choose either the Omnigent Accounts credential file or the static token")
            self.accounts_credential = AccountsCredential(self.url, credential_file, data_root, self.spool)
        self.control = WorkerControl(self.spool, live.docker)
        if not client_factory:
            from omnigent_client import OmnigentClient

            self.client_factory = OmnigentClient
            if not static_token and self.accounts_credential is None:
                raise ValueError("Bind the dedicated Omnigent account token to the Factory controller")

    @property
    def continuity_enabled(self):
        return self.split_codex

    def worker_context_path(self, scope, account):
        run_id, attempt, base_sha, role = scope
        if (not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{12}", run_id)
                or type(attempt) is not int or attempt < 0 or not re.fullmatch(r"[0-9a-f]{40}", base_sha or "")
                or role not in {"builder", "reviewer", "ci-repair"}):
            raise ValueError("Invalid approved worker context scope")
        route = account.route
        identity = json.dumps([attempt, base_sha, role, route.id, route.agent_id,
                               route.workspace_id, route.user_id, account.model])
        return self.spool / "worker-contexts" / run_id / hashlib.sha256(identity.encode()).hexdigest()

    def delete_worker_contexts(self, run_ids):
        for run_id in run_ids:
            if not re.fullmatch(r"[0-9a-f]{12}", run_id):
                raise ValueError("Invalid run context identifier")
            directory = self.spool / "worker-contexts" / run_id
            if directory.resolve() != directory:
                raise ValueError("A Codex context directory cannot contain symlinks")
            if directory.exists():
                shutil.rmtree(directory)

    def api_token(self, minimum_lifetime=0):
        if self.accounts_credential is not None:
            return self.accounts_credential.token(minimum_lifetime)
        return os.environ.get("FACTORY_OMNIGENT_API_TOKEN", "")

    def delete_sendoff_sessions(self, source_chat, sendoff_id, launches, session_urls):
        prefix = f"{self.ui_url}/c/"
        protected = {source_chat, self.review_session_id}
        session_ids = set()
        for url in session_urls:
            session_id = url.removeprefix(prefix) if isinstance(url, str) and url.startswith(prefix) else ""
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,180}", session_id):
                raise RuntimeError("Reconnect the original Omnigent server to delete this Sendoff's worker chats.")
            if session_id not in protected:
                session_ids.add(session_id)
        if session_ids or launches:
            asyncio.run(self._delete_sendoff_sessions(source_chat, sendoff_id, launches, session_ids, protected))

    async def _delete_sendoff_sessions(self, source_chat, sendoff_id, launches, session_ids, protected):
        from httpx import HTTPError
        from omnigent_client import OmnigentError

        try:
            async with asyncio.timeout(85):
                token = await asyncio.to_thread(self.api_token, 85)
                headers = {"Authorization": f"Bearer {token}"} if token else None
                async with self.client_factory(self.url, headers=headers) as client:
                    # Also find a worker whose native create committed before its response reached Factory.
                    after = None
                    while launches:
                        sessions = await client.sessions.list(limit=200, after=after, visibility="mine", include_archived=True)
                        for session in sessions:
                            labels = session.labels
                            run_id = launches.get(session.host_id)
                            if (run_id and labels.get("factory_source_chat") == source_chat
                                    and labels.get("factory_sendoff_id") == sendoff_id
                                    and labels.get("factory_run_id") == run_id
                                    and session.id not in protected):
                                session_ids.add(session.id)
                        if len(sessions) < 200:
                            break
                        after = sessions[-1].id
                    for session_id in sorted(session_ids):
                        try:
                            await client.sessions.delete(session_id)
                        except OmnigentError as error:
                            if error.status_code != 404:
                                raise
        except (HTTPError, OmnigentError, TimeoutError):
            raise RuntimeError("Omnigent did not finish deleting the worker chats. Try deleting this Sendoff again.") from None

    def fence(self, host_id):
        try:
            self.control.fence(host_id)
        except (RuntimeError, OSError) as error:
            raise OmnigentFenceError(
                "Could not fence the managed Omnigent worker. Its workspace is quarantined."
            ) from error

    def clean_orphans(self):
        """Called only with Factory's single-controller lock held."""
        for host_id in self.control.owned_hosts():
            self.fence(host_id)
            shutil.rmtree(self.control.job(host_id))

    @classmethod
    async def complete_turn(cls, client, session_id, prompt, account=None, *,
                            native_codex=None, split_codex=False, interrupted=lambda: False):
        subscription = account is not None and account.route.kind == "subscription"
        if native_codex is None:
            native_codex = subscription
        native_pi = cls.uses_neon(account)
        active_turn = None
        native_usage = {}
        async with aclosing(client.sessions.stream(session_id)) as events:
            first_task = asyncio.create_task(anext(events, None))
            first = None
            try:
                try:
                    first = await asyncio.wait_for(asyncio.shield(first_task), timeout=2)
                    if first is None:
                        raise RuntimeError("Omnigent closed the session stream before dispatch")
                    if first.type == "session.status" and first.status == "failed":
                        raise RuntimeError("Omnigent reported that its builder could not start")
                except TimeoutError:
                    # Some deployments do not emit a ready event. The pending
                    # read is already subscribed, following the SDK chat flow.
                    pass
                if interrupted():
                    raise Interrupted()
                await client.sessions.post_event(session_id, {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
                })
                event = await first_task
                # An event already observed before dispatch cannot open this Pi turn.
                if native_pi and first is not None:
                    event = await anext(events, None)
                while event is not None:
                    # Pi's executor reports this when it queues the prompt, not when Pi finishes.
                    if (not (native_codex or native_pi) and event.type == "response.completed"
                            and event.response.status == "completed"):
                        reply = response_json(event.response.output)
                        if split_codex and not reply:
                            message = await cls.retained_response(client, session_id, event.response.id)
                            reply = response_json([message])
                        metrics = getattr(event.response, "usage", None)
                        return {
                            "reply": reply,
                            "usage": split_codex_usage(metrics) if split_codex else reported_usage(metrics),
                        }
                    if native_codex and event.type == "session.status":
                        turn = getattr(event, "response_id", None)
                        if event.status == "running" and isinstance(turn, str) and turn.startswith("codex_turn_"):
                            if active_turn is not None and active_turn != turn:
                                raise RuntimeError("More than one Codex turn ran on the Factory worker")
                            active_turn = turn
                        if event.status == "idle" and active_turn is not None and turn == active_turn:
                            return await cls.native_codex_receipt(client, session_id, active_turn, native_usage)
                    if native_pi and event.type == "session.status":
                        turn = getattr(event, "response_id", None)
                        pi_turn = isinstance(turn, str) and re.fullmatch(r"pi-[0-9]{1,16}-[0-9]{1,12}", turn)
                        if event.status == "running" and pi_turn:
                            if active_turn is not None and active_turn != turn:
                                raise RuntimeError("More than one Pi turn ran on the Factory worker")
                            active_turn = turn
                        outcome = getattr(event, "pi_turn_outcome", None)
                        if pi_turn and outcome:
                            if active_turn is None:
                                raise RuntimeError("Pi reported an outcome before its turn start")
                            if turn == active_turn:
                                if outcome != "completed":
                                    raise RuntimeError(f"Pi reported a {outcome} turn")
                                completed = getattr(event, "completed_output_sha256", None)
                                if not completed:
                                    raise RuntimeError("Pi did not report verifiable final output")
                                return await cls.native_pi_receipt(client, session_id, completed)
                        if event.status == "failed" and pi_turn and active_turn is not None and turn != active_turn:
                            event = await anext(events, None)
                            continue
                    if native_codex and active_turn is not None and event.type == "session.usage":
                        buckets = getattr(event, "usage_by_model", None)
                        if isinstance(buckets, dict) and len(buckets) == 1:
                            native_usage = reported_usage(next(iter(buckets.values())))
                    if event.type in {"response.failed", "response.cancelled", "response.incomplete"} or (
                        event.type == "session.status" and event.status == "failed"
                    ):
                        error = getattr(getattr(event, "response", event), "error", None)
                        if subscription and not split_codex and getattr(error, "code", None) in CODEX_QUOTA_ERROR:
                            snapshot = await asyncio.to_thread(account.check)
                            raise AccountPause("quota", {**snapshot, "limit_status": "low"})
                        if subscription and not split_codex:
                            await asyncio.to_thread(account.check)
                        raise RuntimeError("Omnigent did not complete the builder turn")
                    event = await anext(events, None)
                raise RuntimeError("Omnigent closed the stream before reporting completion")
            finally:
                if not first_task.done():
                    first_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await first_task

    @staticmethod
    async def retained_response(client, session_id, turn_id):
        if not isinstance(turn_id, str) or not turn_id:
            raise RuntimeError("Omnigent did not identify the completed Codex turn")
        items = await client.sessions.list_items(session_id, order="desc", limit=50)
        message = next((item for item in items.data if item.get("type") == "message"
                        and item.get("role") == "assistant" and item.get("response_id") == turn_id), None)
        if message is None:
            raise RuntimeError("No assistant response matched the completed Codex turn")
        return message

    @staticmethod
    async def native_pi_receipt(client, session_id, completed_sha256):
        items = await client.sessions.list_items(session_id, order="desc", limit=50)
        message = next((item for item in items.data if item.get("type") == "message"
                        and item.get("role") == "assistant"), None)
        if (message is None or not str(message.get("response_id", "")).startswith("pi-turn-")
                or hashlib.sha256(response_text([message]).encode(errors="replace")).hexdigest() != completed_sha256):
            raise RuntimeError("No assistant response matched the completed Pi turn")
        return {"reply": response_json([message]), "usage": {}}

    @classmethod
    async def native_codex_receipt(cls, client, session_id, turn_id, usage):
        # Codex-native ends on a correlated status edge saved independently
        # of the in-process response.completed API.
        message = await cls.retained_response(client, session_id, turn_id)
        if not usage:
            snapshot = await client.sessions.get(session_id, include_items=False)
            buckets = snapshot.usage_by_model
            if isinstance(buckets, dict) and len(buckets) == 1:
                usage = reported_usage(next(iter(buckets.values())))
        return {"reply": response_json([message]), "usage": usage}

    def uses_split_codex(self, account):
        return bool(self.split_codex and account and account.route.kind == "subscription")

    @staticmethod
    def neon_grant(account):
        original_cap = getattr(account, "original_neon_cap_cents", None)
        return {"original_cap_cents": original_cap} if original_cap is not None else {}

    @staticmethod
    def uses_neon(account):
        return account is not None and getattr(account.route, "provider", None) == "neon"

    def subscription_marker(self, account):
        if not self.subscription_split or self.uses_neon(account):
            return None
        if not self.uses_split_codex(account) or not account.route.broker:
            raise ValueError("Select a verified broker subscription for the split Codex worker")
        marker = {"workspace_id": account.route.workspace_id, "user_id": account.route.user_id,
                  "pause_at_used_percent": account.policy.low_percent}
        if account.route.broker.allow_prepaid_credits:
            marker["allow_prepaid_credits"] = True
        if account.model is not None:
            marker["model"] = account.model
        return marker

    async def session_agent(self, session_id, headers):
        import httpx

        # The agent resource preserves the concrete profile that the session
        # snapshot reduces to the canonical `acp` family.
        loopback = urlsplit(self.url).hostname in {"127.0.0.1", "::1", "localhost"}
        route = f"{self.url}/v1/sessions/{quote(session_id, safe='')}/agent"
        async with httpx.AsyncClient(headers=headers, timeout=10, trust_env=not loopback) as http:
            response = await http.get(route)
            response.raise_for_status()
            profile = response.json()
        return profile

    async def confirm_split_profile(self, session_id, agent_id, headers):
        profile = await self.session_agent(session_id, headers)
        if (not isinstance(profile, dict) or profile.get("id") != agent_id
                or profile.get("harness") != "acp:factory-codex-split"):
            raise RuntimeError("Omnigent did not confirm the approved split Codex agent profile")

    async def create_and_run(self, host_id, prompt, on_session, account=None, role="builder",
                             *, interrupted=lambda: False, source_chat=None, task_title=None,
                             sendoff_labels=None, worker_launch_guard=None):
        from httpx import HTTPError

        if self.accounts_credential:
            if interrupted():
                raise Interrupted()
            token = await asyncio.to_thread(self.api_token, self.timeout)
            if interrupted():
                raise Interrupted()
        else:
            token = self.api_token()
        headers = {"Authorization": f"Bearer {token}"} if token else None
        async with self.client_factory(self.url, headers=headers) as client:
            info = await client.info()
            if not info.get("request_managed_sandbox_host_id"):
                raise RuntimeError("This Omnigent server cannot choose an exact managed host ID")
            split = self.uses_split_codex(account)
            neon = self.uses_neon(account)
            if neon and info.get("factory_pi_terminal_receipt_v1") is not True:
                raise MissingPiTerminalReceiptSupport(
                    "Upgrade the Omnigent host to support Factory's paid Pi completion receipts."
                )
            agent_id = account.route.agent_id if account else self.agent_id
            if interrupted():
                raise Interrupted()
            placement = {}
            project_id = None
            if source_chat and re.fullmatch(r"(?:[0-9a-f]{32}|conv_[a-zA-Z0-9_-]{1,175})", source_chat):
                from omnigent_client import OmnigentError

                labels = {**(sendoff_labels or {}), "factory_source_chat": source_chat, "factory_worker_role": role}
                try:
                    async with asyncio.timeout(5):
                        source = await client.sessions.get(
                            source_chat, include_items=False, include_usage=False,
                            include_liveness=False, include_live_status=False,
                        )
                except (OmnigentError, HTTPError, TimeoutError):
                    # Source metadata is optional and must not stop an approved run.
                    source = None
                if source is not None:
                    project_id = getattr(source, "project_id", None)
                    if not project_id and (source.labels or {}).get("omni_project"):
                        labels["omni_project"] = source.labels["omni_project"]
                placement["labels"] = labels
            async with worker_launch_guard(interrupted) if worker_launch_guard else nullcontext():
                if interrupted():
                    raise Interrupted()
                if placement and sendoff_labels and self.record_sendoff_launch:
                    self.record_sendoff_launch(sendoff_labels["factory_sendoff_id"], sendoff_labels["factory_run_id"], host_id)
                session = await client.sessions.create_from_agent_id(
                    agent_id, title=(f"{role.title()} · {task_title}"[:100] if task_title else f"Factory {role}"),
                    host_id=host_id, host_type="managed",
                    sandbox_provider="factorycodex" if split else "factorydocker", **placement,
                )
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,180}", session.id):
                raise RuntimeError("Omnigent returned an invalid session ID")
            session_url = f"{self.ui_url}/c/{quote(session.id, safe='')}"
            if on_session:
                on_session(session_url)
            while True:
                current = await client.sessions.get(session.id, include_items=False, include_usage=False)
                launch_stage = (current.sandbox_status or {}).get("stage")
                if current.status == "failed" or launch_stage in {"failed", "action_required"}:
                    raise RuntimeError("Omnigent could not provision the managed Factory host")
                if current.host_id and current.host_id != host_id:
                    raise RuntimeError("Omnigent assigned a host outside this Factory job")
                if current.host_id == host_id and current.runner_id:
                    break
                await asyncio.sleep(0.25)
            subscription = account is not None and account.route.kind == "subscription"
            if account and current.agent_id != agent_id:
                raise RuntimeError("Omnigent did not bind the approved model route to this worker")
            if subscription and current.harness != ("acp" if split else "codex-native"):
                raise RuntimeError("Omnigent did not bind the approved Codex harness to this worker")
            state = self.control.state(self.control.job(host_id))
            if state.get("state") != "running":
                raise RuntimeError("The managed session did not claim its disposable Factory workspace")
            if split and (
                state.get("provider") != "factorycodex" or state.get("route_id") != account.route.id
                or state.get("prompt_sha256") != hashlib.sha256(prompt.encode()).hexdigest()
                or state.get("subscription") != self.subscription_marker(account)
            ):
                raise RuntimeError("The trusted account runner did not attest this Codex job")
            if split:
                await self.confirm_split_profile(session.id, agent_id, headers)
            if neon:
                profile = await self.session_agent(session.id, headers)
                if (not isinstance(profile, dict) or profile.get("id") != agent_id or profile.get("harness") != "pi-native"
                        or profile.get("mcp_servers") or state.get("neon", {}).get("model") != account.model[5:]):
                    raise RuntimeError("The managed worker did not confirm the approved Pi and Neon profile")
            if interrupted():
                raise Interrupted()
            if project_id:
                # Attach after host validation so project launch defaults can never
                # override Factory's approved workspace. A distinct automation
                # account may be allowed to read the source without owning its project.
                try:
                    async with asyncio.timeout(5):
                        await client.sessions.set_project(session.id, project_id)
                except (OmnigentError, HTTPError, TimeoutError):
                    pass
            turn = await self.complete_turn(client, session.id, prompt, account,
                                            native_codex=subscription and not split, split_codex=split,
                                            interrupted=interrupted)
            rebuttal = turn.get("reply", {}).get("rebuttal")
            rebuttal = rebuttal.strip()[:2000] if isinstance(rebuttal, str) and rebuttal.strip() else None
            return {**turn, "session_id": session.id, "session_url": session_url, "rebuttal": rebuttal,
                    "message": "Omnigent finished on its fenced disposable workspace."}

    async def cancellable(self, host_id, prompt, interrupted, on_session, account=None, role="builder",
                          *, poll_activity=None, expires_at=None, **placement):
        task = asyncio.create_task(self.create_and_run(
            host_id, prompt, on_session, account, role, interrupted=interrupted, **placement,
        ))
        next_check = time.monotonic() + 20
        activity_poll_at = 0
        try:
            timeout = self.timeout if expires_at is None else min(self.timeout, expires_at - time.time())
            async with asyncio.timeout(max(0, timeout)):
                while not task.done():
                    if poll_activity and time.monotonic() >= activity_poll_at:
                        poll_activity()
                        activity_poll_at = time.monotonic() + 2
                    if interrupted():
                        raise Interrupted()
                    if (account and account.route.kind == "subscription" and not self.uses_split_codex(account)
                            and time.monotonic() >= next_check):
                        try:
                            await asyncio.to_thread(account.check)
                        except AccountPause:
                            if not task.done():
                                raise
                        next_check = time.monotonic() + 20
                    await asyncio.wait({task}, timeout=0.2)
                result = task.result()
                if interrupted():
                    raise Interrupted()
                return result
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    @staticmethod
    def split_prompt_bytes(instructions):
        from omnigent_factory_extension.codex_split_appserver import MAX_PROMPT

        encoded = instructions.encode("utf-8")
        if len(encoded) > MAX_PROMPT:
            raise ValueError("The approved Codex prompt is too large. Shorten the skill instructions or split the task.")
        return encoded

    def build(self, workspace, instructions, interrupted, on_session=None, *, account=None,
              role="builder", read_only=False, capture_interrupted=None, source_chat=None, task_title=None,
              public_research=False, on_activity=None, sendoff_labels=None, worker_context=None,
              on_context_resume=None, continuation_deadline=None, project_deadline=None, deadline_recovery=True,
              on_deadline_recovery=None, worker_launch_guard=None):
        if interrupted():
            raise Interrupted()
        binding = {}
        context = None
        if self.uses_split_codex(account):
            encoded = self.split_prompt_bytes(instructions)
            binding = {"split_route": account.route.id,
                       "prompt_sha256": hashlib.sha256(encoded).hexdigest()}
            if worker_context:
                context = self.worker_context_path(worker_context, account)
                binding["continuity"] = True
        marker = self.subscription_marker(account)
        deadline_receipt = (
            deadline_recovery and binding.get("split_route") and marker and marker.get("model")
            and not marker.get("allow_prepaid_credits")
            and role == "builder" and not read_only
        )
        if continuation_deadline is not None and not deadline_receipt:
            raise ValueError("Continuation requires an included writable split Codex builder")
        if role == "helper":
            if not (read_only and binding.get("split_route")):
                raise ValueError("An approved helper requires a read-only split Codex worker")
            binding["no_delegation"] = True
        if marker:
            binding["split_subscription"] = marker
        if public_research:
            if not (self.public_research and marker and read_only and role == "researcher"):
                raise ValueError("Public search belongs to the approved read-only research worker")
            binding["public_research"] = True
        host_id = uuid.uuid4().hex
        if self.uses_neon(account):
            budget = account.policy.neon_budget
            try:
                with budget.lease(account.budget_scope, account.model, account.neon_cap_cents,
                                  time.time() + self.timeout, **self.neon_grant(account)) as lease:
                    return self._build(host_id, workspace, instructions, interrupted, on_session, account,
                                       role, read_only, capture_interrupted, binding, source_chat, task_title,
                                       lease=lease, on_activity=on_activity, sendoff_labels=sendoff_labels,
                                       worker_launch_guard=worker_launch_guard)
            except NeonGatewayUnavailable:
                raise AccountPause("neon_gateway", account.snapshot) from None
            except BudgetDenied:
                raise AccountPause("paid_cap", account.snapshot) from None
        result = self._build(host_id, workspace, instructions, interrupted, on_session, account,
                             role, read_only, capture_interrupted, binding, source_chat, task_title,
                             on_activity=on_activity, sendoff_labels=sendoff_labels, context=context,
                             continuation_deadline=continuation_deadline, deadline_receipt=deadline_receipt,
                             project_deadline=project_deadline, on_deadline_recovery=on_deadline_recovery,
                             worker_launch_guard=worker_launch_guard)
        if on_context_resume and result.get("context_resumed"):
            on_context_resume(result["session_url"])
        return result

    def _build(self, host_id, workspace, instructions, interrupted, on_session, account,
               role, read_only, capture_interrupted, binding, source_chat, task_title, *,
               lease=None, on_activity=None, sendoff_labels=None, context=None, continuation_deadline=None,
               deadline_receipt=False, project_deadline=None, on_deadline_recovery=None, worker_launch_guard=None):
        from .live import copy_tree, workspace_handoff

        if interrupted():
            raise Interrupted()
        if lease:
            binding = {**binding, "neon": lease.worker_config()}
        expires_at = time.time() + self.timeout
        if continuation_deadline is not None:
            expires_at = min(expires_at, continuation_deadline)
            if expires_at <= time.time() + CODEX_TURN_RECEIPT_MARGIN_SECONDS:
                raise RuntimeError("The remaining project time cannot fit a Codex continuation.")
        reserve_receipt_time = deadline_receipt and (
            continuation_deadline is not None or project_deadline is None or project_deadline > expires_at
        )
        if deadline_receipt and on_deadline_recovery:
            on_deadline_recovery()
        if deadline_receipt:
            binding = {**binding, "deadline_receipt": True}
        if reserve_receipt_time:
            binding["turn_deadline_at"] = expires_at - CODEX_TURN_RECEIPT_MARGIN_SECONDS
        job = self.control.create(host_id, expires=expires_at, read_only=read_only, **binding)
        worker = f"Omnigent {role}" if role in {"builder", "reviewer", "researcher", "helper"} else "Omnigent worker"
        last_activity = {}

        def poll_activity(*, stopped=False):
            nonlocal last_activity
            activity = {}
            try:
                if lease:
                    activity = account.policy.neon_budget.lease_usage(lease)
                else:
                    from omnigent_factory_extension.codex_split_pause import read_worker_activity

                    activity = read_worker_activity(job / "account", host_id)
                if stopped:
                    activity.pop("active_tool", None)
                if activity and activity != last_activity:
                    # After fencing, a short retry can retain the final snapshot
                    # without delaying an active model stream.
                    deadline = time.monotonic() + 1 if stopped else 0
                    while True:
                        try:
                            on_activity(activity)
                        except SQLiteError as error:
                            code = getattr(error, "sqlite_errorcode", 0) & 0xff
                            if code not in (SQLITE_BUSY, SQLITE_LOCKED) or time.monotonic() >= deadline:
                                raise
                            time.sleep(0.05)
                        else:
                            last_activity = activity
                            break
            except (OSError, SQLiteError):
                # Activity is observational. A busy or unavailable ledger or
                # receipt must not interrupt the turn or the fenced handback.
                pass
            return activity

        def split_account_pause():
            if not binding.get("split_route"):
                return None
            from omnigent_factory_extension.codex_split_pause import UnreadableAccountPauseReceipt, read_account_pause

            try:
                reason = read_account_pause(job / "account", host_id, require_readable=continuation_deadline is not None)
            except UnreadableAccountPauseReceipt:
                return AccountPause("stop_unconfirmed", account.snapshot)
            if not reason:
                return None
            changes = {"authorization": {"status": "unexpected_account"}, "account_busy": {"status": "busy"},
                       "quota": {"limit_status": "low"}, "quota_unknown": {"limit_status": "unknown"}}
            return AccountPause(reason, {**account.snapshot, **changes[reason]})

        monitor = bool(on_activity and (lease or binding.get("split_route")))
        pause = None
        continuation_pause = None
        deadline_attested = False
        handback_validated = False
        failure = None
        stopped = False
        seeded = False
        resuming = False

        def completed(result):
            if context is not None:
                from omnigent_factory_extension.codex_continuity import retain_context

                retained = retain_context(job, context)
                if resuming and not retained:
                    raise RuntimeError("The broker did not confirm the retained Codex conversation")
                if resuming:
                    result["context_resumed"] = True
            return result

        try:
            try:
                copy_tree(workspace, job / "snapshot")
                seeded = True
                if context is not None and context.exists():
                    from omnigent_factory_extension.codex_continuity import JOB_HISTORY

                    os.link(context, job / JOB_HISTORY, follow_symlinks=False)
                    resuming = True
                options = {"account": account, "role": role} if account or role != "builder" else {}
                if source_chat:
                    options.update(source_chat=source_chat, task_title=task_title)
                    if sendoff_labels:
                        options["sendoff_labels"] = sendoff_labels
                if monitor:
                    options["poll_activity"] = poll_activity
                if worker_launch_guard:
                    options["worker_launch_guard"] = worker_launch_guard
                if reserve_receipt_time:
                    if continuation_deadline is not None and time.time() >= binding["turn_deadline_at"]:
                        raise TimeoutError("The remaining budget expired before Codex could start.")
                    options["expires_at"] = expires_at
                result = asyncio.run(self.cancellable(host_id, instructions, interrupted, on_session, **options))
                if lease:
                    usage = account.policy.neon_budget.lease_usage(lease)
                    if not usage.get("model_requests"):
                        raise MissingNeonUsage(f"The {worker} completed without a request recorded by the approved Neon gateway.")
                    result["usage"] = usage
            except AccountPause as error:
                pause = error
            except Interrupted:
                stopped = True
            except Exception as error:
                gateway_ready = True
                if lease:
                    budget = account.policy.neon_budget
                    gateway_ready = budget.supports_cap_extension() if self.neon_grant(account) else budget.ready()
                if not gateway_ready:
                    pause = AccountPause("neon_gateway", account.snapshot)
                elif lease and not account.policy.neon_budget.affords(account.budget_scope, account.model,
                                                                     account.neon_cap_cents, **self.neon_grant(account)):
                    pause = AccountPause("paid_cap", account.snapshot)
                elif account_pause := split_account_pause():
                    pause = account_pause
                elif isinstance(error, (MissingNeonUsage, MissingPiTerminalReceiptSupport)):
                    failure = error
                elif isinstance(error, TimeoutError):
                    failure = RuntimeError(f"The {worker} exceeded its time budget.")
                else:
                    # SDK error text can contain server-side detail or model data.
                    failure = RuntimeError(f"The {worker} failed. Inspect its session.")
            finally:
                self.fence(host_id)
            worker_state = self.control.state(job)
            fenced = worker_state.get("state") == "fenced"
            if fenced and continuation_deadline is not None:
                if (not pause and (stopped or failure)) or (pause and pause.reason == "stop_unconfirmed"):
                    pause = split_account_pause() or pause
                continuation_pause = pause
            if fenced and failure is not None and deadline_receipt and worker_state.get("deadline_receipt") is True:
                from omnigent_factory_extension.codex_split_pause import read_turn_deadline

                deadline_attested = read_turn_deadline(job / "account", host_id)
            if monitor:
                final_activity = poll_activity(stopped=True)
                if final_activity and failure is None and pause is None and not stopped:
                    final_usage = result.get("usage", {})
                    if lease:
                        result["usage"] = final_activity
                    elif all(final_activity.get(key, -1) >= amount for key, amount in final_usage.items()
                             if key in ("input_tokens", "output_tokens", "total_tokens")):
                        result["usage"] = reported_usage(final_activity)
            stopped = stopped or interrupted()
            if stopped and (not seeded or read_only or (
                not continuation_pause and (not capture_interrupted or not capture_interrupted())
            )):
                raise continuation_pause or Interrupted()
            if failure is not None and not stopped and (
                read_only or role not in {"builder", "repair"} or not seeded or not fenced
            ):
                raise failure from None
            if read_only:
                if pause:
                    raise pause
                if binding.get("public_research"):
                    from omnigent_factory_extension.codex_split_pause import read_public_search

                    result["public_search_used"] = read_public_search(job / "account", host_id)
                return completed(result)
            sealed = job / "sealed"
            if not sealed.is_dir():
                if continuation_pause:
                    raise continuation_pause
                if stopped:
                    raise Interrupted()
                if failure:
                    raise failure from None
                raise RuntimeError("No fenced Omnigent candidate workspace was returned")
            handoff_options = {}
            if continuation_deadline is not None or deadline_attested:
                handoff_options["on_installed_cleanup_error"] = lambda: LOGGER.warning(
                    "Could not clean up the staging directory after installing a fenced Codex workspace"
                )
            try:
                with workspace_handoff(workspace, **handoff_options) as staged:
                    try:
                        copy_tree(sealed, staged)
                    except (OSError, ValueError):
                        if failure and not stopped:
                            raise failure from None
                        raise
            except (RuntimeError, OSError, ValueError):
                # An invalid handback must leave the seed untouched without losing the confirmed account stop.
                if continuation_pause:
                    raise continuation_pause from None
                raise
            handback_validated = True
            if stopped and not continuation_pause:
                raise Interrupted()
            if pause:
                raise pause
            if deadline_attested:
                raise FencedTurnDeadline(host_id) from None
            if failure:
                raise FencedBuildFailure(str(failure)) from None
            return completed(result)
        finally:
            try:
                if self.control.state(job).get("state") == "fenced":
                    shutil.rmtree(job)
            except OSError:
                recovery_handback = handback_validated and (continuation_deadline is not None or deadline_attested)
                if not (continuation_pause or recovery_handback):
                    raise
                LOGGER.warning("Could not clean up the fenced Codex job. Startup cleanup can retry.")

    def attach_pr(self, pr_url):
        """Attach an already-published draft to the configured online review chat."""
        if not self.review_session_id:
            return {}
        repository = re.escape(self.repository)
        draft = re.fullmatch(rf"https://github\.com/{repository}/pull/([1-9][0-9]*)", pr_url)
        if draft is None:
            raise ValueError("Only drafts from the configured repository can be attached")
        # Omnigent stores the GitHub owner and repository in lowercase.
        attached_url = re.compile(rf"https://github\.com/(?ai:{repository})/pull/{draft[1]}")
        import httpx

        session = f"{self.url}/v1/sessions/{quote(self.review_session_id, safe='')}"
        headers = {"Authorization": "Bearer " + self.api_token(30)}
        try:
            with httpx.Client(headers=headers, timeout=12, transport=self.review_transport) as client:
                request = client.post(f"{session}/resources/github/prs", json={"url": pr_url, "action": "attach"})
                request.raise_for_status()
                request = client.get(f"{session}/pull-requests", params={"limit": 100})
                request.raise_for_status()
                linked = request.json().get("data", [])
                if not any(isinstance(pr, dict) and isinstance(pr.get("url"), str)
                           and attached_url.fullmatch(pr["url"]) for pr in linked):
                    raise ValueError("Draft absent from the native review session")
        except (httpx.HTTPError, TypeError, ValueError, AttributeError) as error:
            raise RuntimeError("Omnigent did not confirm the draft in its native review chat") from error
        return {
            "review_session_id": self.review_session_id,
            "review_session_url": f"{self.ui_url}/c/{quote(self.review_session_id, safe='')}",
        }
