"""Shared ownership gate and Docker fence for disposable Factory hosts."""
import fcntl
import hashlib
from ipaddress import IPv4Address, IPv4Network
import json
import os
import re
import stat
import subprocess
import time

from contextlib import contextmanager
from pathlib import Path

PROVIDER = "factorydocker"
SPLIT_PROVIDER = "factorycodex"
HOST_ID = re.compile(r"[0-9a-f]{32}")
LABEL = "private-factory-omnigent"
CREDENTIAL_DIRECTORY = "/run/factory-credentials"
ACCOUNT_RESOLVER = b"nameserver 127.0.0.1\noptions timeout:1 attempts:1\n"
SUBSCRIPTION_KEYS = {"workspace_id", "user_id", "pause_at_used_percent"}
ACCOUNT_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,160}")


def validate_split_subscription(subscription):
    if (not isinstance(subscription, dict) or not SUBSCRIPTION_KEYS <= subscription.keys()
            or subscription.keys() - SUBSCRIPTION_KEYS - {"model", "allow_prepaid_credits"}):
        raise ValueError("A Codex subscription job requires its approved identity and usage threshold")
    if "allow_prepaid_credits" in subscription and subscription["allow_prepaid_credits"] is not True:
        raise ValueError("Prepaid credit use requires explicit approval")
    if "model" in subscription and (not isinstance(subscription["model"], str)
                                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", subscription["model"])):
        raise ValueError("Specify the approved Codex model ID")
    identifiers = (subscription["workspace_id"], subscription["user_id"])
    if any(not isinstance(value, str) or not ACCOUNT_IDENTIFIER.fullmatch(value) for value in identifiers):
        raise ValueError("The Codex subscription identity is invalid")
    threshold = subscription["pause_at_used_percent"]
    if type(threshold) is not int or not 1 <= threshold <= 100:
        raise ValueError("The Codex subscription usage threshold must be between 1 and 100 percent")


def account_proxy_address(proxy):
    match = re.fullmatch(r"http://([0-9.]{7,15}):([1-9][0-9]{0,4})", proxy) if isinstance(proxy, str) else None
    if match is None or int(match[2]) > 65535:
        raise ValueError("The Codex account proxy must be an HTTP URL with a literal IPv4 address and port")
    address = IPv4Address(match[1])
    if address.is_unspecified or address.is_loopback or address.is_link_local or address.is_multicast:
        raise ValueError("The Codex account proxy address cannot be routed on the private bridge")
    return address


def prepare_account_resolver(directory: Path):
    """Keep the broker's system resolver off Docker's embedded DNS."""
    resolver = directory / "account-resolv.conf"
    descriptor = os.open(resolver, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, "wb") as output:
        os.fchmod(output.fileno(), 0o644)
        output.write(ACCOUNT_RESOLVER)
    return ["--dns", "127.0.0.1", "--mount", f"type=bind,src={resolver},dst=/etc/resolv.conf,readonly"]


class FenceError(RuntimeError):
    """The runner's write fence could not be confirmed."""


class WorkerControl:
    prepare_account_resolver = staticmethod(prepare_account_resolver)

    def __init__(self, spool: Path, docker: list[str]):
        self.spool = spool.resolve(strict=True)
        if not self.spool.is_dir() or self.spool.stat().st_mode & 0o077:
            raise ValueError("The Factory Omnigent spool must be a private directory")
        if any(char in str(self.spool) for char in ",\r\n"):
            raise ValueError("The Factory Omnigent spool path contains unsupported characters")
        self.docker = docker
        self.label = hashlib.sha256(os.fsencode(self.spool)).hexdigest()[:32]

    def job(self, host_id):
        if not isinstance(host_id, str) or not HOST_ID.fullmatch(host_id):
            raise ValueError("Invalid Factory Omnigent host ID")
        path = self.spool / host_id
        if path.is_symlink():
            raise FenceError("Unsafe Factory Omnigent job directory")
        return path

    def create(self, host_id, expires, *, read_only=False, split_route=None, prompt_sha256=None,
               split_subscription=None, public_research=False, neon=None, no_delegation=False, continuity=False,
               turn_deadline_at=None, deadline_receipt=False):
        job = self.job(host_id)
        state = {"state": "prepared", "expires": expires, "read_only": read_only}
        if split_route is not None:
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", split_route) or not re.fullmatch(
                r"[0-9a-f]{64}", prompt_sha256 or ""
            ):
                raise ValueError("A split Codex job needs a route and an approved prompt digest")
            state.update(provider=SPLIT_PROVIDER, route_id=split_route, prompt_sha256=prompt_sha256)
            if split_subscription is not None:
                validate_split_subscription(split_subscription)
                state["subscription"] = dict(split_subscription)
        elif prompt_sha256 is not None or split_subscription is not None:
            raise ValueError("The prompt digest and subscription binding belong to a split Codex job")
        if type(public_research) is not bool or (public_research and (read_only is not True or "subscription" not in state)):
            raise ValueError("Public search requires a read-only subscription job")
        if public_research:
            state["public_research"] = True
        if type(no_delegation) is not bool or (no_delegation and (read_only is not True or split_route is None)):
            raise ValueError("Disabling native delegation requires a read-only split Codex job")
        if no_delegation:
            state["no_delegation"] = True
        if type(continuity) is not bool or (continuity and (split_route is None or public_research or no_delegation)):
            raise ValueError("Continuity belongs to a split Codex builder or reviewer")
        if continuity:
            state["continuity"] = True
        if deadline_receipt:
            if (read_only or split_subscription is None or not split_subscription.get("model")
                    or split_subscription.get("allow_prepaid_credits")):
                raise ValueError("A turn deadline receipt requires an included writable split Codex job")
            state["deadline_receipt"] = True
        if turn_deadline_at is not None:
            if not deadline_receipt or not turn_deadline_at < expires:
                raise ValueError("Invalid assigned split Codex turn deadline")
            state["turn_deadline_at"] = turn_deadline_at
        if neon is not None:
            if split_route is not None or not isinstance(neon, dict) or set(neon) - {"gateway_retries_429"} != {
                "model", "worker_origin", "key", "context_tokens", "output_tokens",
            }:
                raise ValueError("A Pi job requires its approved model and gateway lease")
            if "gateway_retries_429" in neon and neon["gateway_retries_429"] is not True:
                raise ValueError("Invalid Neon gateway retry capability")
            state["neon"] = neon
        job.mkdir(mode=0o700)
        self.record(job, state)
        return job

    @staticmethod
    @contextmanager
    def gate(job):
        with (job / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @staticmethod
    def record(job, record):
        swap = job / "state.next"
        swap.write_text(json.dumps(record))
        swap.replace(job / "state.json")

    @staticmethod
    def state(job):
        try:
            return json.loads((job / "state.json").read_text())
        except FileNotFoundError:
            return {}

    @staticmethod
    def name(host_id):
        return f"factory-omni-{host_id}"

    @staticmethod
    def executor_name(host_id):
        return f"factory-exec-{host_id}"

    @staticmethod
    def broker_name(host_id):
        return f"factory-account-{host_id}"

    def call(self, *args, extra_env=None, timeout=15):
        env = {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent"}
        if extra_env:
            env.update(extra_env)
        try:
            return subprocess.run(
                [*self.docker, *args], capture_output=True, text=True, timeout=timeout, env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError("The worker Docker operation did not complete") from error

    def check_network(self, network):
        result = self.call("network", "inspect", "--format", "{{.Internal}}", network)
        if result.returncode or result.stdout.strip() != "true":
            raise RuntimeError("The Omnigent worker requires a dedicated internal Docker network")

    def check_account_network(self, network, egress_proxy):
        address = account_proxy_address(egress_proxy)
        result = self.call("network", "inspect", "--format", "{{json .}}", network)
        if result.returncode:
            raise RuntimeError("Docker could not inspect the Codex account network")
        try:
            settings = json.loads(result.stdout)
            isolated = (
                settings["Driver"] == "bridge" and settings["Internal"] is True
                and settings["EnableIPv6"] is False
                and settings["Options"].get("com.docker.network.bridge.gateway_mode_ipv4") == "isolated"
            )
            route = any(
                address in subnet and address not in (subnet.network_address, subnet.broadcast_address)
                and str(address) != item.get("Gateway")
                for item in settings["IPAM"]["Config"] if ":" not in item["Subnet"]
                for subnet in (IPv4Network(item["Subnet"]),)
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise RuntimeError("Docker did not report a valid Codex account bridge") from None
        if not isolated or not route:
            raise RuntimeError("The Codex account proxy must reside on the isolated IPv4 account bridge")

    def check_credential_directory(self, directory):
        directory = Path(directory)
        if not directory.is_absolute() or any(char in str(directory) for char in ",\r\n\0"):
            raise ValueError("The Codex credential directory requires a safe absolute Docker bind path")
        if directory.is_relative_to(self.spool) or self.spool.is_relative_to(directory):
            raise ValueError("The Codex credential directory must be separate from the Factory job spool")
        try:
            info = directory.lstat()
            canonical = directory.resolve(strict=True)
        except (OSError, RuntimeError):
            raise ValueError("The approved Codex credential directory is unavailable") from None
        if (canonical != directory or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
                or info.st_uid != os.geteuid()):
            raise ValueError("The Codex credential directory must be an owned mode-0700 directory without symlinks")
        return directory

    def launch(self, host_id, launch_args, env, *, prepare=None):
        job = self.job(host_id)
        if not job.is_dir():
            raise RuntimeError("No prepared Factory workspace matches this host")
        with self.gate(job):
            state, snapshot = self._claim(job, PROVIDER)
            if prepare is not None:
                launch_args = [*launch_args, *prepare(job, state)]
            result = self.call(
                "run", "-d", "--name", self.name(host_id), "--label", f"{LABEL}={self.label}",
                "--mount", self._workspace_mount(snapshot, state),
                *launch_args, extra_env=env, timeout=60,
            )
            if result.returncode:
                raise RuntimeError("Docker could not start the Factory Omnigent worker")
            self.record(job, {**state, "state": "running"})

    def _claim(self, job, provider):
        state = self.state(job)
        if state.get("state") != "prepared" or state.get("expires", 0) <= time.time():
            raise RuntimeError("The Factory workspace is unavailable or already claimed")
        if state.get("provider", PROVIDER) != provider:
            raise RuntimeError("The requested provider does not match this Factory job")
        snapshot = job / "snapshot"
        if not snapshot.is_dir() or snapshot.is_symlink():
            raise RuntimeError("The staged Factory workspace is unavailable")
        self.record(job, {**state, "state": "claimed"})
        return state, snapshot

    @staticmethod
    def _workspace_mount(snapshot, state):
        return f"type=bind,src={snapshot},dst=/workspace" + (",readonly" if state.get("read_only") else "")

    @staticmethod
    def _wait_socket(path, expires):
        ready_by = time.monotonic() + min(15, max(0, expires - time.time()))
        while time.monotonic() < ready_by:
            if path.is_socket() and not path.is_symlink():
                return
            time.sleep(0.05)
        raise RuntimeError("A split Codex service did not provide its private socket")

    def launch_split(self, host_id, *, exec_args, broker_args, host_args, env, prepare):
        """Launch and attest the repository executor, account broker, and chat host."""
        job = self.job(host_id)
        if not job.is_dir():
            raise RuntimeError("No prepared Factory workspace matches this host")
        with self.gate(job):
            state, snapshot = self._claim(job, SPLIT_PROVIDER)
            credentials = prepare(job, state)
            if ("subscription" in state) != (credentials is not None):
                raise PermissionError("The Codex job does not match its approved credential mount")
            subscription_options = []
            if credentials is not None:
                directory = self.check_credential_directory(credentials)
                subscription_options = [
                    *self.prepare_account_resolver(job), "--mount", f"type=bind,src={directory},dst={CREDENTIAL_DIRECTORY}",
                ]
            executor = job / "exec"
            account = job / "account"
            acp = job / "acp"
            host = job / "omni"
            if any(not path.is_dir() or path.is_symlink() for path in (executor, account, acp, host)):
                raise RuntimeError("The split job's private mount directories are unavailable")
            executor_mount = f"type=bind,src={executor},dst=/run/factory-exec"
            acp_mount = f"type=bind,src={acp},dst=/run/factory-acp"
            result = self.call(
                "run", "-d", "--name", self.executor_name(host_id), "--label", f"{LABEL}={self.label}",
                "--mount", self._workspace_mount(snapshot, state), "--mount", executor_mount,
                *exec_args, timeout=60,
            )
            if result.returncode:
                raise RuntimeError("Docker could not start the isolated Codex executor")
            self._wait_socket(executor / "executor.sock", state["expires"])
            result = self.call(
                "run", "-d", "--name", self.broker_name(host_id), "--label", f"{LABEL}={self.label}",
                "--mount", executor_mount + ",readonly",
                "--mount", f"type=bind,src={account},dst=/run/factory-account",
                "--mount", acp_mount, *subscription_options,
                *broker_args, timeout=60,
            )
            if result.returncode:
                raise RuntimeError("Docker could not start the trusted Codex account runner")
            self._wait_socket(acp / "acp.sock", state["expires"])
            result = self.call(
                "run", "-d", "--name", self.name(host_id), "--label", f"{LABEL}={self.label}",
                "--mount", acp_mount + ",readonly",
                "--mount", f"type=bind,src={host},dst=/run/factory-omni,readonly",
                *host_args, extra_env=env, timeout=60,
            )
            if result.returncode:
                raise RuntimeError("Docker could not start the native Omnigent chat host")
            self.record(job, {**state, "state": "running"})

    def _remove_named(self, name):
        result = self.call("inspect", "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}', name)
        if result.returncode:
            if "no such object" in result.stderr.lower() or "no such container" in result.stderr.lower():
                return False
            raise FenceError("Docker did not confirm whether the Omnigent worker exists")
        if result.stdout.strip() != self.label:
            raise FenceError("The Omnigent worker container belongs to a different controller")
        result = self.call("rm", "--force", name)
        if result.returncode:
            raise FenceError("Docker did not confirm termination of the Omnigent worker")
        return True

    def _remove(self, host_id, state=None):
        if not state or state.get("provider") != SPLIT_PROVIDER:
            return self._remove_named(self.name(host_id))
        failure = None
        for name in (self.name(host_id), self.broker_name(host_id), self.executor_name(host_id)):
            try:
                self._remove_named(name)
            except RuntimeError as error:
                failure = failure or error
        if failure:
            raise failure

    def fence(self, host_id):
        """Revoke admission, stop the writer, then seal its retired mount path."""
        job = self.job(host_id)
        if not job.is_dir():
            return
        with self.gate(job):
            state = self.state(job)
            self.record(job, {**state, "state": "revoked"})
            try:
                self._remove(host_id, state)
                source, sealed = job / "snapshot", job / "sealed"
                if source.is_dir():
                    if sealed.exists():
                        raise FenceError("The Omnigent worker has two candidate mount paths")
                    source.rename(sealed)
                # A Docker client timeout can leave an in-flight start.
                # The old bind source is gone before this second observation.
                self._remove(host_id, state)
            except RuntimeError as error:
                raise FenceError("Could not confirm the Omnigent worker has stopped") from error
            self.record(job, {**state, "state": "fenced"})

    def owned_hosts(self):
        for path in self.spool.iterdir():
            if HOST_ID.fullmatch(path.name):
                yield path.name
