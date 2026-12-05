"""Controller-side launcher for a credential-isolated Codex status probe."""

from contextlib import suppress
from dataclasses import dataclass
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4


IMAGE_ID = re.compile(r"(?:[a-zA-Z0-9][a-zA-Z0-9_./:@-]*@)?sha256:[0-9a-f]{64}")
NETWORK_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}")


@dataclass(frozen=True, repr=False)
class BrokerRoute:
    credential_directory: Path
    image: str
    network: str
    egress_proxy: str
    allow_prepaid_credits: bool = False

    @classmethod
    def from_config(cls, config):
        required = {"credential_directory", "image", "network", "egress_proxy", "overage_disabled"}
        if (not isinstance(config, dict) or not required <= config.keys()
                or config.keys() - required - {"allow_prepaid_credits"}
                or config.get("overage_disabled") is not True
                or type(config.get("allow_prepaid_credits", False)) is not bool):
            raise ValueError("A broker subscription requires its settings and provider overage disabled")
        folder, image, network, proxy = (config[key] for key in (
            "credential_directory", "image", "network", "egress_proxy",
        ))
        if (not isinstance(folder, str) or not Path(folder).is_absolute()
                or any(char in folder for char in ",\x00\n\r")):
            raise ValueError("Use an absolute private Codex credential directory")
        if (not isinstance(image, str) or not IMAGE_ID.fullmatch(image)
                or not isinstance(network, str) or not NETWORK_NAME.fullmatch(network)):
            raise ValueError("Pin the Codex broker image and its internal account network")
        if not isinstance(proxy, str) or not re.fullmatch(r"http://[0-9.]+:[1-9][0-9]{0,4}", proxy):
            raise ValueError("Use the exact internal Codex proxy IPv4 origin")
        origin = urlsplit(proxy)
        IPv4Address(origin.hostname)
        if not 1 <= origin.port <= 65535:
            raise ValueError("Use the exact internal Codex proxy port")
        return cls(Path(folder), image, network, proxy, config.get("allow_prepaid_credits", False))


class BrokerAccountProbe:
    """The Docker controller may mount the account directory in this trusted probe only."""

    def __init__(self, control, container_user, data_directory, *, cleanup_label=None):
        if not re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", container_user):
            raise ValueError("Use the validated numeric Docker user for the Codex broker")
        if cleanup_label is not None and not re.fullmatch(r"private-factory=[0-9a-f]{32}", cleanup_label):
            raise ValueError("Use the controller's owned Docker label for the Codex probe")
        self.control = control
        self.container_user = container_user
        self.data_directory = Path(data_directory).resolve()
        self.cleanup_label = cleanup_label

    def __call__(self, route, threshold):
        config = route.broker
        directory = self.control.check_credential_directory(config.credential_directory)
        if (directory.is_relative_to(self.data_directory) or self.data_directory.is_relative_to(directory)):
            raise ValueError("Keep the Codex account outside Factory controller data")
        self.control.check_account_network(config.network, config.egress_proxy)
        if self.container_user.partition(":")[0] == "0":
            result = self.control.call("info", "--format", "{{json .SecurityOptions}}")
            if result.returncode or "name=rootless" not in result.stdout:
                raise RuntimeError("UID 0 requires the dedicated rootless Docker daemon")
        name = f"factory-codex-probe-{uuid4().hex}"
        labels = ("--label", self.cleanup_label) if self.cleanup_label else ()
        result = None
        try:
            with TemporaryDirectory(prefix="account-probe-", dir=self.control.spool) as scratch:
                resolver = self.control.prepare_account_resolver(Path(scratch))
                result = self.control.call(
                    "run", "--rm", "--name", name, *labels, "--pull", "never", "--init", "--read-only",
                    "--network", config.network, *resolver, "--user", self.container_user,
                    "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "64",
                    "--memory", "512m", "--cpus", "1", "--log-driver", "none", "--ulimit", "core=0",
                    "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
                    "--tmpfs", "/workspace:rw,nosuid,nodev,size=8m,mode=1777",
                    "--mount", f"type=bind,src={directory},dst=/run/factory-credentials",
                    "--entrypoint", "/opt/omnigent/bin/python", config.image,
                    "-m", "omnigent_factory_extension.codex_split_probe", "--workspace-id", route.workspace_id,
                    "--user-id", route.user_id, "--pause-at-used-percent", str(threshold),
                    "--egress-proxy", config.egress_proxy,
                    *(("--allow-prepaid-credits",) if config.allow_prepaid_credits else ()), timeout=45,
                )
        finally:
            # A Docker client timeout can leave its bounded disposable invocation alive.
            if result is None or result.returncode:
                with suppress(RuntimeError):
                    self.control.call("container", "rm", "--force", name)
        if result.returncode or len(result.stdout) > 4096:
            raise RuntimeError("The Codex account probe did not return a bounded status")
        return json.loads(result.stdout)
