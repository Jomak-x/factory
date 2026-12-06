"""Named model routes and non-secret Codex account telemetry."""
from dataclasses import asdict, dataclass, replace
import hashlib
from concurrent.futures import ThreadPoolExecutor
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
COMPLEX_WORK = re.compile(
    r"\b(?:migrat\w*|concurren\w*|refactor\w*|architect\w*|authenticat\w*|authorizat\w*|"
    r"race conditions?|data loss|breaking changes?|cross-service|distributed transactions?)\b", re.I,
)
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
    provider: str = "codex"

    @property
    def broker_identity(self):
        return (self.workspace_id, self.user_id) if self.broker else None


class AccountPause(RuntimeError):
    """A route needs operator action before another model call."""

    def __init__(self, reason, snapshot):
        messages = {
            "quota": "The Codex usage limit is blocking this account.",
            "quota_unknown": "Wait for the provider to confirm included usage is available, or switch accounts.",
            "authorization": "Connect the approved ChatGPT account before running this workflow.",
            "account_busy": "The approved Codex account is in use. Wait or switch to another connected account.",
            "stop_unconfirmed": "Factory could not verify the broker's account-stop receipt.",
            "paid_cap": "This billed route requires explicit approval and an enforced spend cap.",
            "neon_gateway": "The managed Neon gateway is unavailable.",
        }
        super().__init__(messages[reason])
        self.reason = reason
        self.snapshot = snapshot
        self.workspace_sha = None
        self.ci_repair_dispatch = None
        self.required_after_pending_cents = None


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
        "cached_input_tokens": ("cached_input_tokens", "cachedInputTokens", "cached_read_tokens"),
        "reasoning_output_tokens": ("reasoning_output_tokens", "reasoningOutputTokens", "thought_tokens"),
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
    def __init__(self, config=None, *, probe=probe_codex, broker_probe=None, paid_permit=None, now=time.time,
                 credit_preference=lambda: True):
        self.fixture = config is None
        config = config if config is not None else {}
        if not isinstance(config, dict):
            raise ValueError("Accounts must be configured as an object")
        self.routes = {}
        self.low_percent = config.get("pause_at_used_percent", 98)
        if type(self.low_percent) is not int or not 50 <= self.low_percent <= 100:
            raise ValueError("Subscription pause threshold must be between 50 and 100 percent")
        self.default = config.get("default", "codex")
        self.probe = probe
        self.broker_probe = broker_probe
        self.credit_preference = credit_preference
        self.broker_locks = {}
        self.catalog_guard = Lock()
        self.catalog_jobs = {}
        self.catalog_closed = False
        self.paid_permit = paid_permit
        self.neon_budget = None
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
            provider = raw.get("provider", "codex" if kind == "subscription" else "paid")
            if provider not in ({"codex"} if kind == "subscription" else {"neon", "paid"}):
                raise ValueError("Choose a supported provider for the account route")
            self.routes[route_id] = Route(route_id, label, kind, agent_id, socket, workspace_id, user_id, broker, provider)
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

        self.model_choices = {}
        self.neon_cap_cents = config.get("send_off_neon_cap_cents")
        if self.neon_cap_cents is not None and (type(self.neon_cap_cents) is not int
                                               or not 0 < self.neon_cap_cents * 10_000 < 2**63):
            raise ValueError("Set a positive, whole-cent Send off Neon cap")
        self.neon_default_cap_cents = min(1_000, self.neon_cap_cents) if self.neon_cap_cents is not None else None
        if "send_off_neon_default_cap_cents" in config:
            default_cap = config["send_off_neon_default_cap_cents"]
            if (type(default_cap) is not int or self.neon_cap_cents is None
                    or not 1 <= default_cap <= self.neon_cap_cents):
                raise ValueError("Set a positive, whole-cent default Neon cap within the Send off ceiling")
            self.neon_default_cap_cents = default_cap
        allowed = config.get("send_off_model_choices", {})
        if not isinstance(allowed, dict) or (allowed and not self.role_routes):
            raise ValueError("Send off model choices require named role defaults")
        for role, choices in allowed.items():
            if role not in {"builder", "reviewer", "repair"} or not isinstance(choices, list) or not 1 <= len(choices) <= 24:
                raise ValueError("Configure up to 24 allowed choices for each runtime role")
            for choice in choices:
                self.validate_role_choice(choice, selectable=True)
            unique = {(choice["route"], choice["model"]) for choice in choices}
            if len(unique) != len(choices) or self.role_routes[role] not in choices:
                raise ValueError("Allow each choice once and include the role default")
            self.model_choices[role] = [dict(choice) for choice in choices]
        tiers = config.get("send_off_model_tiers", {})
        configured_models = {choice["model"] for choices in self.model_choices.values() for choice in choices}
        configured_models.update(choice["model"] for choice in self.role_routes.values())
        if not isinstance(tiers, dict) or any(
            model not in configured_models or tier not in ("routine", "complex") for model, tier in tiers.items()
        ):
            raise ValueError("Assign routine or complex tiers to configured Send off models")
        self.model_tiers = dict(tiers)
        helpers = config.get("send_off_helpers", {})
        if not isinstance(helpers, dict) or set(helpers) - {"inspect", "verify"} or (helpers and not self.role_routes):
            raise ValueError("Configure inspector and verification helper routes with the role policy")
        for choice in helpers.values():
            self.validate_role_choice(choice)
        self.helpers = {kind: dict(choice) for kind, choice in helpers.items()}

    def validate_role_choice(self, choice, *, selectable=False):
        if not isinstance(choice, dict) or set(choice) != {"route", "model"}:
            raise ValueError("Each Send off role needs an exact route and model")
        route = self.routes.get(choice["route"]) if isinstance(choice["route"], str) else None
        neon = bool(selectable and route and route.provider == "neon" and self.neon_cap_cents)
        if not neon and (not route or not route.broker or route.kind != "subscription"):
            raise ValueError("Send off routing requires a configured included Codex broker subscription")
        pattern = r"neon/[A-Za-z0-9][A-Za-z0-9._:-]{0,118}" if neon else r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}"
        if not isinstance(choice["model"], str) or not re.fullmatch(pattern, choice["model"]):
            raise ValueError("Pin an exact model identifier for each role")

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

    def send_off_route(self, route_id):
        route = self.routes.get(route_id) if isinstance(route_id, str) else None
        if not route or route.kind != "subscription" or (self.role_routes and not route.broker):
            raise ValueError("Choose a configured Codex subscription for Send off")
        return route

    def routing_receipt(self, profile_digest, endpoint, *, builder=None, model_account=None,
                        model_accounts=None, selected=None, selections=None, neon_cap=None, account_pool=None):
        roles = self.roles_for(builder, model_account, model_accounts=model_accounts)
        if any(option is not None for option in (selected, selections, neon_cap, account_pool)):
            if model_account is not None or model_accounts is not None:
                raise ValueError("Choose either the saved model accounts or the Send off routing policy")
            if account_pool is not None:
                if selected is not None:
                    raise ValueError("Choose the accounts Factory can use for this plan")
                return self.smart_receipt(profile_digest, endpoint, roles, account_pool, neon_cap, selections)
            return self.fixed_receipt(profile_digest, endpoint, roles, selected, selections, neon_cap)
        if not roles:
            return None
        selected_routes = {choice["route"] for choice in roles.values()} | set(model_accounts or [])
        bindings = [self.receipt_binding(self.routes[key]) for key in sorted(selected_routes)]
        approval = [roles, bindings, self.low_percent, profile_digest, endpoint]
        if model_accounts is not None:
            approval.append(model_accounts)
        return {"roles": {role: dict(choice) for role, choice in roles.items()},
                "provider": "openai", "billing": "included",
                "sha256": hashlib.sha256(json.dumps(approval, sort_keys=True, default=str).encode()).hexdigest()}

    def fixed_receipt(self, profile_digest, endpoint, roles, selected, selections, neon_cap):
        if selected is not None:
            if selections or neon_cap is not None:
                raise ValueError("Choose role models or the legacy Send off account")
            route = self.send_off_route(selected)
            if not roles:
                approval = [self.receipt_binding(route), self.low_percent, profile_digest, endpoint]
                digest = hashlib.sha256(json.dumps(approval, sort_keys=True, default=str).encode()).hexdigest()
                return {"account": selected, "roles": {}, "provider": "openai", "billing": "included", "sha256": digest}
            roles = {**roles, "builder": {**roles["builder"], "route": selected}}
        candidates = self.smart_candidates(roles)
        self.validate_model_overrides(candidates, selections)
        roles = {**roles, **(selections or {})}
        if not roles:
            raise ValueError("Configure Send off role defaults before selecting models")
        if roles["builder"]["model"] == roles["repair"]["model"]:
            raise ValueError("Select a distinct operator-approved repair model")
        paid = any(self.routes[choice["route"]].provider == "neon" for choice in roles.values())
        if paid and neon_cap is None:
            neon_cap = self.neon_default_cap_cents
        gateway = self.cap_signature(roles, paid, neon_cap)
        route_ids = {choice["route"] for choice in (*roles.values(), *self.helpers.values())}
        bindings = [self.receipt_binding(self.routes[key]) for key in sorted(route_ids)]
        approval = [roles, bindings, self.low_percent, profile_digest, endpoint]
        if self.model_choices:
            approval.extend((self.model_choices, self.neon_cap_cents))
        if self.helpers:
            approval.append(self.helpers)
        if paid:
            approval.extend((neon_cap, gateway))

        digest = hashlib.sha256(json.dumps(approval, sort_keys=True, default=str).encode()).hexdigest()
        return {"roles": {role: dict(choice) for role, choice in roles.items()},
                "provider": "mixed" if paid else "openai", "billing": "capped" if paid else "included",
                **({"model_overrides": selections} if selections else {}),
                **({"helpers": self.helpers} if self.helpers else {}),
                **({"neon_cap_cents": neon_cap} if paid else {}), "sha256": digest}


    @staticmethod
    def receipt_binding(route):
        data = asdict(route)
        if route.broker and not route.broker.allow_prepaid_credits:
            data["broker"].pop("allow_prepaid_credits")
        if route.provider == "codex":
            data.pop("provider")
        return data

    def smart_candidates(self, roles):
        candidates = {}
        for role, choice in roles.items():
            if role == "planner":
                continue
            choices = self.model_choices.get(role, [])
            candidates[role] = choices if choice in choices else [choice, *choices]
        return candidates

    def public_model_choices(self):
        return self.smart_candidates(self.role_routes)

    def validate_model_overrides(self, candidates, selections):
        for role, choice in (selections or {}).items():
            if choice not in candidates.get(role, ()):
                raise ValueError(f"The selected {role} route and model are outside the Send off policy")

    def cap_signature(self, roles, paid, neon_cap):
        if not paid:
            if neon_cap is not None:
                raise ValueError("Set a Neon spend cap only when allowing Neon")
            return None
        if (not self.neon_budget or self.neon_cap_cents is None or type(neon_cap) is not int
                or not 1 <= neon_cap <= self.neon_cap_cents):
            raise ValueError("Approve a Neon spend cap within policy and configure the capped gateway")
        return self.neon_budget.signature(roles, self.routes)

    def default_account_pool(self, builder=None):
        return list(dict.fromkeys(choice["route"] for role, choice in self.roles_for(builder).items()
                                  if role != "planner"))

    def public_account_pool(self, *, neon_ready=None):
        candidates = self.smart_candidates(self.role_routes)
        ids = {item["route"] for choices in candidates.values() for item in choices}
        if not ids:
            return None
        if neon_ready is None:
            neon_ready = self.neon_budget and self.neon_budget.ready()
        return {"routes": [route.id for route in self.routes.values() if route.id in ids],
                "default_accounts": self.default_account_pool(),
                "unavailable": [route.id for route in self.routes.values() if route.id in ids and
                                route.provider == "neon" and not neon_ready],
                "roles": {role: list(dict.fromkeys(choice["route"] for choice in choices))
                          for role, choices in candidates.items()}}

    def smart_receipt(self, profile_digest, endpoint, roles, account_pool, neon_cap, selections=None):
        if (not roles or not isinstance(account_pool, list) or not account_pool
                or any(not isinstance(key, str) for key in account_pool) or len(set(account_pool)) != len(account_pool)):
            raise ValueError("Select at least one distinct Send off account")
        candidates = {role: [dict(choice) for choice in choices if choice["route"] in account_pool]
                      for role, choices in self.smart_candidates(roles).items()}
        if any(not choices for choices in candidates.values()):
            raise ValueError("Select accounts that cover build, review, and repair under the routing policy")
        pairs = [choice for choices in candidates.values() for choice in choices]
        if {choice["route"] for choice in pairs} != set(account_pool):
            raise ValueError("Select only accounts allowed by the Send off policy")
        paid = any(self.routes[choice["route"]].provider == "neon" for choice in pairs)
        if paid and neon_cap is None:
            neon_cap = self.neon_default_cap_cents
        gateway = self.cap_signature(dict(enumerate(pairs)), paid, neon_cap)
        self.validate_model_overrides(candidates, selections)
        for role, choice in (selections or {}).items():
            candidates[role] = [dict(choice)]
        if any(all(choice["model"] == repair["model"] for repair in candidates["repair"])
               for choice in candidates["builder"]):
            raise ValueError("Select a distinct operator-approved repair model")
        helpers = {kind: choice for kind, choice in self.helpers.items() if choice["route"] in account_pool}
        tiers = {choice["model"]: self.model_tiers[choice["model"]] for choice in pairs
                 if choice["model"] in self.model_tiers}
        bindings = [self.receipt_binding(self.routes[key]) for key in sorted(account_pool)]
        data = {"smart": 1, "account_pool": sorted(account_pool), "candidates": candidates, "model_tiers": tiers,
                "roles": {}, "provider": "mixed" if paid else "openai", "billing": "capped" if paid else "included",
                **({"model_overrides": selections} if selections else {}),
                **({"helpers": helpers} if helpers else {}), **({"neon_cap_cents": neon_cap} if paid else {})}
        approval = [data, bindings, self.low_percent, profile_digest, endpoint, gateway, self.neon_cap_cents]
        return {**data, "sha256": hashlib.sha256(json.dumps(approval, sort_keys=True, default=str).encode()).hexdigest()}

    def bind_role(self, role, *, run_id=None, builder=None, model_account=None, model_accounts=None):
        choice = self.roles_for(builder, model_account, model_accounts=model_accounts)[role]
        account = self.bind(choice["route"], run_id=run_id, require_recovered=True)
        return replace(account, model=choice["model"])

    def bind_approved_role(self, receipt, role, *, project_id, revision, run_id, require_raised=False,
                           quote_balance=None, quote_ready=None):
        return self.bind_choice(receipt, receipt["roles"][role], project_id=project_id, revision=revision, run_id=run_id,
                                require_raised=require_raised, quote_balance=quote_balance, quote_ready=quote_ready)

    def bind_choice(self, receipt, choice, *, project_id, revision, run_id, included_only=False, require_raised=False,
                    quote_balance=None, quote_ready=None):
        route = self.routes[choice["route"]]
        if included_only and route.kind != "subscription":
            raise ValueError("Choose an included subscription")
        if route.provider == "neon":
            budget_scope = f"{project_id}:{revision}"
            ready, _, raised = self.neon_health() if quote_balance is None else (quote_ready, False, False)
            snapshot = self.snapshot(route, neon_ready=ready)
            if snapshot["status"] != "connected":
                raise AccountPause("neon_gateway", snapshot)
            budget = self.neon_budget
            cap, original = receipt["neon_cap_cents"], receipt.get("original_neon_cap_cents")
            if quote_balance is not None:
                # Read-only pricing can describe a saved cap even while gateway support is unavailable.
                required, after_pending = quote_balance.cap_requirements(budget.config.models[choice["model"][5:]])
                if required > cap:
                    blocked = AccountPause("paid_cap", snapshot)
                    blocked.model = choice["model"]
                    blocked.required_after_pending_cents = after_pending
                    raise blocked
                return BoundAccount(self, route, snapshot, {}, choice["model"], budget_scope, cap, original, required, after_pending)
            if original is not None and not raised:
                if require_raised or not budget.affords(budget_scope, choice["model"], original):
                    raise AccountPause("neon_gateway", snapshot)
                cap, original = original, None
            elif not budget.affords(budget_scope, choice["model"], cap, original_cap_cents=original):
                raise AccountPause("paid_cap", snapshot)
            return BoundAccount(self, route, snapshot, {}, choice["model"], budget_scope, cap, original)
        account = self.bind(route.id, run_id=run_id, require_recovered=True, included_only=included_only)
        return replace(account, model=choice["model"])

    def bind_smart_role(self, receipt, role, task, *, pinned=None, builder_route=None, builder_model=None,
                        repair_exclude=None, **scope):
        complex_work = bool(COMPLEX_WORK.search(f"{task['title']} {task.get('description', '')}"))
        tier = "complex" if complex_work or role == "repair" else "routine"
        tiers = receipt["model_tiers"]
        candidates = [choice for choice in receipt["candidates"][role] if choice["model"] != repair_exclude]
        builder = self.routes.get(builder_route)

        def priority(choice):
            route = self.routes[choice["route"]]
            capability = tiers.get(choice["model"])
            fit = 0 if capability == tier else 1 if capability is None else 2
            paid = route.provider == "neon"
            price = 0
            if paid:
                model = self.neon_budget.config.models[choice["model"][5:]]
                price = model.price(model.context_tokens, model.output_tokens)
            # Neon route aliases use the same gateway and plan budget.
            shared_account = builder is not None and route.broker_identity is not None and (
                route.broker_identity == builder.broker_identity
            )
            # Prefer an independent model when the operator rated both models
            # for this workload. A budget alone is not a capability rating.
            same_rated_model = builder_model is not None and tiers.get(builder_model) == tier and (
                choice["model"] == builder_model
            )
            return fit, same_rated_model, paid, shared_account, price

        if pinned:
            if pinned not in candidates:
                raise ValueError("The retained worker route no longer matches the approved Send off")
            return self.bind_choice(receipt, pinned, **scope), tier
        first_pause = None
        waitable = None
        unavailable = set()
        for choice in sorted(candidates, key=priority):
            if choice["route"] in unavailable:
                continue
            try:
                return self.bind_choice(receipt, choice, **scope), tier
            except AccountPause as pause:
                first_pause = first_pause or pause
                if (scope.get("quote_balance") is not None and waitable is None and pause.required_after_pending_cents is not None
                        and pause.required_after_pending_cents <= receipt["neon_cap_cents"]):
                    waitable = pause
                # A healthy old gateway may fund another approved model under the original cap.
                legacy_model_limit = (pause.reason == "neon_gateway" and pause.snapshot["status"] == "connected"
                                      and not scope.get("require_raised"))
                if pause.reason != "paid_cap" and not legacy_model_limit:
                    unavailable.add(choice["route"])
        if waitable is not None:
            raise waitable
        if first_pause is not None:
            raise first_pause
        raise ValueError("No eligible model for this Send off stage")

    def bind_helper(self, choice, run_id):
        account = self.bind(choice["route"], run_id=run_id, require_recovered=True)
        return replace(account, model=choice["model"])

    @staticmethod
    def unknown_snapshot(route):
        return {"id": route.id, "label": route.label, "kind": route.kind, "status": "unknown",
                "limit_status": "unknown", "limits": [], "ordinary_usage_allowed": None,
                "plan": None, "observed_at": None,
                **({"provider": "neon"} if route.provider == "neon" else {})}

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
        balance = report.get("credit_balance")
        if isinstance(balance, str) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,18})?", balance):
            result["credit_balance"] = balance
        fresh = result["observed_at"] is not None and self.now() - result["observed_at"] <= 60
        credits_allowed = bool(
            route.broker.allow_prepaid_credits and report.get("credit_usage_allowed") is True
            and report.get("limit_status") == "reported" and fresh
            and "credit_balance" in result and float(balance) > 0
        )
        low = [item for item in result["limits"] if item["used_percent"] >= self.low_percent]
        if credits_allowed:
            result.update(limit_status="reported", credit_usage_allowed=True)
        elif allowed is False or low or report.get("limit_status") == "low":
            result["limit_status"] = "low"
        elif (allowed is True and result["limits"] and isinstance(values, list)
              and len(result["limits"]) == len(values) and report.get("limit_status") == "reported"
              and fresh):
            result["limit_status"] = "reported"
        result["resets_at"] = max((window["resets_at"] for window in low if window["resets_at"]), default=None)
        return result

    def neon_health(self):
        return self.neon_budget.gateway_health() if self.neon_budget else (False, False, False)

    def snapshot(self, route, *, neon_ready=None):
        result = self.unknown_snapshot(route)
        if route.broker:
            return self.broker_snapshot(route, result)
        if route.kind != "subscription":
            if route.provider == "neon":
                ready = self.neon_budget and self.neon_budget.ready() if neon_ready is None else neon_ready
                result.update(status="connected" if ready else "unavailable",
                              limit_status="not_applicable")
            else:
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
        key = self.snapshot_key(route)
        previous = self.snapshots.get(key)
        if allow_cache and previous and time.monotonic() - previous[0] <= 15:
            return previous[1]
        lock = self.broker_locks.get(route.broker_identity)
        if lock is not None:
            if not (lock.acquire(blocking=False) if allow_cache else lock.acquire(timeout=45)):
                prior = previous[1] if previous else self.unknown_snapshot(route)
                return {**prior, "status": "busy"}
        try:
            result = self.snapshot(route)
            if route.broker and result["status"] == "busy" and previous:
                result = {**previous[1], "status": "busy"}
            self.snapshots[key] = (time.monotonic(), result)
            return result
        finally:
            if lock is not None:
                lock.release()

    @staticmethod
    def snapshot_key(route):
        return route.id, bool(route.broker and route.broker.allow_prepaid_credits)

    def credit_route(self, route, *, included_only=False):
        if route.broker and route.broker.allow_prepaid_credits and (included_only or not self.credit_preference()):
            return replace(route, broker=replace(route.broker, allow_prepaid_credits=False))
        return route

    def broker_catalog_snapshot(self, route):
        route = self.credit_route(route)
        saved = self.snapshots.get(self.snapshot_key(route))
        last = saved[1] if saved else self.unknown_snapshot(route)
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

    def close(self):
        with self.catalog_guard:
            self.catalog_closed = True
            jobs = tuple(self.catalog_jobs.values())
        for job in jobs:
            job.join()

    def catalog(self, route_id=None, *, neon_ready=None):
        if self.fixture:
            return {**FIXTURE, "neon": dict(self.neon)}
        if self.broker_probe:
            snapshots = [self.broker_catalog_snapshot(route) if route.broker else self.snapshot(route, neon_ready=neon_ready)
                         for route in self.routes.values()]
        else:
            with ThreadPoolExecutor(max_workers=len(self.routes)) as pool:
                snapshots = list(pool.map(
                    lambda route: self.snapshot(route, neon_ready=neon_ready) if route.provider == "neon" and neon_ready is not None
                    else self.cache_snapshot(route, allow_cache=True), self.routes.values(),
                ))
        return {"selected_route": route_id or self.default, "neon": dict(self.neon),
                "accounts": snapshots}

    def select(self, route_id=None, *, run_id=None, approved_cap_cents=None, require_recovered=False, included_only=False):
        route = self.routes.get(route_id or self.default)
        if route is None:
            raise ValueError("Unknown model route")
        route = self.credit_route(route, included_only=included_only)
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
            if (require_recovered and snapshot["ordinary_usage_allowed"] is not True
                    and snapshot.get("credit_usage_allowed") is not True):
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
    budget_scope: str | None = None
    neon_cap_cents: int | None = None
    original_neon_cap_cents: int | None = None
    required_cap_cents: int | None = None
    required_after_pending_cents: int | None = None

    def check(self):
        """Recheck the same route while its worker is active."""
        _, snapshot = self.policy.select(self.route.id, **self.options)
        return snapshot
