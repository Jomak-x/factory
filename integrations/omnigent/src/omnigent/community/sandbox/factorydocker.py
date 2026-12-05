"""Omnigent-managed Docker provider for preapproved, single-use Factory jobs."""
import json
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from omnigent.onboarding.sandboxes.base import SandboxHostLauncher
from omnigent.onboarding.sandboxes.registry import SandboxProviderContribution, SandboxProviderMetadata
from omnigent.onboarding.sandboxes.types import SandboxCapabilities
from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent_factory_extension.worker_control import PROVIDER, WorkerControl


class PiWorker(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str = Field(pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_./:@-]*@)?sha256:[0-9a-f]{64}$")
    network: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")
    server_url: str
    gateway: str = Field(pattern=r"^http://[0-9.]+:[1-9][0-9]{0,4}$")


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spool: Path
    docker_socket: str | None = Field(default=None, pattern=r"^unix:///[^\r\n]+$")
    worker_image: str = Field(pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_./:@-]*@)?sha256:[0-9a-f]{64}$")
    worker_network: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")
    worker_user: str = Field(pattern=r"^[0-9]{1,10}:[0-9]{1,10}$")
    owner: str = Field(min_length=1, max_length=200)
    worker_server_url: str
    worker_memory_mb: int = Field(default=1536, ge=256, le=16384)
    worker_cpus: int = Field(default=1, ge=1, le=8)
    neon_pi: PiWorker | None = None

    @model_validator(mode="after")
    def validate_neon_network(self):
        if self.neon_pi and self.neon_pi.network == self.worker_network:
            raise ValueError("Give paid Pi workers a dedicated private network")
        return self


class FactoryDockerLauncher(SandboxHostLauncher):
    provider = PROVIDER

    def __init__(self, *, config: ProviderConfig):
        self.config = config
        command = ["docker"]
        if config.docker_socket:
            command += ["--host", config.docker_socket]
        self.control = WorkerControl(config.spool, command)
        self.owner = None
        origins = [config.worker_server_url]
        if config.neon_pi:
            origins.append(config.neon_pi.server_url)
        for origin in origins:
            url = urlsplit(origin)
            if (url.scheme not in ("http", "https") or not url.hostname or url.username
                    or url.password or url.query or url.fragment):
                raise ValueError("Invalid approved Omnigent network URL")

    @property
    def capabilities(self):
        return SandboxCapabilities(managed_launch=True, programmatic_terminate=True)

    def bind_owner(self, owner):
        self.owner = owner

    def prepare(self):
        if self.owner != self.config.owner:
            raise PermissionError("The Omnigent account is not approved to run Factory jobs")
        self.control.check_network(self.config.worker_network)
        if int(self.config.worker_user.split(":")[0]) == 0:
            result = self.control.call("info", "--format", "{{json .SecurityOptions}}")
            if result.returncode or "name=rootless" not in result.stdout:
                raise RuntimeError("UID 0 requires a dedicated rootless Docker daemon")

    def provision(self, name):
        return uuid.uuid4().hex

    def neon_launch_options(self, job, grant):
        worker = self.config.neon_pi
        if not worker or grant["worker_origin"] != worker.gateway:
            raise RuntimeError("The approved Neon gateway does not match the isolated Pi worker")
        self.control.check_account_network(worker.network, worker.gateway)
        model = grant["model"]
        models = job / "pi-models.json"
        provider = {
            "baseUrl": worker.gateway + "/v1",
            "api": "openai-completions",
            "apiKey": grant["key"],
            "models": [{
                "id": model,
                "name": model,
                "input": ["text"],
                "reasoning": False,
                "contextWindow": grant["context_tokens"],
                "maxTokens": grant["output_tokens"],
                "compat": {
                    "supportsDeveloperRole": False,
                    "supportsStore": False,
                    "supportsUsageInStreaming": True,
                    "maxTokensField": "max_tokens",
                },
            }],
        }
        models.write_text(json.dumps({"providers": {"neon": provider}}))
        models.chmod(0o644)  # the private job parent is inaccessible outside the controller and Docker
        settings = job / "pi-settings.json"
        settings.write_text(json.dumps({
            "defaultProvider": "neon",
            "defaultModel": model,
            "enabledModels": [f"neon/{model}"],
            **({"retry": {"enabled": False}} if grant.get("gateway_retries_429") is True else {}),
        }))
        env = ["--mount", f"type=bind,src={models},dst=/run/factory-pi-models.json,readonly",
               "--mount", f"type=bind,src={settings},dst=/run/factory-pi-settings.json,readonly",
               "--env", "PI_SKIP_VERSION_CHECK=1"]
        command = ["--entrypoint", "/bin/sh", worker.image, "-ec",
                   'umask 077; mkdir -p "$HOME/.pi/agent"; cp /run/factory-pi-models.json "$HOME/.pi/agent/models.json"; '
                   'cp /run/factory-pi-settings.json "$HOME/.pi/agent/settings.json"; '
                   'extension=/opt/factory-pi/extensions/factory-delegate.mjs; '
                   'if [ -r "$extension" ]; then mkdir -p "$HOME/.pi/agent/extensions"; '
                   'ln -s "$extension" "$HOME/.pi/agent/extensions/factory-delegate.js"; fi; '
                   'exec omnigent "$@"', "factory-pi"]
        return worker.network, worker.server_url, env, command

    def start_host(
        self, sandbox_id, *, token, host_id, host_name, server_url, repos=(),
        host_config=None, on_stage=None,
    ):
        del sandbox_id, server_url
        if self.owner != self.config.owner or repos:
            raise PermissionError("Only a pre-staged Factory workspace may start here")
        if not token or not re.fullmatch(r"managed-[0-9a-f]{8}", host_name):
            raise ValueError("Invalid managed host identity")
        # Upstream enables slice routing for a client-chosen host ID even on
        # one replica. This env is the host CLI's supported override.
        host_settings = (host_config or {}).get("host") or {}
        slice_key = "1" if host_settings.get("slice_key_enabled") is True else "0"
        if on_stage:
            on_stage("starting")
        self.started_sandbox_id = host_id

        def prepare(job, state):
            grant = state.get("neon")
            if grant is not None:
                network, worker_server, mounts, command = self.neon_launch_options(job, grant)
            else:
                network, worker_server = self.config.worker_network, self.config.worker_server_url
                mounts, command = [], ["--entrypoint", "omnigent", self.config.worker_image]
            return ["--network", network, *mounts, *command, "host", "--server", worker_server,
                    "--no-open", "--non-interactive"]

        options = [
            "--pull", "never", "--init",
            "--user", self.config.worker_user, "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "128",
            "--memory", f"{self.config.worker_memory_mb}m", "--cpus", str(self.config.worker_cpus),
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m,mode=1777",
            "--log-driver", "local", "--log-opt", "max-size=1m", "--log-opt", "max-file=1",
            "--log-opt", "compress=false",
            "--workdir", "/workspace", "--env", "HOME=/tmp",
            "--env", "OMNIGENT_CONFIG_HOME=/tmp/.omnigent",
            "--env", "OMNIGENT_DATA_DIR=/tmp/.omnigent-data",
            "--env", "IS_SANDBOX=1", "--env", f"OMNIGENT_HOST_ID={host_id}",
            "--env", f"OMNIGENT_HOST_SLICE_KEY_ENABLED={slice_key}",
            "--env", f"OMNIGENT_HOST_NAME={host_name}", "--env", "OMNIGENT_HOST_TOKEN",
        ]
        self.control.launch(host_id, options, {"OMNIGENT_HOST_TOKEN": token}, prepare=prepare)
        return "/workspace"

    def terminate(self, sandbox_id):
        if self.owner != self.config.owner:
            raise PermissionError("The Omnigent account cannot stop this Factory job")
        self.control.fence(sandbox_id)


def get_contribution():
    return SandboxProviderContribution(
        name="omnigent-factory-extension",
        providers={PROVIDER: SandboxProviderMetadata(
            name=PROVIDER,
            launcher_class="omnigent.community.sandbox.factorydocker:FactoryDockerLauncher",
            config_model=ProviderConfig,
            managed_token_ttl_s=3600,
        )},
    )
