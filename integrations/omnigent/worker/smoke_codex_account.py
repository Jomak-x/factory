"""Exercise the real Codex account gate inside a network-disabled fixture."""

import argparse
from base64 import urlsafe_b64encode
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.parse import urlsplit

from omnigent_factory_extension.codex_split_appserver import (
    CodexAccountExpectation, CodexAccountPreflightFailed, CodexSplitAppServer,
)


VERSION = "codex-cli 0.172.0"
OFFICIAL_FIXTURE_REVISION = "3d86e43b075adeba2193ec5c22ac92f55afd82e6"
MODEL_SHA256 = "331a78838e7f01185da938a3289ca9744abfd8085facaa7774701f118f56f006"
WORKSPACE_ID = "fixture-account-gate-workspace"
USER_ID = "fixture-account-gate-user"
ENVIRONMENT = "factory-account-gate"
THRESHOLD = 80
CASES = {
    "included_low": (29, WORKSPACE_ID, USER_ID, WORKSPACE_ID, "started"),
    "included_high": (80, WORKSPACE_ID, USER_ID, WORKSPACE_ID, "quota"),
    "usage_unreported": (None, WORKSPACE_ID, USER_ID, WORKSPACE_ID, "quota_unknown"),
    "workspace_mismatch": (29, "fixture-other-workspace", USER_ID, WORKSPACE_ID, "authorization"),
    "user_mismatch": (29, WORKSPACE_ID, "fixture-other-user", WORKSPACE_ID, "authorization"),
    "usage_workspace_mismatch": (29, WORKSPACE_ID, USER_ID, "fixture-other-workspace", "authorization"),
}
PREFIXES = ("/api/codex", "/backend-api/wham")


def jwt_part(payload):
    return urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def write_auth(auth_home):
    # Mirrors the pinned upstream AppServer test fixture. The unsigned tokens
    # describe only synthetic identities and stay in a network-disabled container.
    claims = {
        "email": "factory-fixture@example.test",
        "exp": int(time.time()) + 3600,
        "https://api.openai.com/auth": {
            "chatgpt_plan_type": "pro",
            "chatgpt_user_id": USER_ID,
            "chatgpt_account_id": WORKSPACE_ID,
        },
    }
    token = ".".join((
        jwt_part(b'{"alg":"none","typ":"JWT"}'),
        jwt_part(json.dumps(claims).encode()),
        jwt_part(b"synthetic-fixture-signature"),
    ))
    path = auth_home / "auth.json"
    path.touch(mode=0o600, exist_ok=False)
    path.write_text(json.dumps({
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": token, "access_token": token,
            "refresh_token": "synthetic-fixture-refresh", "account_id": WORKSPACE_ID,
        },
        "last_refresh": datetime.now(timezone.utc).isoformat(),
    }))
    return token


def configure(auth_home, binary, models, origin):
    (auth_home / "config.toml").write_text(
        'model = "gpt-6.2-sol"\n'
        f"model_catalog_json = {json.dumps(str(models))}\n"
        f"chatgpt_base_url = {json.dumps(origin + '/backend-api')}\n"
        'cli_auth_credentials_store = "file"\n'
        'approval_policy = "never"\n'
        '[shell_environment_policy]\ninherit = "none"\n'
    )
    (auth_home / "environments.toml").write_text(
        f'include_local = false\ndefault = "{ENVIRONMENT}"\n'
        f'[[environments]]\nid = "{ENVIRONMENT}"\n'
        f"program = {json.dumps(str(binary))}\n"
        'args = ["exec-server", "--listen", "stdio"]\ninitialize_timeout_sec = 10\n'
    )


def usage_reply(used, reported_workspace):
    limits = {"allowed": True, "limit_reached": False}
    if used is not None:
        limits["primary_window"] = {
            "used_percent": used, "limit_window_seconds": 3600,
            "reset_after_seconds": 120, "reset_at": int(time.time()) + 120,
        }
    return {
        "account_id": reported_workspace, "user_id": USER_ID, "plan_type": "pro",
        "rate_limit": limits,
    }


def build_mock(used, reported_workspace, token, calls):
    class MockBackend(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def log(self, kind, body, status=200):
            calls[kind] += 1
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in {prefix + "/accounts/check" for prefix in PREFIXES}:
                self.log("account_routing", {"accounts": [{
                    "id": WORKSPACE_ID, "workspace_backend_origin": "https://chatgpt.com",
                    "account_routing_override": "NO_CONSTRAINT",
                }]})
            elif path in {prefix + "/usage" for prefix in PREFIXES}:
                if (self.headers.get("Authorization") != f"Bearer {token}"
                        or self.headers.get("ChatGPT-Account-Id") != WORKSPACE_ID):
                    self.log("unexpected_auth", {}, 401)
                    return
                self.log("usage", usage_reply(used, reported_workspace))
            elif path in {prefix + "/rate-limit-reset-credits" for prefix in PREFIXES}:
                self.log("reset_credits", {"credits": [], "available_count": 0, "total_earned_count": 0})
            else:
                self.log("other_http", {}, 404)

        def do_POST(self):
            self.log("model_or_tool_http", {}, 403)

    return ThreadingHTTPServer(("127.0.0.1", 0), MockBackend)


class ObservedAppServer(CodexSplitAppServer):
    def __init__(self, process, expectation, calls):
        super().__init__(process, ENVIRONMENT, timeout=24, account_expectation=expectation)
        self.calls = calls

    def _request(self, method, *args, **kwargs):
        self.calls.append((self.process.pid, method))
        return super()._request(method, *args, **kwargs)


def test_case(name, binary, models):
    used, workspace, user, reported_workspace, expected = CASES[name]
    with TemporaryDirectory(prefix="factory-account-smoke-", dir="/tmp") as temporary:
        auth_home = Path(temporary)
        token = write_auth(auth_home)
        http_calls = Counter()
        server = build_mock(used, reported_workspace, token, http_calls)
        origin = f"http://127.0.0.1:{server.server_port}"
        configure(auth_home, binary, models, origin)
        serving = Thread(target=server.serve_forever, daemon=True)
        serving.start()
        rpc_calls = []
        try:
            with subprocess.Popen(
                [str(binary), "app-server", "--listen", "stdio://"], cwd="/workspace",
                env={"PATH": "/opt/factory-codex/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                     "CODEX_HOME": str(auth_home), "HOME": str(auth_home)},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
            ) as process:
                expectation = CodexAccountExpectation(workspace, user, THRESHOLD)
                with ObservedAppServer(process, expectation, rpc_calls) as app_server:
                    try:
                        started = bool(app_server.start())
                    except CodexAccountPreflightFailed as error:
                        started, outcome = False, error.code
                    else:
                        outcome = "started" if started else "invalid_thread"
                process_exited = process.poll() is not None
        finally:
            server.shutdown()
            server.server_close()
            serving.join(timeout=5)

    methods = [method for _, method in rpc_calls]
    expected_methods = ["initialize", "account/read"]
    if name not in {"workspace_mismatch", "user_mismatch"}:
        expected_methods.append("account/rateLimits/read")
    if expected == "started":
        expected_methods.append("thread/start")
    result = {
        "outcome": outcome,
        "rpc_methods": methods,
        "same_app_server_process": len({pid for pid, _ in rpc_calls}) == 1,
        "thread_started": started,
        "usage_http_requests": http_calls["usage"],
        "model_or_tool_http_requests": http_calls["model_or_tool_http"],
        "process_closed": process_exited,
    }
    if (
        outcome != expected or methods != expected_methods
        or not result["same_app_server_process"] or not process_exited
        or http_calls["usage"] != int("account/rateLimits/read" in expected_methods)
        or http_calls["unexpected_auth"] or http_calls["model_or_tool_http"]
    ):
        raise RuntimeError(f"{name} failed its account-gate assertions: {json.dumps(result)}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", required=True, type=Path, help="Pinned fixture model catalog")
    parser.add_argument("--codex", type=Path, default=Path("/opt/factory-codex/bin/codex"))
    parser.add_argument("--only", choices=CASES)
    args = parser.parse_args()
    if socket.if_nameindex() != [(1, "lo")]:
        raise RuntimeError("Run this probe in a network-none container")
    if sha256(args.models.read_bytes()).hexdigest() != MODEL_SHA256:
        raise ValueError("Use the pinned single-model fixture catalog")
    version = subprocess.run(
        [str(args.codex), "--version"], capture_output=True, text=True, timeout=8, check=True,
    ).stdout.strip()
    if version != VERSION:
        raise ValueError("Use the exact pinned Codex binary")
    cases = (args.only,) if args.only else CASES
    print(json.dumps({
        "fixture": True,
        "network": "loopback_only",
        "codex_version": version,
        "upstream_auth_fixture_commit": OFFICIAL_FIXTURE_REVISION,
        "pause_at_used_percent": THRESHOLD,
        "cases": {name: test_case(name, args.codex, args.models) for name in cases},
    }, indent=2))


if __name__ == "__main__":
    main()
