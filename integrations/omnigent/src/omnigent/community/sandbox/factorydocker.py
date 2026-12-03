"""Omnigent-managed Docker provider for preapproved, single-use Factory jobs."""
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from omnigent.onboarding.sandboxes.base import SandboxHostLauncher
from omnigent.onboarding.sandboxes.registry import SandboxProviderContribution, SandboxProviderMetadata
from omnigent.onboarding.sandboxes.types import SandboxCapabilities
from pydantic import BaseModel, ConfigDict, Field

from omnigent_factory_extension.worker_control import PROVIDER, WorkerControl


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


class FactoryDockerLauncher(SandboxHostLauncher):
    provider = PROVIDER

    def __init__(self, *, config: ProviderConfig):
        self.config = config
        command = ["docker"]
        if config.docker_socket:
            command += ["--host", config.docker_socket]
        self.control = WorkerControl(config.spool, command)
        self.owner = None
        url = urlsplit(config.worker_server_url)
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
        options = [
            "--pull", "never", "--init", "--network", self.config.worker_network,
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
            "--entrypoint", "omnigent", self.config.worker_image, "host",
            "--server", self.config.worker_server_url, "--no-open", "--non-interactive",
        ]
        self.control.launch(host_id, options, {"OMNIGENT_HOST_TOKEN": token})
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
