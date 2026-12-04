"""Named model routes and non-secret Codex account telemetry."""
from dataclasses import asdict, dataclass, replace
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import re
import selectors
import shutil
import subprocess
from threading import Lock, Thread
import time

from .codex_broker_probe import BrokerRoute

ROUTE_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,150}")
ACCOUNT_ID = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
CODEX_QUOTA_ERROR = {"usage_limit_exceeded", "usage_limit_reached", "insufficient_quota",
                     "usageLimitExceeded"}
FIXTURE = {"selected_route": "fixture", "accounts": [
    {"id": "fixture", "label": "Simulated model", "kind": "fixture", "status": "connected",
     "limit_status": "not_applicable", "limits": [], "ordinary_usage_allowed": None}]}


@dataclass(frozen=True)
class Route:
    id: str
    label: str
    kind: str
    agent_id: str
    socket: str | None = None
    workspace_id: str | None = None
    user_id: str | None = None
    broker: BrokerRoute | None = None

    @property
    def broker_identity(self):
        return (self.workspace_id, self.user_id) if self.broker else None


class AccountPause(RuntimeError):
    """A route needs operator action before another model call."""

    def __init__(self, reason, snapshot):
        messages = {
            "quota": "Subscription quota is low. Switch accounts or wait for reset.",
            "quota_unknown": "Wait for the provider to confirm included usage is available, or switch accounts.",
            "authorization": "Connect the approved ChatGPT account before running this workflow.",
            "account_busy": "The approved Codex account is in use. Wait or switch to another connected account.",
            "paid_cap": "This billed route requires explicit approval and an enforced spend cap.",
        }
        super().__init__(messages[reason])
        self.reason = reason
        self.snapshot = snapshot
        self.workspace_sha = None


class CodexRpc:
    """Bounded stdio JSON-RPC over Codex's official Unix socket proxy."""

    def __init__(self, socket):
        self.socket = socket
        self.process = None
        self.selector = None
        self.pending = bytearray()
        self.request_id = 0

    def __enter__(self):
        codex = shutil.which("codex")
        if not codex:
            raise OSError("Codex CLI is unavailable")
        self.process = subprocess.Popen(
            [codex, "app-server", "proxy", "--sock", self.socket], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.deadline = time.monotonic() + 5
        return self

    def __exit__(self, *_):
        self.selector.close()
        process = self.process
        try:
            process.terminate()
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        finally:
            process.stdin.close()
            process.stdout.close()

    def send(self, payload):
        self.process.stdin.write(json.dumps(payload, separators=(",", ":")).encode() + b"\n")

    def receive(self):
        while b"\n" not in self.pending:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise TimeoutError("Codex account query timed out")
            chunk = self.process.stdout.read(16384)
            if not chunk:
                raise OSError("Codex account stream ended")
            self.pending.extend(chunk)
            if len(self.pending) > 262144:
                raise ValueError("Codex account response exceeded its size limit")
        line, _, self.pending = self.pending.partition(b"\n")
        return json.loads(line)

    def request(self, method, params):
        self.request_id += 1
        self.send({"id": self.request_id, "method": method, "params": params})
        while time.monotonic() < self.deadline:
            message = self.receive()
            if not isinstance(message, dict) or message.get("id") != self.request_id:
                continue
            result = message.get("result")
            if not isinstance(result, dict):
                raise ValueError("Codex did not provide account data")
            return result
        raise TimeoutError("Codex account query timed out")


def probe_codex(socket):
    with CodexRpc(socket) as client:
        client.request("initialize", {
            "clientInfo": {"name": "factory", "version": "1"},
            "capabilities": {"experimentalApi": True},
        })
        client.send({"method": "initialized"})
        account = client.request("account/read", {"refreshToken": False})
        details = account.get("account")
        if not isinstance(details, dict) or details.get("type") != "chatgpt":
            return account, {}
        try:
            limits = client.request("account/rateLimits/read", {"excludeResetCreditDetails": True})
        except (OSError, ValueError, TimeoutError):
            limits = {}
        return account, limits


def codex_limits(report):
    buckets = report.get("rateLimitsByLimitId")
    bucket = buckets.get("codex") if isinstance(buckets, dict) else None
    if not isinstance(bucket, dict):
        bucket = report.get("rateLimits")
    if not isinstance(bucket, dict) or bucket.get("limitId") not in (None, "codex"):
        return [], False
    windows = []
    for key in ("primary", "secondary"):
        window = bucket.get(key)
        if not isinstance(window, dict):
            continue
        used = window.get("usedPercent")
        resets = window.get("resetsAt")
        duration = window.get("windowDurationMins")
        if type(used) is not int or used < 0:
            continue
        windows.append({
            "name": key, "used_percent": used,
            "resets_at": resets if type(resets) is int and resets > 0 else None,
            "window_minutes": duration if type(duration) is int and duration > 0 else None,
        })
    reached = bool(bucket.get("rateLimitReachedType") or bucket.get("spendControlReached") is True)
    return windows, reached


def reported_usage(usage):
    """Forward only provider-reported token counts, never raw response metadata."""
    keys = {
        "input_tokens": ("input_tokens", "inputTokens"),
        "output_tokens": ("output_tokens", "outputTokens"),
        "total_tokens": ("total_tokens", "totalTokens"),
    }
    result = {}
    for key, aliases in keys.items():
        for alias in aliases:
            amount = usage.get(alias) if isinstance(usage, dict) else getattr(usage, alias, None)
            if type(amount) is int and amount >= 0:
                result[key] = amount
                break
    return result


class AccountRoutes:
    def __init__(self, config=None, *, probe=probe_codex, broker_probe=None, paid_permit=None, now=time.time):
        self.fixture = config is None
        config = config if config is not None else {}
        if not isinstance(config, dict):
            raise ValueError("Accounts must be configured as an object")
        self.routes = {}
        self.low_percent = config.get("pause_at_used_percent", 90)
        if type(self.low_percent) is not int or not 50 <= self.low_percent <= 100:
            raise ValueError("Subscription pause threshold must be between 50 and 100 percent")
        self.default = config.get("default", "codex")
        self.probe = probe
        self.broker_probe = broker_probe
        self.broker_locks = {}
        self.broker_turns = set()
        self.catalog_guard = Lock()
        self.catalog_jobs = {}
        self.catalog_closed = False
        self.paid_permit = paid_permit
        self.now = now
        self.snapshots = {}
        self.neon = {"status": "unknown", "reported_credits": None}
        configured = config.get("routes", [])
        if not isinstance(configured, list) or len(configured) > 8:
            raise ValueError("Configure up to eight named account routes")
        for raw in configured:
            if not isinstance(raw, dict):
                raise ValueError("Each account route must be an object")
            route_id, label, kind, agent_id = (raw.get(key) for key in ("id", "label", "kind", "agent_id"))
            if (
                not isinstance(route_id, str) or not ROUTE_ID.fullmatch(route_id)
                or route_id in self.routes or not isinstance(label, str) or not label.strip()
                or len(label) > 80 or kind not in ("subscription", "paid")
                or not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id)
            ):
                raise ValueError("Each account route needs a unique ID, label, kind, and registered agent ID")
            socket = raw.get("codex_socket")
            broker = None
            if "codex_broker" in raw:
                if kind != "subscription" or not broker_probe or socket is not None:
                    raise ValueError("A broker route requires the managed split Codex deployment")
                broker = BrokerRoute.from_config(raw["codex_broker"])
            if kind == "subscription" and broker_probe and not broker:
                raise ValueError("Configure a dedicated broker for every split Codex subscription")
            if kind == "subscription" and not broker and (
                not isinstance(socket, str) or not Path(socket).is_absolute() or len(socket) > 107
                or any(char in socket for char in ("\x00", "\r", "\n"))
            ):
                raise ValueError("Each subscription needs its dedicated absolute Codex app-server socket")
            workspace_id = raw.get("workspace_id")
            user_id = raw.get("user_id")
            for field, identity in (("workspace", workspace_id), ("user", user_id)):
                if identity is not None and (not isinstance(identity, str) or not ACCOUNT_ID.fullmatch(identity)):
                    raise ValueError(f"Invalid Codex {field} ID")
            if broker and not (workspace_id and user_id):
                raise ValueError("Pin both the ChatGPT workspace and user for a broker route")
            if kind == "paid" and any(value is not None for value in (socket, workspace_id, user_id)):
                raise ValueError("Codex app-server account binding belongs to a subscription route")
            if any(
                (item.agent_id == agent_id and not (broker and item.broker))
                or (socket is not None and item.socket == socket)
                or (broker and item.broker and (
                    broker.credential_directory.is_relative_to(item.broker.credential_directory)
                    or item.broker.credential_directory.is_relative_to(broker.credential_directory)
                ))
                for item in self.routes.values()
            ):
                raise ValueError("Use separate credential directories and distinct native account bindings")
            self.routes[route_id] = Route(route_id, label, kind, agent_id, socket, workspace_id, user_id, broker)
            if broker:
                self.broker_locks.setdefault(self.routes[route_id].broker_identity, Lock())
        if not self.fixture and (not isinstance(self.default, str) or self.default not in self.routes
                                 or self.routes[self.default].kind != "subscription"):
            raise ValueError("The default account must be a configured Codex subscription")

        self.role_routes = {}
        if "send_off_routing" in config:
            roles = config["send_off_routing"]
            if not isinstance(roles, dict) or set(roles) != {"planner", "builder", "reviewer", "repair"}:
                raise ValueError("Pin the planner, builder, reviewer and repair route and model")
            for role, item in roles.items():
                self.validate_role_choice(item)
                self.role_routes[role] = dict(item)
            if roles["builder"]["model"] == roles["repair"]["model"]:
                raise ValueError("Select a distinct operator-approved repair model")

    def validate_role_choice(self, choice):
        if not isinstance(choice, dict) or set(choice) != {"route", "model"}:
            raise ValueError("Each Send off role needs an exact subscription route and model")
        route = self.routes.get(choice["route"]) if isinstance(choice["route"], str) else None
        if not route or not route.broker or route.kind != "subscription":
            raise ValueError("Send off routing requires a configured included Codex broker subscription")
        if not isinstance(choice["model"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", choice["model"]):
            raise ValueError("Pin an exact Codex model identifier for each role")

    def selectable_model_accounts(self):
        return [route.id for route in self.routes.values()
                if self.role_routes and route.kind == "subscription" and route.broker]

    def roles_for(self, builder, model_account=None, *, model_accounts=None):
        roles = self.role_routes
        if builder is not None:
            if not roles:
                raise ValueError("A profile builder requires accounts.send_off_routing")
            self.validate_role_choice(builder)
            if builder["model"] == roles["repair"]["model"]:
                raise ValueError("Select a distinct operator-approved repair model")
            roles = {**roles, "builder": builder}
        if model_accounts is not None:
            allowed = self.selectable_model_accounts()
            if (model_account is not None or not model_accounts
                    or any(route not in allowed for route in model_accounts)
                    or len(set(model_accounts)) != len(model_accounts)):
                raise ValueError("Choose distinct configured included accounts for this plan")
            return self.route_roles(roles, model_accounts)
        if model_account is None:
            return roles
        if model_account not in self.selectable_model_accounts():
            raise ValueError("Choose a configured included Codex account for this plan")
        return {role: ({**choice, "route": model_account} if role != "planner" else choice)
                for role, choice in roles.items()}

    @staticmethod
    def route_roles(roles, accounts):
        assignment = {**roles}
        unused = list(accounts)
        for role in ("builder", "reviewer", "repair"):
            choice = roles[role]
            preferred = choice["route"]
            if preferred in unused:
                selected = preferred
            elif unused:
                selected = unused[0]
            else:
                selected = preferred if preferred in accounts else accounts[0]
            if selected in unused:
                unused.remove(selected)
            assignment[role] = {**choice, "route": selected}
        return assignment

    def validate_profile_routing(self, profiles):
        for profile in profiles.items.values():
            self.roles_for(profile.get("builder"))

    def routing_receipt(self, profile_digest, endpoint, *, builder=None, model_account=None, model_accounts=None):
        roles = self.roles_for(builder, model_account, model_accounts=model_accounts)
        if not roles:
            return None
        selected = {choice["route"] for choice in roles.values()} | set(model_accounts or [])
        bindings = [asdict(self.routes[key]) for key in sorted(selected)]
        approval = [roles, bindings, self.low_percent, profile_digest, endpoint]
        if model_accounts is not None:
            approval.append(model_accounts)
        digest = hashlib.sha256(json.dumps(approval, sort_keys=True, default=str).encode()).hexdigest()
        return {"roles": {role: dict(choice) for role, choice in roles.items()},
                "provider": "openai", "billing": "included", "sha256": digest}

    def bind_role(self, role, *, run_id=None, builder=None, model_account=None, model_accounts=None):
        choice = self.roles_for(builder, model_account, model_accounts=model_accounts)[role]
        account = self.bind(choice["route"], run_id=run_id, require_recovered=True)
        return replace(account, model=choice["model"])

    @staticmethod
    def unknown_snapshot(route):
        return {"id": route.id, "label": route.label, "kind": route.kind, "status": "unknown",
                "limit_status": "unknown", "limits": [], "ordinary_usage_allowed": None,
                "plan": None, "observed_at": None}

    def broker_snapshot(self, route, result):
        try:
            report = self.broker_probe(route, self.low_percent)
        except (OSError, ValueError, RuntimeError, TimeoutError):
            return result
        if not isinstance(report, dict):
            return result
        status = report.get("status")
        if not isinstance(status, str) or status not in {"connected", "signed_out", "unexpected_account", "unknown", "busy"}:
            return result
        result["status"] = status
        observed = report.get("observed_at")
        if type(observed) is int and 0 < observed <= self.now() + 5:
            result["observed_at"] = observed
        if status != "connected":
            return result
        plan = report.get("plan")
        if isinstance(plan, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", plan):
            result["plan"] = plan
        allowed = report.get("ordinary_usage_allowed")
        window_names = set()
        values = report.get("limits")
        if isinstance(values, list) and len(values) <= 2:
            for window in values:
                if not isinstance(window, dict):
                    break
                name, used = window.get("name"), window.get("used_percent")
                if (not isinstance(name, str) or name not in {"primary", "secondary"} or name in window_names
                        or type(used) is not int or used < 0):
                    break
                window_names.add(name)
                reset, minutes = window.get("resets_at"), window.get("window_minutes")
                result["limits"].append({"name": name, "used_percent": used,
                    "resets_at": reset if type(reset) is int and 0 < reset <= 2**53 - 1 else None,
                    "window_minutes": minutes if type(minutes) is int and 0 < minutes <= 2**53 - 1 else None})
        result["ordinary_usage_allowed"] = allowed if type(allowed) is bool else None
        low = [item for item in result["limits"] if item["used_percent"] >= self.low_percent]
        if allowed is False or low or report.get("limit_status") == "low":
            result["limit_status"] = "low"
        elif (allowed is True and result["limits"] and isinstance(values, list)
              and len(result["limits"]) == len(values) and report.get("limit_status") == "reported"
              and result["observed_at"] is not None and self.now() - result["observed_at"] <= 60):
            result["limit_status"] = "reported"
        result["resets_at"] = max((window["resets_at"] for window in low if window["resets_at"]), default=None)
        return result

    def snapshot(self, route):
        result = self.unknown_snapshot(route)
        if route.broker:
            return self.broker_snapshot(route, result)
        if route.kind != "subscription":
            result["status"] = "approval_required"
            return result
        try:
            account, report = self.probe(route.socket)
        except (OSError, ValueError, TimeoutError, TypeError):
            return result
        if not isinstance(account, dict) or not isinstance(report, dict):
            return result
        result["observed_at"] = int(self.now())
        info = account.get("account")
        if info is None and "account" in account:
            result["status"] = "signed_out"
            return result
        if not isinstance(info, dict) or info.get("type") != "chatgpt":
            result["status"] = "unexpected_account"
            return result
        routing = account.get("workspaceRouting")
        workspace = routing.get("chatgptAccountId") if isinstance(routing, dict) else None
        reported_workspace = report.get("accountId")
        if (
            (workspace and reported_workspace and workspace != reported_workspace)
            or (route.workspace_id is not None and (workspace or reported_workspace) != route.workspace_id)
            or (route.user_id is not None and account.get("userId") != route.user_id)
        ):
            result["status"] = "unexpected_account"
            return result
        windows, reached = codex_limits(report)
        allowed = report.get("ordinaryUsageAllowed")
        if type(allowed) is not bool:
            allowed = None
        low = [window for window in windows if window["used_percent"] >= self.low_percent]
        result.update({
            "status": "connected", "plan": info.get("planType") if isinstance(info.get("planType"), str) else None,
            "limits": windows,
            "ordinary_usage_allowed": allowed,
            "limit_status": "low" if low or reached or allowed is False else
                            "reported" if windows or allowed is True else "unknown",
            "resets_at": max((window["resets_at"] for window in low if window["resets_at"]), default=None),
        })
        return result

    def cache_snapshot(self, route, *, allow_cache=False):
        previous = self.snapshots.get(route.id)
        if allow_cache and previous and time.monotonic() - previous[0] <= 15:
            return previous[1]
        lock = self.broker_locks.get(route.broker_identity)
        if lock is not None:
            if (route.broker_identity in self.broker_turns
                    or not (lock.acquire(blocking=False) if allow_cache else lock.acquire(timeout=45))):
                prior = previous[1] if previous else self.unknown_snapshot(route)
                return {**prior, "status": "busy"}
        try:
            result = self.snapshot(route)
            if route.broker and result["status"] == "busy" and previous:
                result = {**previous[1], "status": "busy"}
            self.snapshots[route.id] = (time.monotonic(), result)
            return result
        finally:
            if lock is not None:
                lock.release()

    def broker_catalog_snapshot(self, route):
        saved = self.snapshots.get(route.id)
        last = saved[1] if saved else self.unknown_snapshot(route)
        if route.broker_identity in self.broker_turns:
            return {**last, "status": "busy"}
        if saved and time.monotonic() - saved[0] <= 15:
            return last
        with self.catalog_guard:
            current = self.catalog_jobs.get(route.id)
            if not self.catalog_closed and (current is None or not current.is_alive()):
                current = Thread(target=self.cache_snapshot, args=(route,), kwargs={"allow_cache": True},
                                 daemon=True, name="factory-account-status")
                self.catalog_jobs[route.id] = current
                current.start()
        return last

    @contextmanager
    def broker_turn_lock(self, route):
        identity = route.broker_identity
        with self.broker_locks[identity]:
            self.broker_turns.add(identity)
            try:
                yield
            finally:
                self.broker_turns.discard(identity)

    def close(self):
        with self.catalog_guard:
            self.catalog_closed = True
            jobs = tuple(self.catalog_jobs.values())
        for job in jobs:
            job.join()

    def catalog(self, route_id=None):
        if self.fixture:
            return {**FIXTURE, "neon": dict(self.neon)}
        if self.broker_probe:
            snapshots = [self.broker_catalog_snapshot(route) if route.broker else self.snapshot(route)
                         for route in self.routes.values()]
        else:
            with ThreadPoolExecutor(max_workers=len(self.routes)) as pool:
                snapshots = list(pool.map(
                    lambda route: self.cache_snapshot(route, allow_cache=True), self.routes.values(),
                ))
        return {"selected_route": route_id or self.default, "neon": dict(self.neon),
                "accounts": snapshots}

    def select(self, route_id=None, *, run_id=None, approved_cap_cents=None, require_recovered=False):
        route = self.routes.get(route_id or self.default)
        if route is None:
            raise ValueError("Unknown model route")
        snapshot = self.cache_snapshot(route)
        if route.kind == "paid":
            if (
                type(approved_cap_cents) is not int or approved_cap_cents <= 0 or not run_id
                or not self.paid_permit or not self.paid_permit(route, run_id, approved_cap_cents)
            ):
                raise AccountPause("paid_cap", snapshot)
        else:
            if route.broker and snapshot["status"] == "busy":
                raise AccountPause("account_busy", snapshot)
            if snapshot["status"] != "connected":
                raise AccountPause("authorization", snapshot)
            if snapshot["limit_status"] == "low":
                raise AccountPause("quota", snapshot)
            if route.broker and snapshot["limit_status"] != "reported":
                raise AccountPause("quota_unknown", snapshot)
            if require_recovered and snapshot["ordinary_usage_allowed"] is not True:
                raise AccountPause("quota_unknown", snapshot)
        return route, snapshot

    def bind(self, route_id=None, **options):
        route, snapshot = self.select(route_id, **options)
        return BoundAccount(self, route, snapshot, options)


@dataclass(frozen=True)
class BoundAccount:
    policy: AccountRoutes
    route: Route
    snapshot: dict
    options: dict
    model: str | None = None

    def check(self):
        """Recheck the same route while its worker is active."""
        _, snapshot = self.policy.select(self.route.id, **self.options)
        return snapshot

    def broker_turn_lock(self):
        """Serialize this controller's status probe and a job holding the broker store."""
        return self.policy.broker_turn_lock(self.route)
