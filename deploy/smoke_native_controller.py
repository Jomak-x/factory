"""Exercise Omnigent chat handoff, native workers, verifier and publisher together.

The model endpoint and forge are disposable fixtures. Omnigent, Goose, Git,
Docker, the Factory controller and the authenticated chat bridge are real.
"""
import argparse
import os
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import uvicorn

from deploy.smoke import CHALLENGE, RED_MARKER, fake_config
from deploy.smoke_live_controller import LocalForge, require, seed
from factory.live import FactoryLive
from integrations.omnigent.worker.smoke import managed_worker_fixture


@contextmanager
def controller_server(listener, root, fixture, images, password, stage_token, docker_host, *, accounts=None,
                      otlp_endpoint="", otlp_headers="", forge=None, configure_checks=None):
    class LocalForgeLive(FactoryLive):
        def __init__(self, config, repo_path):
            super().__init__(config, repo_path)
            self.github = LocalForge(root) if forge is None else forge
            self.remote = str(self.github.remote)

    config = fake_config(root, images, docker_host, fixture.network)
    if configure_checks:
        configure_checks(config["checks"])
    config["runner_timeout_seconds"] = 90
    config["omnigent"] = {**fixture.config, "timeout_seconds": 180}
    app_config = {"live": config}
    if accounts is not None:
        for key in ("goose_image", "goose_network", "goose_model", "goose_gateway"):
            config.pop(key)
        config["omnigent"]["split_codex"] = "subscription"
        app_config["accounts"] = accounts
    settings = {"FACTORY_CONFIG": "", "FACTORY_PASSWORD": password, "FACTORY_USER": "factory",
                "FACTORY_STAGE_TOKEN": stage_token, "FACTORY_OMNIGENT_API_TOKEN": fixture.auth_token,
                "OTEL_EXPORTER_OTLP_ENDPOINT": "", "OTEL_EXPORTER_OTLP_HEADERS": "",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": otlp_endpoint, "OTEL_EXPORTER_OTLP_TRACES_HEADERS": otlp_headers}
    with patch.dict(os.environ, settings), patch("factory.live.FactoryLive", LocalForgeLive):
        from factory.app import make_app

        app = make_app(root=root / "controller-data", config=app_config, fixture_model=accounts is None)
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            until = time.monotonic() + 30
            while not server.started:
                require(thread.is_alive() and time.monotonic() < until, "Factory controller did not become ready")
                time.sleep(0.05)
            yield app.state.service
        finally:
            server.should_exit = True
            thread.join(timeout=180)
            require(not thread.is_alive(), "Factory controller did not stop cleanly")


def perform_work(board, staging, token, source_agent, *, approve_in_chat=None, expect_reviewer_sessions=False,
                 on_account_pause=None, expected_builder_sessions=2, stage_in_chat=None):
    def invoke(operation, body=None, resource=None, expected=200):
        payload = {"operation": operation}
        if body is not None:
            payload["body"] = body
        if resource is not None:
            payload["id"] = resource
        response = board.post("/v1/extensions/factory-board", json=payload)
        require(response.status_code == expected, f"{operation} returned HTTP {response.status_code}: {response.text[:500]}")
        return response.json()

    request = {"title": "Protect order totals", "goal": "Handle missing items while preserving regular totals.",
               "mode": "pr", "max_tasks": 1, "max_rounds": 2}
    proposed = invoke("suggest", request)
    require([task["key"] for task in proposed["tasks"]] == ["orders"], "Native planning returned unexpected tasks")
    created = board.post("/v1/sessions", json={
        "agent_id": source_agent, "title": "Order totals planning", "host_type": "external",
    })
    require(created.is_success, f"Could not create the original Omnigent chat: {created.status_code} {created.text[:450]}")
    source_chat = created.json()["id"]
    chat_path = f"/v1/extensions/factory-chat/{source_chat}"

    def chat(action, **fields):
        response = board.post(chat_path, json={"action": action, **fields},
                              headers={"X-Omnigent-Factory-Chat": "1"})
        require(response.is_success, f"Chat {action} returned {response.status_code}: {response.text[:430]}")
        return response.json()

    headers = {"Authorization": f"Bearer {token}"}
    if stage_in_chat:
        staged = stage_in_chat(source_chat, request)
    else:
        response = staging.post("/api/stage", json={
            **request, "tasks": proposed["tasks"], "source_session": source_chat,
        }, headers=headers)
        response.raise_for_status()
        staged = response.json()
    held = chat("state")["projects"][0]
    require(held["id"] == staged["id"] and held["status"] == "planning" and not held["tasks"][0]["run"],
            "The staged project dispatched before Omnigent approval")
    require(held["chat_snapshot"]["base_sha"], "The original chat did not show the pinned approval base")
    approval = {"action": "approve", "revision": staged["revision"]}
    response = staging.post(f"/api/projects/{staged['id']}/action", json=approval, headers=headers)
    require(response.status_code == 401, "The staging credential obtained operator approval rights")
    if approve_in_chat is None:
        chat("send", project_id=staged["id"], revision=staged["revision"])
    else:
        approve_in_chat(source_chat)
    deadline = time.monotonic() + 420
    checkpoint_run_id = None
    while time.monotonic() < deadline:
        project = chat("state")["projects"][0]
        run = project["tasks"][0]["run"]
        if run and run["state"] == "needs_you" and on_account_pause and checkpoint_run_id is None:
            checkpoint_run_id = run["id"]
            on_account_pause(source_chat, project, run)
            continue
        if run and run["state"] in {"draft", "needs_you", "cancelled"}:
            break
        time.sleep(1)
    else:
        raise RuntimeError("The native build and review loop did not settle")
    require(run["state"] == "draft", f"Native run stopped before publishing: {run.get('error')}")
    if on_account_pause:
        require(run["id"] == checkpoint_run_id, "The fixture did not resume the same paused run")
    detail = invoke("getRun", resource=run["id"])
    evidence = detail["events"]
    sessions = [event["data"] for event in evidence if event["kind"] == "session"]
    builder_urls = [session["url"] for session in sessions if session.get("role", "builder") == "builder"]
    reviewer_urls = [session["url"] for session in sessions if session.get("role") == "reviewer"]
    require(len(set(builder_urls)) == expected_builder_sessions, "Unexpected number of native Omnigent build sessions")
    if expect_reviewer_sessions:
        require(len(set(reviewer_urls)) == 2 and not set(builder_urls).intersection(reviewer_urls),
                "The two independent reviews did not have distinct native Omnigent sessions")
    for url in (*builder_urls, *reviewer_urls):
        path = urlsplit(url).path
        require(path.startswith("/c/"), "The managed worker did not link an Omnigent chat")
        worker_chat = board.get(f"/v1/sessions/{path.removeprefix('/c/')}")
        require(worker_chat.is_success and worker_chat.json()["id"] == path.removeprefix("/c/"),
                "The approved operator cannot open a native worker chat")
    challenges = [event["data"] for event in evidence if event["kind"] == "challenge"]
    checks = [event["data"] for event in evidence if event["kind"] == "verification"]
    require(len(challenges) == 1 and challenges[0]["finding"] == CHALLENGE
            and challenges[0]["reproduction"]["code"] != 0, "The independent verifier did not reproduce the reviewer challenge")
    require(len(checks) == 2 and not checks[0]["passed"] and checks[1]["passed"]
            and checks[0]["candidate_sha"] != checks[1]["candidate_sha"], "Native repair did not produce a new passing candidate")
    require(all(RED_MARKER in receipt["base"][0]["output"] and receipt["base"][1]["code"] == 0
                and receipt["candidate"][1]["code"] == 0 for receipt in checks),
            "The expected base failure or isolation evidence is missing")
    draft = invoke("getDraft", resource=run["id"])
    require(draft["commit"] == checks[1]["candidate_sha"] == run["candidate_sha"], "Draft head differs from the verified SHA")
    attached = chat("sync", project_id=staged["id"], run_id=run["id"])["projects"][0]["tasks"][0]["run"]
    require(attached["pr"]["ci"] == "passed" and attached["pr"]["commit"] == draft["commit"],
            "The original chat did not show CI attached to the known draft commit")
    require(any(event["kind"] == "challenge" for event in attached["events"]),
            "The challenge did not return to the original chat")
    return draft["commit"]


def offline_launch_policy(checkout):
    """Exercise the product's launch decisions without starting model or Docker processes."""
    import asyncio
    from dataclasses import replace
    from types import SimpleNamespace

    import omnigent

    require(Path(omnigent.__file__).resolve().parent == checkout.resolve() / "omnigent",
            "Run the offline smoke with the supplied Omnigent checkout on PYTHONPATH")
    from omnigent.community.sandbox.factorydocker import FactoryDockerLauncher, ProviderConfig
    from omnigent.factory.trusted_tool_launch import (
        LABEL,
        launch_labels,
        permits_launch,
        recorded_scope,
        trusted_launch_host,
    )
    from omnigent.inner.goose_executor import GooseExecutor
    from omnigent.runner.native.orchestration import _factory_launch_args, _pi_native_launch_config
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.server.schemas import SessionCreateRequest
    from omnigent.tools.factory_orbit import ORBIT_LABEL

    owner = "owner@example.invalid"
    external = "b" * 32
    other_host = "c" * 32
    worker = "a" * 32
    session_id = "conv_fixture"
    agent_id = "agent_fixture"
    hosts = {
        host_id: SimpleNamespace(
            host_id=host_id, user_id=owner, sandbox_provider=None,
            status="online", updated_at=int(time.time()),
        )
        for host_id in (external, other_host)
    }
    state = SimpleNamespace(
        mcp_registry_auth=UnifiedAuthProvider(source="header", local_single_user=False),
        host_store=SimpleNamespace(get_host=lambda host_id: hosts.get(host_id.removeprefix("host_"))),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))

    def body(**overrides):
        return SessionCreateRequest(agent_id=agent_id, **overrides)

    def intent(harness, host_id, *, enabled, labels=None, args=None, current_host=None):
        conversation = SimpleNamespace(
            id=session_id, agent_id=agent_id, host_id=current_host or host_id,
            parent_conversation_id=None, terminal_launch_args=args,
        )
        labels = launch_labels(conversation, labels or {})
        snapshot = {"id": session_id, "terminal_launch_args": args, "labels": labels, "workspace": "/workspace"}
        if harness == "goose-native":
            async def goose_native_mode():
                transport = httpx.MockTransport(lambda _: httpx.Response(200, json=snapshot))
                async with httpx.AsyncClient(transport=transport, base_url="http://fixture.invalid") as client:
                    launch = await _pi_native_launch_config(
                        harness=harness, session_id=session_id, server_client=client
                    )
                return "auto" if launch.goose_auto_approval else "smart_approve"

            result = asyncio.run(goose_native_mode())
            require(result == ("auto" if enabled else "smart_approve"), f"{harness}: {result}")
        elif harness == "goose":
            # Supply the fixture baseline explicitly, with no ambient GOOSE_MODE=auto.
            with patch("omnigent.inner.goose_executor.clean_agent_env",
                       return_value={"GOOSE_MODE": "smart_approve"}):
                mode = "auto" if permits_launch(labels, session_id, harness) else None
                result = GooseExecutor(mode=mode)._build_spawn_env()["GOOSE_MODE"]
            require(result == ("auto" if enabled else "smart_approve"), f"{harness}: {result}")
        else:
            result = _factory_launch_args(snapshot, harness)
            full = {
                "codex-native": ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
                "claude-native": ["--permission-mode", "bypassPermissions"],
            }[harness]
            expected = full if enabled else args
            if labels.get(ORBIT_LABEL) == "orbit":
                expected = {
                    "codex-native": ["--sandbox", "read-only", "--ask-for-approval", "never"],
                    "claude-native": ["--tools", "", "--strict-mcp-config", "--setting-sources", ""],
                }[harness]
            require(result == expected, f"{harness}: expected {expected!r}, got {result!r}")
        return result

    with TemporaryDirectory(prefix="factory-launch-policy-") as spool:
        config = ProviderConfig(
            spool=Path(spool), worker_image="sha256:" + "a" * 64,
            worker_user="1000:1000", worker_network="fixture", owner=owner,
            worker_server_url="http://fixture.invalid",
        )
        launcher = FactoryDockerLauncher(config=config)
        launch_config = ManagedSandboxConfig(
            launcher_factory=lambda: launcher, provider="factorydocker",
            token_ttl_s=60, server_url="http://fixture.invalid",
        )
        state.sandbox_config = ManagedSandboxDeployment.single(launch_config)
        job = launcher.control.create(worker, expires=time.time() + 60)
        with patch.dict(os.environ, {
            "FACTORY_TRUSTED_NATIVE_OWNERS": owner,
            "FACTORY_TRUSTED_ISOLATED_HOSTS": f"host_{external}",
        }):
            for enabled in (False, True):
                with patch.dict(os.environ, {"FACTORY_TRUSTED_NATIVE_TOOLS": str(int(enabled))}):
                    normal = body(host_id=f"host_{external}", workspace="/workspace")
                    require(trusted_launch_host(request, normal, owner) == (external if enabled else None),
                            "Ordinary chat host did not match deployment opt-in")
                    require(trusted_launch_host(request, normal, "other@example.invalid") is None,
                            "Unapproved owner was granted trusted tools")
                    unknown = body(host_id=other_host, workspace="/workspace")
                    require(trusted_launch_host(request, unknown, owner) is None,
                            "Unapproved host was granted trusted tools")
                    require(trusted_launch_host(request, normal, None) is None,
                            "Unauthenticated owner was granted trusted tools")
                    for role in ("builder", "reviewer", "researcher"):
                        read_only = role != "builder"
                        launcher.control.record(job, {
                            "state": "prepared", "expires": time.time() + 60, "read_only": read_only,
                        })
                        target = body(
                            host_type="managed", host_id=worker, sandbox_provider="factorydocker",
                            labels={"factory_worker_role": role, "factory_source_chat": "conv_source"},
                        )
                        require(
                            trusted_launch_host(request, target, owner)
                            == (worker if enabled and not read_only else None),
                            f"Unexpected grant for {role}",
                        )
                        if read_only:
                            forged = target.model_copy(update={
                                "labels": {**target.labels, "factory_worker_role": "builder"},
                            })
                            require(trusted_launch_host(request, forged, owner) is None,
                                    f"A role label overrode the {role} job's read-only state")
                        mount = launcher.control._workspace_mount(job / "snapshot", {"read_only": read_only})
                        require(mount.endswith(",readonly") == read_only, f"Incorrect mount for {role}")
                    launcher.control.record(job, {
                        "state": "prepared", "expires": time.time() + 60, "read_only": False,
                    })
                    lookalike = replace(launch_config, launcher_factory=lambda: SimpleNamespace(
                        provider="factorydocker",
                    ))
                    with patch.object(state, "sandbox_config", ManagedSandboxDeployment.single(lookalike)):
                        require(trusted_launch_host(request, forged, owner) is None,
                                "A provider name was mistaken for an isolated launcher")
                    for harness in ("codex-native", "claude-native", "goose-native", "goose"):
                        for host_id in (external, worker):
                            labels = {LABEL: recorded_scope(
                                session_id, host_id, agent_id, harness, owner=owner, external=host_id == external
                            )}
                            result = intent(harness, host_id, enabled=enabled, labels=labels)
                            print(f"option={int(enabled)} route={harness} "
                                  f"placement={'chat' if host_id == external else 'builder'} intent={result!r}")
                            intent(harness, host_id, enabled=False, labels=labels, current_host="host_moved")
                            intent(harness, host_id, enabled=False, labels={**labels, ORBIT_LABEL: "orbit"})
                            lower = {
                                "codex-native": ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
                                "claude-native": ["--permission-mode", "plan"],
                            }.get(harness, [])
                            intent(harness, host_id, enabled=False, labels=labels, args=lower)
    print("Offline launch policy passed. No CLI turns, tool results, or approval events collected.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="Prepared pinned Omnigent checkout with the board overlay")
    parser.add_argument("--offline-launch-policy", action="store_true",
                        help="Check launch intents without Docker or a model endpoint")
    parser.add_argument("--images", type=Path, help="Image IDs from deploy/build-images.sh")
    parser.add_argument("--worker-image", help="Locally built Omnigent worker image tag from worker/build.sh")
    parser.add_argument("--scratch", type=Path, help="Writable parent visible to the Docker daemon")
    args = parser.parse_args()
    if args.offline_launch_policy:
        offline_launch_policy(args.checkout)
        return
    if args.images is None or args.worker_image is None or args.scratch is None:
        parser.error("--images, --worker-image, and --scratch are required for the managed smoke")
    docker_host = os.getenv("FACTORY_DOCKER_HOST")
    checkout = args.checkout.resolve()
    omni = checkout / ".venv/bin/omni"
    if not omni.is_file():
        parser.error("Prepare the Omnigent Python environment in CHECKOUT/.venv first")
    with TemporaryDirectory(prefix="factory-native-controller-", dir=args.scratch) as temp, socket.socket() as listener:
        root = Path(temp)
        seed(root)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        factory_origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        password, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with managed_worker_fixture(
            omni, image=args.worker_image, scratch=args.scratch.resolve(),
            docker_host=docker_host, controller_flow=True, board_origin=factory_origin,
            board_user="factory", board_password=password,
            web_dist=checkout / "omnigent/server/static/web-ui",
        ) as fixture, controller_server(listener, root, fixture, args.images, password, token, docker_host):
            headers = {"Authorization": f"Bearer {fixture.auth_token}",
                       "Origin": fixture.api_url, "X-Omnigent-Factory-Board": "1"}
            with httpx.Client(base_url=fixture.api_url, headers=headers, timeout=190, trust_env=False) as board, \
                 httpx.Client(base_url=factory_origin, timeout=10, trust_env=False) as staging:
                commit = perform_work(board, staging, token, fixture.agent_id)
                require(not list(fixture.spool.iterdir()), "Managed worker handback left a live spool job")
                print(f"Omnigent send-off, two native workers, review and draft CI in the original chat passed for {commit}")


if __name__ == "__main__":
    main()
