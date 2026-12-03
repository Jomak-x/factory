"""Run a real managed Omnigent worker with isolated fixture authentication and inference."""
import argparse
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

from deploy.smoke import BASE_IMAGE, fixture_container_user, model_network

ROOT = Path(__file__).resolve().parents[3]
IMAGE = "factory-omnigent-worker:b4d8705-goose-1.61.1"
AGENT = "factory-fixture-goose"
SPLIT_AGENT = "factory-codex-split"
SPLIT_CATALOG_SHA256 = "331a78838e7f01185da938a3289ca9744abfd8085facaa7774701f118f56f006"
BASE = "def total(items):\n    return sum(items)\n"
CANDIDATE = "def total(items):\n    return sum(items or [])\n"

# The two relay halves expose only this fixture's Omnigent API to the worker
# bridge. The sidecar image receives one Unix socket and no Docker socket.
RELAY = '''
import asyncio
from pathlib import Path
import sys


async def relay(left, right):
    while data := await left.read(65536):
        right.write(data)
        await right.drain()


async def bridge(reader, writer):
    try:
        if sys.argv[1] == "host":
            peer_reader, peer_writer = await asyncio.open_connection("127.0.0.1", int(sys.argv[3]))
        else:
            peer_reader, peer_writer = await asyncio.open_unix_connection(sys.argv[2])
    except OSError:
        writer.close()
        return

    try:
        tasks = [asyncio.create_task(relay(reader, peer_writer)),
                 asyncio.create_task(relay(peer_reader, writer))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        peer_writer.close()
        writer.close()


async def main():
    if sys.argv[1] == "host":
        server = await asyncio.start_unix_server(bridge, path=sys.argv[2])
        Path(sys.argv[2]).chmod(0o600)
    else:
        server = await asyncio.start_server(bridge, "0.0.0.0", 6767)
    async with server:
        await server.serve_forever()


asyncio.run(main())
'''


@dataclass(frozen=True)
class ManagedWorkerFixture:
    root: Path
    api_url: str
    agent_id: str
    spool: Path
    network: str
    worker_image: str
    auth_token: str = field(repr=False)
    login_password: str = field(repr=False)
    split_codex: bool = False
    account_network: str | None = None

    @property
    def config(self):
        config = {
            "url": self.api_url, "ui_url": "https://fixture.invalid",
            "agent_id": self.agent_id, "spool": str(self.spool), "timeout_seconds": 125,
        }
        if self.split_codex:
            config["split_codex"] = True
        return config


def _command(argv, *, timeout=45, check=True):
    result = subprocess.run(argv, text=True, capture_output=True, timeout=timeout, check=False)
    if check and result.returncode:
        details = (result.stderr + result.stdout).strip()[-2000:]
        raise RuntimeError(f"{Path(argv[0]).name} returned {result.returncode}: {details}")
    return result


@contextmanager
def _process(args, **options):
    with subprocess.Popen(args, **options) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def _ready(healthy, description, process, timeout):
    deadline = time.monotonic() + timeout
    while process.poll() is None and time.monotonic() < deadline:
        if healthy():
            return
        time.sleep(.1)
    raise RuntimeError(f"{description} did not become ready")


def _fixture_login(base_url, password, process, agent_name=AGENT):
    with httpx.Client(base_url=base_url, timeout=2, trust_env=False) as client:
        def healthy():
            with suppress(httpx.HTTPError):
                return client.get("/v1/info").is_success
            return False

        _ready(healthy, "Disposable Omnigent server", process, 35)
        response = client.post("/auth/login", json={"username": "admin", "password": password})
        response.raise_for_status()
        token = response.json()["token"]
        response = client.get("/v1/agents", headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        agent_id = next((agent["id"] for agent in response.json()["data"] if agent["name"] == agent_name), None)
        if agent_id is None:
            raise RuntimeError(f"The Omnigent server did not register the fixture agent {agent_name}")
        return token, agent_id


def _managed_config(spool, worker_image, network, docker_host, worker_user, split_models=None, account_network=None,
                    *, split_subscriptions=None):
    # Serialize provider settings as JSON, a subset of YAML.
    url = "http://omnigent:6767"
    options = {
        "spool": str(spool), "worker_image": worker_image, "worker_network": network,
        "worker_user": worker_user, "owner": "admin", "worker_server_url": url,
    }
    if docker_host:
        options["docker_socket"] = docker_host
    provider = "factorydocker"
    if split_models or split_subscriptions:
        provider = "factorycodex"
        options["account_network"] = account_network
    if split_subscriptions:
        options["subscriptions"] = split_subscriptions
    elif split_models:
        options["accounts"] = {"codex": {
            "fixture_model_url": "http://mock:9080/v1",
            "model_catalog": str(split_models),
            "model_catalog_sha256": SPLIT_CATALOG_SHA256,
        }}
    return {"sandbox": {"provider": provider, "server_url": url, provider: options}}


@contextmanager
def _codex_fixture_networks(docker, root, worker_user, gateway_script, nonce):
    control_network = f"factory-codex-control-{nonce}"
    account_network = f"factory-codex-model-{nonce}"
    gateway = f"factory-codex-gateway-{nonce}"
    model_receipts = root / "model"
    model_receipts.mkdir(mode=0o700)
    networks = []
    try:
        for network in (control_network, account_network):
            _command([*docker, "network", "create", "--internal", "--opt",
                      "com.docker.network.bridge.gateway_mode_ipv4=isolated", network])
            networks.append(network)
        _command([
            *docker, "run", "-d", "--name", gateway, "--pull", "never",
            "--network", account_network, "--network-alias", "mock", "--user", worker_user,
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--mount", f"type=bind,src={gateway_script},dst=/fixture.py,readonly",
            "--mount", f"type=bind,src={model_receipts},dst=/fixture-receipts",
            BASE_IMAGE, "python", "/fixture.py", "--serve-fixture",
        ])
        yield control_network, account_network
    finally:
        _command([*docker, "rm", "-f", gateway], check=False)
        for network in networks:
            _command([*docker, "network", "rm", network], check=False)


@contextmanager
def _codex_subscription_control_network(docker, account_network, nonce):
    control_network = f"factory-codex-control-{nonce}"
    _command([*docker, "network", "create", "--internal", "--ipv6=false", "--opt",
              "com.docker.network.bridge.gateway_mode_ipv4=isolated", control_network])
    try:
        yield control_network, account_network
    finally:
        _command([*docker, "network", "rm", control_network], check=False)


@contextmanager
def managed_worker_fixture(
    omni, image=IMAGE, *, docker_host=None, controller_flow=False, scratch=None,
    board_origin=None, board_user="factory", board_password=None, web_dist=None,
    split_models=None, split_gateway=None, container_user=None, split_subscription=None,
):
    """Yield a live accounts server and smoke-only networking. The caller owns test actions."""
    from omnigent_factory_extension.worker_control import WorkerControl

    docker = ["docker"] + (["--host", docker_host] if docker_host else [])
    omni = Path(omni).resolve(strict=True)
    if (
        not re.fullmatch(r"[a-zA-Z0-9_.:/@-]+", image) or image.startswith(("-", "sha256:"))
        or re.fullmatch(r"[a-fA-F0-9]{12,64}", image)
    ):
        raise ValueError("Use the worker recipe's preloaded local name:tag for the smoke fixture")
    if board_origin and (
        urlsplit(board_origin).scheme != "http" or urlsplit(board_origin).hostname != "127.0.0.1"
        or not board_password
    ):
        raise ValueError("The smoke board requires a disposable HTTP loopback Factory service and password")
    _command([*docker, "image", "inspect", image])
    worker_user = container_user or fixture_container_user(docker_host)
    if not re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", worker_user):
        raise ValueError("The smoke container user must be a numeric UID:GID")
    mocked_codex = split_models is not None
    live_codex = split_subscription is not None
    split = mocked_codex or live_codex
    if mocked_codex != (split_gateway is not None) or split and controller_flow or mocked_codex and live_codex:
        raise ValueError("Provide both split model fixtures on a single-worker smoke")
    if live_codex and (not isinstance(split_subscription, dict)
                       or set(split_subscription) != {"account_network", "subscriptions"}
                       or not isinstance(split_subscription["subscriptions"], dict)
                       or len(split_subscription["subscriptions"]) != 1):
        raise ValueError("Provide one explicitly configured split Codex subscription for acceptance")
    if mocked_codex:
        split_models = Path(split_models).resolve(strict=True)
        split_gateway = Path(split_gateway).resolve(strict=True)
        if hashlib.sha256(split_models.read_bytes()).hexdigest() != SPLIT_CATALOG_SHA256:
            raise ValueError("Use the pinned single-model Codex fixture catalog")
    nonce = secrets.token_hex(6)
    tag = f"factory-omnigent-local-smoke:{nonce}"
    sidecar = f"factory-omnigent-relay-{nonce}"

    with tempfile.TemporaryDirectory(prefix="factory-native-smoke-", dir=scratch) as tmp:
        root = Path(tmp)
        spool = root / "spool"
        spool.mkdir(mode=0o700)
        control = WorkerControl(spool, docker)
        context = root / "image"
        context.mkdir()
        plugins = root / "plugins"
        package_python = shutil.which("python3")
        if not package_python:
            raise RuntimeError("A Python 3 with pip, setuptools, and wheel must be on PATH")
        wheel_commands = ["--disable-pip-version-check", "--no-deps"]
        _command([package_python, "-m", "pip", "wheel", *wheel_commands, "--no-build-isolation",
                  "--wheel-dir", str(root), str(ROOT / "integrations/omnigent")])
        wheel = next(root.glob("omnigent_factory_extension-*.whl"))
        _command([package_python, "-m", "pip", "install", *wheel_commands, "--target", str(plugins), str(wheel)])
        if not split:
            (context / "Dockerfile").write_text(f"""FROM {image}
ENV GOOSE_PROVIDER=openai \\
    HARNESS_GOOSE_PROVIDER=openai \\
    GOOSE_MODEL=test-model \\
    GOOSE_MODE=auto \\
    OPENAI_HOST=http://mock:9080 \\
    OPENAI_BASE_PATH=v1/chat/completions \\
    OPENAI_API_KEY=factory-gateway-placeholder \\
    OMNIGENT_RUNNER_ENV_PASSTHROUGH=OPENAI_HOST,OPENAI_BASE_PATH,GOOSE_PROVIDER,GOOSE_MODEL,GOOSE_MODE,HARNESS_GOOSE_PROVIDER
""")
            _command([*docker, "build", "--network", "none", "--tag", tag, str(context)], timeout=100)
        try:
            worker_image = _command([*docker, "image", "inspect", "--format", "{{.Id}}",
                                     image if split else tag]).stdout.strip()
            agent = root / "agent"
            agent.mkdir()
            if split:
                shutil.copyfile(Path(__file__).with_name("codex-split-agent") / "config.yaml", agent / "config.yaml")
            else:
                (agent / "agent.yaml").write_text(f"""name: {AGENT}
description: Disposable test builder.
instructions: Use developer tools to complete this synthetic edit.
executor:
  harness: goose
  model: test-model
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
  env_passthrough: [OPENAI_HOST, OPENAI_BASE_PATH, OPENAI_API_KEY]
""")
            relay = root / "relay.py"
            relay.write_text(RELAY)
            relay_socket = root / "omni.sock"
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            base_url = f"http://127.0.0.1:{port}"
            password = secrets.token_urlsafe(39)
            server_env = {
                "PATH": os.environ["PATH"], "HOME": str(root), "PYTHONPATH": str(plugins),
                "OMNIGENT_AUTH_PROVIDER": "accounts", "OMNIGENT_TELEMETRY_ENABLED": "0",
                "OMNIGENT_ACCOUNTS_BASE_URL": base_url,
                "OMNIGENT_ACCOUNTS_COOKIE_SECRET": secrets.token_hex(32),
                "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": "admin",
                "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": password,
                "OMNIGENT_ADMIN_CREDENTIALS_PATH": str(root / "admin-credentials"),
                "OMNIGENT_CONFIG_HOME": str(root / "config"),
                "OMNIGENT_DATA_DIR": str(root / "data"),
            }
            if board_origin:
                server_env.update(
                    OMNIGENT_FACTORY_OWNER="admin", OMNIGENT_FACTORY_PUBLIC_ORIGIN=base_url,
                    OMNIGENT_FACTORY_API_ORIGIN=board_origin, OMNIGENT_FACTORY_API_USER=board_user,
                    OMNIGENT_FACTORY_API_PASSWORD=board_password,
                )
            if web_dist:
                server_env["OMNIGENT_WEB_UI_DIST"] = str(Path(web_dist).resolve(strict=True))

            if live_codex:
                network_context = _codex_subscription_control_network(docker, split_subscription["account_network"], nonce)
            elif mocked_codex:
                network_context = _codex_fixture_networks(docker, root, worker_user, split_gateway, nonce)
            else:
                network_context = model_network(docker_host, controller_flow=controller_flow)
            with network_context as network_scope:
                network, account_network = network_scope if split else (network_scope, None)
                config = root / "sandbox.yaml"
                live_options = {"split_subscriptions": split_subscription["subscriptions"]} if live_codex else {}
                config.write_text(json.dumps(_managed_config(
                    spool, worker_image, network, docker_host, worker_user, split_models,
                    account_network=account_network, **live_options,
                )))
                if live_codex:
                    config.chmod(0o600)
                server_cmd = [
                    str(omni), "server", "--host", "127.0.0.1", "--port", str(port), "--no-open",
                    "--config", str(config), "--agent", str(agent),
                ]
                with (root / "server.log").open("w+") as log, _process(
                    server_cmd, cwd=root, env=server_env, stdout=log, stderr=log,
                ) as server, _process(
                    [sys.executable, str(relay), "host", str(relay_socket), str(port)],
                ) as local_relay:
                    try:
                        _ready(relay_socket.exists, "Private Omnigent relay socket", local_relay, 10)
                        _command([
                            *docker, "run", "-d", "--name", sidecar, "--pull", "never",
                            "--network", network, "--network-alias", "omnigent",
                            "--user", worker_user, "--read-only", "--cap-drop", "ALL",
                            "--security-opt", "no-new-privileges",
                            "--mount", f"type=bind,src={relay},dst=/relay.py,readonly",
                            "--mount", f"type=bind,src={relay_socket},dst=/omni.sock,readonly",
                            BASE_IMAGE, "python", "/relay.py", "worker", "/omni.sock",
                        ])
                        token, agent_id = _fixture_login(base_url, password, server, SPLIT_AGENT if split else AGENT)
                        yield ManagedWorkerFixture(root, base_url, agent_id, spool, network, worker_image, token,
                                                   password, split_codex=split, account_network=account_network)
                    except Exception:
                        if live_codex:
                            print("Disposable subscription acceptance failed. Private server logs were omitted.",
                                  file=sys.stderr)
                        else:
                            logs = [
                                line for logfile in (root / "data/logs/server").glob("*.log")
                                for line in logfile.read_text(errors="replace").splitlines()
                                if "GET /v1/sessions" not in line and "GET /v1/info" not in line
                            ]
                            startup = (root / "server.log").read_text(errors="replace")
                            message = startup[-2000:] + "\n".join(logs[-65:])
                            print(message.replace(password, "[fixture password]"), file=sys.stderr)
                        raise
                    finally:
                        try:
                            for host_id in control.owned_hosts():
                                control.fence(host_id)
                        finally:
                            _command([*docker, "rm", "-f", sidecar], check=False)
        finally:
            if not split:
                _command([*docker, "image", "rm", tag], check=False)


def main():
    from factory.omnigent_runner import OmnigentRunner

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--omni", required=True, type=Path, help="CLI of the matching Omnigent installation")
    parser.add_argument("--image", default=IMAGE, help="Preloaded pinned worker image tag")
    parser.add_argument("--docker-host", default=os.environ.get("FACTORY_DOCKER_HOST"))
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    docker = ["docker"] + (["--host", args.docker_host] if args.docker_host else [])

    with managed_worker_fixture(args.omni, args.image, docker_host=args.docker_host, scratch=args.scratch) as fixture:
        with patch.dict(os.environ, {"FACTORY_OMNIGENT_API_TOKEN": fixture.auth_token}):
            live = SimpleNamespace(repository="fixture/repository", repo_path=fixture.root / "controller/repository",
                                   timeout=125, docker=docker)
            runner = OmnigentRunner(fixture.config, live)
            workspace = fixture.root / "controller/workspace"
            workspace.mkdir(parents=True)
            (workspace / ".git").mkdir()
            source = workspace / "orders.py"
            source.write_text(BASE)
            sessions = []
            result = runner.build(workspace, "Use developer tools to handle missing items in orders.py.",
                                  lambda: False, on_session=sessions.append)
            if (
                source.read_text() != CANDIDATE or not (workspace / ".git").is_dir()
                or sessions != [result["session_url"]] or any(fixture.spool.iterdir())
            ):
                raise RuntimeError("Managed build did not return the expected sealed candidate")
            print("Omnigent managed session, real Goose edit, Docker fence, and sealed artifact handback passed.")


if __name__ == "__main__":
    main()
