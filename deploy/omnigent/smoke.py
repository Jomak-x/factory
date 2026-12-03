"""Exercise the production worker relay against an isolated local HTTP/WebSocket fixture."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_network
import json
import os
from pathlib import Path
import secrets
from shlex import join
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

from deploy.smoke import BASE_IMAGE, fixture_container_user, model_network

RELAY = Path(__file__).with_name("relay.sh")
PROXYD = "/usr/lib/systemd/systemd-socket-proxyd"
SOURCE = Path(__file__).resolve().parents[2]
WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_TEXT = b"Omnigent socket fixture"

WORKER_PROBE = r"""
import socket
from urllib.request import ProxyHandler, build_opener

opener = build_opener(ProxyHandler({}))
with opener.open('http://omnigent:6767/v1/info', timeout=5) as http:
    assert http.status == 200 and http.read() == b'{"fixture":"private-omnigent"}'

with socket.create_connection(('omnigent', 6767), timeout=5) as conn:
    conn.sendall(
        b'GET /fixture/ws HTTP/1.1\r\nHost: omnigent:6767\r\n'
        b'Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n'
        b'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n'
    )
    with conn.makefile('rb') as stream:
        assert stream.readline().startswith(b'HTTP/1.1 101'), 'WebSocket upgrade failed'
        for _ in range(50):
            header = stream.readline()
            assert header, 'WebSocket response ended before the header terminator'
            if header == b'\r\n':
                break
        else:
            raise AssertionError('WebSocket response exceeded the fixture header limit')
        assert stream.read(2) == bytes([0x81, len(b'Omnigent socket fixture')])
        assert stream.read(len(b'Omnigent socket fixture')) == b'Omnigent socket fixture'
print('Isolated worker reached the fixed Omnigent HTTP and WebSocket upstream.')
"""


class Fixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/v1/info":
            body = b'{"fixture":"private-omnigent"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/fixture/ws" or self.headers.get("Upgrade") != "websocket":
            self.send_error(404)
            return
        key = (self.headers["Sec-WebSocket-Key"] + WS_MAGIC).encode()
        accept = base64.b64encode(hashlib.sha1(key).digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.write(bytes([0x81, len(WS_TEXT)]) + WS_TEXT)
        self.close_connection = True


@contextmanager
def process(*args, env=None):
    with subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()


def split_startup_config(root, docker, docker_host, network, worker_user):
    def inspect(*args):
        return subprocess.check_output([*docker, *args], text=True, timeout=10).strip()

    image = inspect("image", "inspect", "--format", "{{.Id}}", BASE_IMAGE)
    entries = json.loads(inspect("network", "inspect", "--format", "{{json .IPAM.Config}}", network))
    subnet = next(ip_network(item["Subnet"]) for item in entries if ":" not in item["Subnet"])
    key = root / "unused-fixture-app-key"
    key.touch(mode=0o600)
    spool = root / "spool"
    credentials = root / "credentials"
    for directory in (spool, credentials):
        directory.mkdir(mode=0o700)
    return {
        "live": {
            "repository": "fixture/repository", "github_app_id": "1", "github_installation_id": "2",
            "github_private_key_file": str(key), "verifier_image": image,
            "checks": [{"name": "fixture", "command": ["true"]}],
            "docker_host": docker_host, "docker_user": worker_user,
            "omnigent": {"url": "http://127.0.0.1:3010", "ui_url": "https://fixture.invalid", "agent_id": "fixture-agent",
                         "spool": str(spool), "split_codex": "subscription"},
        },
        "accounts": {
            "default": "codex", "routes": [{
                "id": "codex", "label": "Fixture Codex", "kind": "subscription", "agent_id": "fixture-agent",
                "workspace_id": "fixture-workspace", "user_id": "fixture-user",
                "codex_broker": {
                    "credential_directory": str(credentials), "image": image, "network": network,
                    "egress_proxy": f"http://{subnet.network_address + 5}:3128", "overage_disabled": True,
                },
            }],
        },
    }


def check_startup(root, docker, docker_host, network, env, *, systemd):
    config = root / "live.json"
    legacy = json.dumps({"live": {"omnigent": {}}})
    env = {
        **env, "FACTORY_CONFIG": str(config), "FACTORY_DATA": str(root / "data"),
        "FACTORY_OMNIGENT_API_TOKEN": "factory-static-fixture",
    }
    entrypoint = [sys.executable, "-m", "deploy.omnigent.startup"]

    def startup(check=True):
        command = entrypoint
        if systemd:
            variables = [
                f"--setenv={key}={value}" for key, value in env.items()
                if key.startswith("FACTORY_") or key in {"DOCKER_CONFIG", "PATH", "PYTHONPATH"}
            ]
            command = [
                "systemd-run", "--user", "--wait", "--collect", "--pipe", "--quiet", "--service-type=oneshot",
                f"--unit=factory-startup-smoke-{secrets.token_hex(6)}",
                f"--property=WorkingDirectory={SOURCE}", f"--property=ExecStartPre={join(entrypoint)}",
                "--property=NoNewPrivileges=true", "--property=UMask=0077",
                *variables, "/usr/bin/true",
            ]
        return subprocess.run(command, cwd=SOURCE, env=env, timeout=50, check=check,
                              capture_output=not check, text=True).returncode

    config.write_text(legacy)
    startup()
    env["FACTORY_OMNI_MODEL_ID"] = "missing-model"
    if startup(check=False) == 0:
        raise RuntimeError("The legacy startup accepted an unadvertised model")

    worker_user = env.get("FACTORY_OMNI_RELAY_USER") or fixture_container_user(docker_host)
    config.write_text(json.dumps(split_startup_config(root, docker, docker_host, network, worker_user)))
    del env["FACTORY_OMNI_MODEL_ID"]
    env["FACTORY_OMNI_MODEL_ORIGIN"] = "invalid-model-origin"
    startup()
    config.write_text(legacy)
    if startup(check=False) == 0:
        raise RuntimeError("Startup did not return to the legacy gateway contract")
    print("Startup selected and rechecked both private configuration contracts.")


def smoke(scratch, *, systemd=False):
    docker_host = os.getenv("FACTORY_DOCKER_HOST")
    docker = ["docker", "--host", docker_host] if docker_host else ["docker"]
    with TemporaryDirectory(prefix="factory-relay-smoke-", dir=scratch) as directory:
        socket_path = Path(directory) / "relay.sock"
        with model_network(docker_host) as network, ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            omni = f"127.0.0.1:{server.server_port}"
            env = {
                **{key: value for key, value in os.environ.items() if not key.startswith("FACTORY_")},
                "FACTORY_OMNI_RELAY_SOCKET": str(socket_path), "FACTORY_OMNI_RELAY_NETWORK": network,
                "FACTORY_OMNI_RELAY_NAME": f"factory-relay-smoke-{secrets.token_hex(6)}",
                "FACTORY_OMNI_LOOPBACK": f"http://{omni}", "FACTORY_OMNI_MODEL_ORIGIN": "http://mock:9080",
                "FACTORY_OMNI_MODEL_ID": "test-model",
            }
            for key in ("FACTORY_DOCKER_HOST", "FACTORY_OMNI_RELAY_USER"):
                if key in os.environ:
                    env[key] = os.environ[key]

            def relay(action, check=True):
                return subprocess.run([RELAY, action], env=env, timeout=50, check=check,
                                      capture_output=not check, text=True)

            try:
                relay("wait-server")
                with process("systemd-socket-activate", "--listen", str(socket_path), PROXYD, omni) as socket_proxy:
                    for _ in range(50):
                        if socket_path.is_socket() or socket_proxy.poll() is not None:
                            break
                        time.sleep(0.1)
                    socket_path.chmod(0o644)
                    if relay("preflight", check=False).returncode == 0:
                        raise RuntimeError("Preflight accepted a socket readable by other users")
                    socket_path.chmod(0o600)
                    relay("preflight")
                    with process(RELAY, "run", env=env):
                        try:
                            relay("wait")
                            check_startup(Path(directory), docker, docker_host, network, env, systemd=systemd)
                            subprocess.run([*docker, "run", "--rm", "--network", network, BASE_IMAGE,
                                            "python", "-c", WORKER_PROBE], check=True, timeout=25)
                        finally:
                            relay("stop")
            except subprocess.CalledProcessError as error:
                raise RuntimeError(f"Relay smoke command exited with status {error.returncode}") from None
            finally:
                server.shutdown()
                thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--systemd", action="store_true", help="Exercise startup in disposable user services")
    args = parser.parse_args()
    smoke(args.scratch, systemd=args.systemd)


if __name__ == "__main__":
    main()
