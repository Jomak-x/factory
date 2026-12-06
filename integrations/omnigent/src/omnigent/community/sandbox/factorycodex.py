"""Managed Omnigent provider for isolated chat, account and repository containers."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Annotated
from urllib.parse import urlsplit

from omnigent.onboarding.sandboxes.registry import SandboxProviderContribution, SandboxProviderMetadata
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from omnigent.community.sandbox.factorydocker import FactoryDockerLauncher, ProviderConfig
from omnigent_factory_extension.codex_continuity import seed_context
from omnigent_factory_extension.codex_split_broker import prepare_tunnel
from omnigent_factory_extension.split_executor import prepare_bridge, prepare_claim_directory
from omnigent_factory_extension.worker_control import SPLIT_PROVIDER as PROVIDER, account_proxy_address

ACCOUNT_DIRECTORY = "/run/factory-account"
EXEC_DIRECTORY = "/run/factory-exec"
ACP_DIRECTORY = "/run/factory-acp"
PYTHON = "/opt/omnigent/bin/python"
MAX_MODEL_CATALOG_BYTES = 1024 * 1024
ROUTE_ID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
ACCOUNT_ID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,160}$", repr=False)]
MODEL_ID = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")]
HOST_START = """umask 077
mkdir -p /tmp/.omnigent
cp /run/factory-omni/config.yaml /tmp/.omnigent/config.yaml
exec /opt/omnigent/bin/omnigent host --server "$1" --no-open --non-interactive
"""


class FixtureAccountConfig(BaseModel):
    """Operator-approved, credential-free fixture account on the internal network."""

    model_config = ConfigDict(extra="forbid")
    fixture_model_url: str = Field(pattern=r"^http://mock:[1-9][0-9]{0,4}/v1$")
    model_catalog: Path
    model_catalog_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    model: MODEL_ID = "gpt-6.2-sol"
    timeout_seconds: int = Field(default=180, ge=10, le=1800)

    @model_validator(mode="after")
    def validate_location(self):
        if not self.model_catalog.is_absolute():
            raise ValueError("The Codex fixture requires an absolute catalog path")
        if urlsplit(self.fixture_model_url).port is None:
            raise ValueError("The Codex fixture requires an explicit model port")
        return self

    def read_catalog(self):
        descriptor = os.open(self.model_catalog, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as catalog:
            if not stat.S_ISREG(os.fstat(catalog.fileno()).st_mode):
                raise ValueError("The Codex fixture catalog must be a regular file")
            contents = catalog.read(MAX_MODEL_CATALOG_BYTES + 1)
        if len(contents) > MAX_MODEL_CATALOG_BYTES or hashlib.sha256(contents).hexdigest() != self.model_catalog_sha256:
            raise ValueError("The Codex fixture catalog does not match its approved digest")
        return contents


class SubscriptionAccountConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    credential_directory: Path = Field(repr=False)
    workspace_id: ACCOUNT_ID
    user_id: ACCOUNT_ID
    pause_at_used_percent: int = Field(strict=True, ge=1, le=100)
    egress_proxy: str
    overage_disabled: StrictBool
    allow_prepaid_credits: StrictBool = False
    allowed_models: list[MODEL_ID] = Field(default_factory=list, max_length=16)
    model: MODEL_ID = "gpt-6.2-sol"
    timeout_seconds: int = Field(default=180, ge=10, le=1800)

    @model_validator(mode="after")
    def validate_approval(self):
        if not self.overage_disabled:
            raise ValueError("Disable subscription overage before approving this Codex route")
        if not self.credential_directory.is_absolute():
            raise ValueError("The Codex subscription requires an absolute persistent credential directory")
        account_proxy_address(self.egress_proxy)
        return self

    def binding(self, model=None):
        binding = self.model_dump(include={"workspace_id", "user_id", "pause_at_used_percent"})
        if self.allow_prepaid_credits:
            binding["allow_prepaid_credits"] = True
        if model is not None:
            if model != self.model and model not in self.allowed_models:
                raise PermissionError("The approved model is unavailable on this subscription route")
            binding["model"] = model
        return binding


class ContainerResourceLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cpus: float | None = Field(default=None, strict=True, ge=0.1, le=8, allow_inf_nan=False)
    memory_mb: int | None = Field(default=None, strict=True, ge=256, le=16384)
    pids_limit: int | None = Field(default=None, strict=True, ge=1, le=4096)


class SplitResourceLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    executor: ContainerResourceLimits = Field(default_factory=ContainerResourceLimits)
    broker: ContainerResourceLimits = Field(default_factory=ContainerResourceLimits)
    chat: ContainerResourceLimits = Field(default_factory=ContainerResourceLimits)


class FactoryCodexProviderConfig(ProviderConfig):
    account_network: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")
    accounts: dict[ROUTE_ID, FixtureAccountConfig] = Field(default_factory=dict)
    subscriptions: dict[ROUTE_ID, SubscriptionAccountConfig] = Field(default_factory=dict)
    tool_output_token_limit: int | None = Field(default=None, strict=True, ge=1, le=2**63 - 1)
    resources: SplitResourceLimits = Field(default_factory=SplitResourceLimits)

    @model_validator(mode="after")
    def validate_routes(self):
        if self.account_network == self.worker_network:
            raise ValueError("Use a separate internal network for the Codex account broker")
        if not (self.accounts or self.subscriptions) or self.accounts.keys() & self.subscriptions.keys():
            raise ValueError("Configure distinct Codex fixture and subscription routes")
        directories = [account.credential_directory for account in self.subscriptions.values()]
        for index, directory in enumerate(directories):
            if any(directory.is_relative_to(other) or other.is_relative_to(directory) for other in directories[:index]):
                raise ValueError("Each Codex subscription route requires a separate credential directory")
        return self


def _write_private(path, data):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)


def _json_bytes(value):
    return (json.dumps(value, indent=2) + "\n").encode()


def _environment_config(job_id):
    connect_args = [
        "-m", "omnigent_factory_extension.split_executor", "connect",
        "--directory", EXEC_DIRECTORY, "--claim-directory", ACCOUNT_DIRECTORY,
        "--job-id", job_id,
    ]
    return (
        f'include_local = false\ndefault = "factory-{job_id}"\n\n'
        f'[[environments]]\nid = "factory-{job_id}"\nprogram = "{PYTHON}"\n'
        f"args = {json.dumps(connect_args)}\ninitialize_timeout_sec = 10\n"
    ).encode()


def _codex_fixture_config(account):
    return f"""model = {json.dumps(account.model)}
model_catalog_json = "{ACCOUNT_DIRECTORY}/models.json"
model_provider = "local-fixture"
approval_policy = "never"
[features]
unified_exec = true
[shell_environment_policy]
inherit = "none"
[model_providers.local-fixture]
name = "Credential-free local fixture"
base_url = {json.dumps(account.fixture_model_url)}
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
""".encode()


def _codex_subscription_config(account, model=None, *, public_research=False):
    return f"""model = {json.dumps(model or account.model)}
model_provider = "openai"
chatgpt_base_url = "https://chatgpt.com/backend-api/"
cli_auth_credentials_store = "file"
forced_login_method = "chatgpt"
forced_chatgpt_workspace_id = {json.dumps(account.workspace_id)}
approval_policy = "never"
allow_login_shell = false
project_doc_max_bytes = 0
web_search = {json.dumps("live" if public_research else "disabled")}
[features]
respect_system_proxy = true
system_proxy_fallback = false
unified_exec = true
plugins = false
apps = false
skill_search = false
skill_mcp_dependency_install = false
skill_env_var_dependency_prompt = false
[skills]
include_instructions = false
[skills.bundled]
enabled = false
[shell_environment_policy]
inherit = "none"
""".encode()


class FactoryCodexLauncher(FactoryDockerLauncher):
    provider = PROVIDER

    def __init__(self, *, config: FactoryCodexProviderConfig):
        super().__init__(config=config)
        self.config = config

    def prepare(self):
        super().prepare()
        if self.config.subscriptions:
            for proxy in {account.egress_proxy for account in self.config.subscriptions.values()}:
                self.control.check_account_network(self.config.account_network, proxy)
        else:
            self.control.check_network(self.config.account_network)

    @staticmethod
    def _broker_command(mode, job_id):
        return ["-m", "omnigent_factory_extension.codex_split_broker", mode,
                "--directory", ACP_DIRECTORY, "--job-id", job_id]

    def _prepare_job(self, job, state):
        prompt_sha256 = state.get("prompt_sha256")
        if not isinstance(prompt_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", prompt_sha256):
            raise ValueError("The Factory Codex job is missing its pinned prompt digest")
        route = state.get("route_id")
        credentials = models = None
        public_research = state.get("public_research", False)
        if type(public_research) is not bool or (
            public_research and (state.get("read_only") is not True or "subscription" not in state)
        ):
            raise PermissionError("Public search requires a read-only subscription job")
        if "subscription" in state:
            account = self.config.subscriptions.get(route)
            expected = state["subscription"]
            selected_model = expected.get("model")
            binding = account.binding(selected_model) if account else {}
            if "allow_prepaid_credits" not in expected:
                binding.pop("allow_prepaid_credits", None)
            if account is None or binding != expected:
                raise PermissionError("No approved Codex subscription matches this Factory job")
            credentials = self.control.check_credential_directory(account.credential_directory)
            self.control.check_account_network(self.config.account_network, account.egress_proxy)
            codex_config = _codex_subscription_config(account, selected_model, public_research=public_research)
        else:
            account = self.config.accounts.get(route)
            if account is None:
                raise PermissionError("No approved Codex fixture account matches this Factory route")
            models = account.read_catalog()
            codex_config = _codex_fixture_config(account)
        prepare_bridge(job)
        prepare_tunnel(job)
        directory = prepare_claim_directory(job)
        host_config = job / "omni"
        host_config.mkdir(mode=0o700)
        codex = directory / "codex"
        codex.mkdir(mode=0o700)
        binding = {
            "job_id": job.name, "prompt_sha256": prompt_sha256,
            "timeout_seconds": account.timeout_seconds,
        }
        if state.get("deadline_receipt") is True:
            binding["deadline_receipt"] = True
        if "turn_deadline_at" in state:
            binding.update(expires_at=state["expires"], turn_deadline_at=state["turn_deadline_at"])
        if state.get("no_delegation"):
            binding["no_delegation"] = state["no_delegation"]
        if state.get("continuity") is True:
            binding["continuity"] = True
            if context := seed_context(job, codex):
                binding["context"] = context
        if credentials is not None:
            binding.update(subscription=expected, egress_proxy=account.egress_proxy)
        if models is not None:
            _write_private(directory / "models.json", models)
        _write_private(directory / "factory-job.json", _json_bytes(binding))
        _write_private(host_config / "config.yaml", _json_bytes({"acp": {"agents": [{
            "name": "Factory Codex Split",
            "command": " ".join([PYTHON, *self._broker_command("connect", job.name)]),
            "omnigent_mcp": False, "inject_system_prompt": False,
        }]}}))
        _write_private(codex / "environments.toml", _environment_config(job.name))
        output_limit = self.config.tool_output_token_limit
        if output_limit is not None:
            codex_config = f"tool_output_token_limit = {output_limit}\n".encode() + codex_config
        _write_private(codex / "config.toml", codex_config)
        return credentials

    def _container_options(self, network, directory, limits):
        memory = limits.memory_mb if limits.memory_mb is not None else self.config.worker_memory_mb
        cpus = limits.cpus if limits.cpus is not None else self.config.worker_cpus
        pids = limits.pids_limit if limits.pids_limit is not None else 128
        return [
            "--pull", "never", "--init", "--network", network,
            "--user", self.config.worker_user, "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", str(pids),
            "--memory", f"{memory}m", "--cpus", str(cpus),
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m,mode=1777",
            "--log-driver", "local", "--log-opt", "max-size=1m", "--log-opt", "max-file=1",
            "--log-opt", "compress=false",
            "--workdir", directory, "--env", "HOME=/tmp",
        ]

    def start_host(
        self, sandbox_id, *, token, host_id, host_name, server_url, repos=(),
        host_config=None, on_stage=None,
    ):
        del sandbox_id, server_url
        if self.owner != self.config.owner or repos:
            raise PermissionError("Only a pre-staged Factory workspace may start here")
        if not token or not re.fullmatch(r"managed-[0-9a-f]{8}", host_name):
            raise ValueError("Invalid managed host identity")
        host_settings = (host_config or {}).get("host") or {}
        slice_key = "1" if host_settings.get("slice_key_enabled") is True else "0"
        if on_stage:
            on_stage("starting")
        self.started_sandbox_id = host_id
        resources = self.config.resources

        exec_args = [
            *self._container_options("none", "/workspace", resources.executor),
            "--entrypoint", PYTHON, self.config.worker_image,
            "-m", "omnigent_factory_extension.split_executor", "serve",
            "--directory", EXEC_DIRECTORY, "--job-id", host_id,
        ]
        empty_workspace = "/workspace:rw,nosuid,nodev,size=8m,mode=1777"
        broker_args = [
            *self._container_options(self.config.account_network, "/workspace", resources.broker),
            "--tmpfs", empty_workspace,
            "--entrypoint", PYTHON, self.config.worker_image,
            *self._broker_command("serve", host_id),
        ]
        host_args = [
            *self._container_options(self.config.worker_network, "/workspace", resources.chat),
            "--tmpfs", empty_workspace,
            "--env", "OMNIGENT_CONFIG_HOME=/tmp/.omnigent",
            "--env", "OMNIGENT_DATA_DIR=/tmp/.omnigent-data",
            "--env", "IS_SANDBOX=1", "--env", f"OMNIGENT_HOST_ID={host_id}",
            "--env", f"OMNIGENT_HOST_SLICE_KEY_ENABLED={slice_key}",
            "--env", f"OMNIGENT_HOST_NAME={host_name}", "--env", "OMNIGENT_HOST_TOKEN",
            "--entrypoint", "/bin/sh", self.config.worker_image, "-ec", HOST_START,
            "factory-codex-host", self.config.worker_server_url,
        ]
        self.control.launch_split(
            host_id, exec_args=exec_args, broker_args=broker_args, host_args=host_args,
            env={"OMNIGENT_HOST_TOKEN": token}, prepare=self._prepare_job,
        )
        return "/workspace"


def get_contribution():
    return SandboxProviderContribution(
        name="omnigent-factory-extension",
        providers={PROVIDER: SandboxProviderMetadata(
            name=PROVIDER,
            launcher_class="omnigent.community.sandbox.factorycodex:FactoryCodexLauncher",
            config_model=FactoryCodexProviderConfig,
            managed_token_ttl_s=3600,
        )},
    )
