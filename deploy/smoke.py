"""Test one private deployment with pinned containers and a local fake model."""
import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


BASE_IMAGE = "python@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89"
RED_MARKER = "FACTORY_BASE_FAILURE: missing order item list"
CHALLENGE = "The candidate must return zero for a missing order."


class MockModel(BaseHTTPRequestHandler):
    controller_flow = False

    def log_message(self, *_):
        pass

    def do_GET(self):
        return self.send_json({
            "object": "list",
            "data": [{"id": "test-model", "object": "model", "created": 0, "owned_by": "test"}],
        })

    def send_json(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = payload["messages"]
        names = [x.get("function", {}).get("name") for x in payload.get("tools", [])]
        prompt = "".join(str(x.get("content", "")) for x in messages if x.get("role") == "user")
        message = {"role": "assistant"}
        finish = "stop"
        if self.controller_flow and "propose a scoped software plan" in prompt:
            message["content"] = json.dumps({"tasks": [{
                "key": "orders", "title": "Handle an empty order",
                "description": "Accept a missing item list while preserving existing totals.", "depends": [],
            }]})
        elif "Independently review" in prompt:
            verdict = {"verdict": "accept", "finding": "The fixture passes its pinned checks."}
            if self.controller_flow and '"passed": false' in prompt:
                verdict = {"verdict": "challenge", "finding": CHALLENGE, "check": 0}
            message["content"] = json.dumps(verdict)
        elif "shell" in names and not any(x.get("role") == "tool" for x in messages):
            old, new = "sum(items)", "sum(items or [])"
            if self.controller_flow:
                if CHALLENGE in prompt:
                    old = "sum(items or []) + 1"
                else:
                    new = "sum(items or []) + 1"
            command = ('python -c "from pathlib import Path; p=Path(\'orders.py\'); '
                       f'p.write_text(p.read_text().replace({old!r}, {new!r}))"')
            message["tool_calls"] = [{
                "id": "call_orders", "type": "function",
                "function": {"name": "shell", "arguments": json.dumps({"command": command})},
            }]
            finish = "tool_calls"
        else:
            message["content"] = '{"rebuttal":"The independent fixture can now check the revised calculation."}'
        usage = {"prompt_tokens": 6, "completion_tokens": 3, "total_tokens": 9}
        envelope = {"id": "factory-smoke", "created": int(time.time()), "model": "test-model"}
        if not payload.get("stream"):
            self.send_json({**envelope, "object": "chat.completion", "usage": usage,
                            "choices": [{"index": 0, "message": message, "finish_reason": finish}]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if "tool_calls" in message:
            message["tool_calls"][0]["index"] = 0
        for delta, reason in ((message, None), ({}, finish)):
            chunk = {**envelope, "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
            if reason:
                chunk["usage"] = usage
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


@contextmanager
def controller(data, log):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = os.environ.copy()
    for name in ("FACTORY_CONFIG", "FACTORY_STAGE_TOKEN", "OTEL_EXPORTER_OTLP_ENDPOINT",
                 "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        env.pop(name, None)
    env.update(FACTORY_DATA=str(data), FACTORY_PASSWORD=secrets.token_urlsafe(32))
    server = [sys.executable, "-m", "uvicorn", "factory.app:app", "--host", "127.0.0.1", "--port",
              str(port), "--workers", "1", "--no-proxy-headers", "--no-access-log"]
    http = build_opener(ProxyHandler({}))
    with log.open("w+") as logs, subprocess.Popen(server, env=env, stdout=logs, stderr=logs) as proc:
        try:
            url = f"http://127.0.0.1:{port}"
            for _ in range(100):
                if proc.poll() is not None:
                    logs.seek(0)
                    raise RuntimeError(logs.read()[-2000:])
                try:
                    with http.open(f"{url}/healthz", timeout=1) as response:
                        assert json.load(response) == {"ok": True}
                except (URLError, TimeoutError):
                    time.sleep(0.05)
                else:
                    break
            else:
                raise RuntimeError("Loopback controller did not become healthy")
            try:
                http.open(Request(f"{url}/api/state"), timeout=1)
            except HTTPError as error:
                if error.code != 401:
                    raise
            else:
                raise RuntimeError("Dashboard API did not require authentication")
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()


@contextmanager
def model_network(docker_host, controller_flow=False):
    docker = ["docker"] + (["--host", docker_host] if docker_host else [])
    nonce = secrets.token_hex(6)
    network = f"factory-smoke-{nonce}"
    gateway = f"factory-smoke-gateway-{nonce}"

    def docker_call(*args, check=True):
        return subprocess.run([*docker, *args], capture_output=True, timeout=30, check=check, text=True)

    docker_call("network", "create", "--internal", "--opt",
                "com.docker.network.bridge.gateway_mode_ipv4=isolated", network)
    try:
        fixture_readonly = f"type=bind,src={Path(__file__).resolve()},dst=/fixture.py,readonly"
        docker_call("run", "-d", "--name", gateway, "--network", network, "--network-alias", "mock",
                    "--user", fixture_container_user(docker_host), "--mount", fixture_readonly,
                    BASE_IMAGE, "python", "/fixture.py", "gateway-controller" if controller_flow else "gateway")
        yield network
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Docker smoke failed with status {error.returncode}: {error.stderr[:500]}") from None
    finally:
        docker_call("rm", "-f", gateway, check=False)
        docker_call("network", "rm", network, check=False)


def fixture_container_user(docker_host):
    """Match mode-600 fixture files to their owner in the daemon's user namespace."""
    docker = ["docker"] + (["--host", docker_host] if docker_host else [])
    result = subprocess.run(
        [*docker, "info", "--format", "{{json .SecurityOptions}}"],
        capture_output=True, check=True, text=True, timeout=10,
    )
    if "name=rootless" in (json.loads(result.stdout) or []):
        return "0:0"
    return f"{os.getuid()}:{os.getgid()}"


def fake_config(root, image_config, docker_host, network):
    key = root / "unused-test-key"
    key.touch(mode=0o600)
    images = json.loads(image_config.read_text())
    return {
        "goose_image": images["goose_image"], "verifier_image": images["verifier_image"],
        "repository": "example/demo", "github_app_id": "1", "github_installation_id": "1",
        "github_private_key_file": str(key), "docker_host": docker_host,
        "docker_user": fixture_container_user(docker_host),
        "goose_network": network, "goose_model": "test-model", "goose_gateway": "http://mock:9080",
        "checks": [
            {"name": "orders", "command": ["python", "/opt/factory-checks/verify_orders.py"],
             "base_failure_contains": RED_MARKER},
            {"name": "isolation", "command": [
                "python", "-c", "import socket; from pathlib import Path; "
                'assert socket.if_nameindex() == [(1, "lo")]; assert not Path(".git").exists()',
            ]},
        ],
        "runner_timeout_seconds": 30,
    }


def dry_run(image_config, scratch, docker_host):
    from factory.live import FactoryLive
    from deploy.manage import backup, preflight, restore

    with tempfile.TemporaryDirectory(prefix="factory-deploy-smoke-", dir=scratch) as tmp:
        root = Path(tmp)
        data = root / "data"
        archive = root / "backup.tar.gz"
        with controller(data, root / "controller.log"):
            try:
                backup(data, archive)
            except RuntimeError as error:
                if "Stop the Factory controller" not in str(error):
                    raise
            else:
                raise RuntimeError("Backup proceeded while the controller lock was held")
        backup(data, archive)
        restored = root / "restored"
        restore(archive, restored)
        with controller(restored, root / "restored.log"):
            pass
        print("Loopback app, dashboard authentication, backup lock, and restore passed")

        with model_network(docker_host) as network:
            config = fake_config(root, image_config, docker_host, network)
            live_path = root / "smoke-live.json"
            live_path.write_text(json.dumps({"live": config}))
            preflight(live_path, data, False)
            candidate = root / "candidate"
            candidate.mkdir()
            (candidate / ".git").mkdir()
            (candidate / "orders.py").write_text("def total(items):\n    return sum(items)\n")
            live = FactoryLive(config, root / "mirror")
            task = {"title": "Handle a missing order"}
            should_stop = lambda: False
            before, before_isolation = live.verify(candidate, task, should_stop)
            if before["code"] == 0 or config["checks"][0]["base_failure_contains"] not in before["output"]:
                raise RuntimeError(f"The base failed for the wrong reason: {before}")
            response = live.build(candidate, task, "Use the developer tools to update the fixture", should_stop)
            if not response.get("rebuttal"):
                raise RuntimeError("Goose did not return the structured mock rebuttal")
            after, after_isolation = live.verify(candidate, task, should_stop)
            if any(result["code"] != 0 for result in (before_isolation, after_isolation)):
                raise RuntimeError("The independent verifier received Git metadata or a network interface")
            if after["code"] != 0 or "sum(items or [])" not in (candidate / "orders.py").read_text():
                raise RuntimeError(f"The independent verifier rejected the mock candidate: {after}")
            verdict = live.critique(candidate, task, json.dumps(after), should_stop)
            if verdict.get("verdict") != "accept":
                raise RuntimeError(f"Unexpected reviewer response: {verdict}")
            print("Real Goose tool call, structured review and red-to-green offline verification passed")


def main():
    if sys.argv[1:] in (["gateway"], ["gateway-controller"]):
        MockModel.controller_flow = sys.argv[1] == "gateway-controller"
        ThreadingHTTPServer(("0.0.0.0", 9080), MockModel).serve_forever()
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", required=True, type=Path)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    dry_run(args.images, args.scratch, os.environ.get("FACTORY_DOCKER_HOST"))


if __name__ == "__main__":
    main()
