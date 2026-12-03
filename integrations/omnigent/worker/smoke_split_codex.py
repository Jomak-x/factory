"""Exercise real Omnigent, the split Codex ACP harness, and a private mock model."""
import argparse
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

IMAGE = "factory-omnigent-worker:b4d8705-codex-split-0.172.0"
ANSWER = {"fixture_result": "codex-split"}
PROMPT = "Only change orders.py to treat a missing item list as empty. Return a JSON fixture result."
ISOLATION = "fixture-worker-isolation"
COMMAND = (
    "test -f /workspace/orders.py && test ! -e /run/factory-account "
    "&& test ! -e /run/factory-omni && test ! -e /run/factory-acp "
    "&& test ! -S /var/run/docker.sock && test ! -S /run/docker.sock "
    '&& test -z "$(printenv OMNIGENT_HOST_TOKEN)" '
    f"&& printf {ISOLATION}"
)
PATCH = "\n".join((
    "*** Begin Patch", "*** Update File: orders.py", "@@", " def total(items):",
    "-    return sum(items)", "+    return sum(items or [])", "*** End Patch",
))


class FixtureModel(BaseHTTPRequestHandler):
    sequence = 0

    def reply(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(b'{"object":"list","data":[]}', "application/json")

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if not 1 <= length <= 1_048_576:
            self.send_error(413)
            return
        request = json.loads(self.rfile.read(length))
        type(self).sequence += 1
        sequence = type(self).sequence
        if sequence == 1:
            item = {"type": "function_call", "call_id": "fixture_shell", "name": "exec_command",
                    "arguments": json.dumps({"cmd": COMMAND, "yield_time_ms": 1000})}
        elif sequence == 2:
            item = {"type": "custom_tool_call", "call_id": "fixture_patch", "name": "apply_patch", "input": PATCH}
        else:
            item = {"type": "message", "role": "assistant", "id": f"fixture_message_{sequence}",
                    "content": [{"type": "output_text", "text": json.dumps(ANSWER)}]}
        # Synthetic inputs stay on this fixture's private gateway volume.
        with Path("/fixture-receipts/model.jsonl").open("a") as receipt:
            receipt.write(json.dumps({"request": request, "item": item}) + "\n")
        response_id = f"fixture_response_{sequence}"
        events = [
            {"type": "response.created", "response": {"id": response_id}},
            {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {
                "id": response_id,
                "usage": {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25,
                          "input_tokens_details": None, "output_tokens_details": None},
            }},
        ]
        wire = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        self.reply(wire.encode(), "text/event-stream")


def require(condition, failure):
    if not condition:
        raise RuntimeError(failure)


def run_fixture(args):
    import httpx
    from unittest.mock import patch
    from factory.omnigent_runner import OmnigentRunner
    from integrations.omnigent.worker.smoke import BASE, CANDIDATE, _command, managed_worker_fixture

    class DiagnosticRunner(OmnigentRunner):
        async def create_and_run(self, *positional, **named):
            try:
                return await super().create_and_run(*positional, **named)
            except Exception as error:
                print(f"Fixture runner stage failed ({type(error).__name__}): {error}", file=sys.stderr)
                if sessions:
                    session_id = sessions[-1].rsplit("/", 1)[-1]
                    with suppress(httpx.HTTPError, KeyError, StopIteration, ValueError):
                        with httpx.Client(base_url=fixture.api_url, trust_env=False, timeout=4,
                                          headers={"Authorization": f"Bearer {fixture.auth_token}"}) as client:
                            native = client.get(f"/v1/sessions/{session_id}").json()
                            agents = client.get("/v1/agents").json()["data"]
                            agent = next(item for item in agents if item["id"] == fixture.agent_id)
                        print(json.dumps({
                            "session": {key: native.get(key) for key in ("id", "agent_id", "harness", "host_id", "status")},
                            "agent": {key: agent.get(key) for key in ("id", "name", "harness", "llm_model")},
                        }), file=sys.stderr)
                raise

    docker = ["docker"] + (["--host", args.docker_host] if args.docker_host else [])
    with managed_worker_fixture(
        args.omni, args.image, docker_host=args.docker_host, scratch=args.scratch,
        split_models=args.models, split_gateway=Path(__file__), container_user=args.container_user,
    ) as fixture, patch.dict(os.environ, {"FACTORY_OMNIGENT_API_TOKEN": fixture.auth_token}):
        live = SimpleNamespace(repository="fixture/repository", repo_path=fixture.root / "controller/repository",
                               timeout=125, docker=docker)
        runner = DiagnosticRunner(fixture.config, live, allow_split_fixture=True)
        account_status = {"id": "codex", "status": "connected", "limit_status": "reported"}
        account = SimpleNamespace(
            route=SimpleNamespace(id="codex", kind="subscription", agent_id=fixture.agent_id),
            snapshot=account_status, check=lambda: account_status,
        )
        workspace = fixture.root / "controller/workspace"
        workspace.mkdir(parents=True)
        (workspace / ".git").mkdir()
        source = workspace / "orders.py"
        source.write_text(BASE)
        sessions = []
        before = {}

        def inspect(name):
            response = _command([*docker, "container", "inspect", "--format",
                                 "{{json .Mounts}}\n{{.HostConfig.NetworkMode}}\n{{json .NetworkSettings.Networks}}",
                                 name], check=False)
            if response.returncode:
                require("no such container" in response.stderr.lower() or "no such object" in response.stderr.lower(),
                        "Docker did not confirm whether a fixture container exists")
                return None
            mounts, network_mode, networks = response.stdout.strip().splitlines()
            return (
                {item["Destination"]: item["RW"] for item in json.loads(mounts) if item["Type"] == "bind"},
                network_mode, set(json.loads(networks)),
            )

        def inspect_network(network):
            response = _command([*docker, "network", "inspect", "--format", "{{json .}}", network])
            settings = json.loads(response.stdout)
            require(settings["Internal"]
                    and settings["Options"].get("com.docker.network.bridge.gateway_mode_ipv4") == "isolated",
                    "The fixture network is not internal and isolated")
            return {member["Name"] for member in settings["Containers"].values()}

        def owner_filesystem_probe(host_id, job):
            marker = "factory-smoke-marker.txt"
            (job / "omni" / marker).write_text("Synthetic chat host marker\n")
            (job / "account" / marker).write_text("Synthetic account marker\n")
            endpoint = f"/v1/hosts/{host_id}/filesystem/run"
            with httpx.Client(base_url=fixture.api_url, trust_env=False, timeout=10,
                              headers={"Authorization": f"Bearer {fixture.auth_token}"}) as client:
                visible = client.get(f"{endpoint}/factory-omni")
                visible.raise_for_status()
                require(marker in {item["name"] for item in visible.json()["data"]},
                        "The owner filesystem API did not list the control marker on the chat host")
                hidden = client.get(f"{endpoint}/factory-account")
                require(hidden.status_code == 404 and hidden.json().get("detail") == "path does not exist",
                        "The owner filesystem API did not confirm that the account directory was absent")
            return {"control_marker_status": visible.status_code, "account_marker_status": hidden.status_code}

        def audit_fence(host_id):
            job = runner.control.job(host_id)
            try:
                before.update(host_id=host_id, state=runner.control.state(job), controller=source.read_text())
                candidate = job / "snapshot" / "orders.py"
                before["candidate"] = candidate.read_text() if candidate.is_file() else None
                before["worker"] = inspect(runner.control.executor_name(host_id))
                before["account"] = inspect(runner.control.broker_name(host_id))
                before["chat"] = inspect(runner.control.name(host_id))
                if before["candidate"] == CANDIDATE and before["state"]["state"] == "running":
                    before["control_peers"] = inspect_network(fixture.network)
                    before["account_peers"] = inspect_network(fixture.account_network)
                    before["owner_filesystem_api"] = owner_filesystem_probe(host_id, job)
            finally:
                fence(host_id)

        fence = runner.fence
        with patch.object(runner, "fence", side_effect=audit_fence):
            result = runner.build(workspace, PROMPT, lambda: False, on_session=sessions.append, account=account)
        host_id = before["host_id"]
        require(sessions == [result["session_url"]] and before["state"]["route_id"] == "codex",
                "The managed session did not use the exact split job")
        require(before["controller"] == BASE and before["candidate"] == CANDIDATE,
                "The candidate must change only in the disposable container before the fence")
        require(before["worker"] == ({"/workspace": True, "/run/factory-exec": True}, "none", {"none"})
                and before["account"] == (
                    {"/run/factory-exec": False, "/run/factory-account": True, "/run/factory-acp": True},
                    fixture.account_network, {fixture.account_network},
                ) and before["chat"] == (
                    {"/run/factory-omni": False, "/run/factory-acp": False}, fixture.network, {fixture.network},
                ), f"Unexpected fixture container mounts or network modes: {before['worker']}, "
                   f"{before['account']}, {before['chat']}")
        nonce = fixture.network.rsplit("-", 1)[-1]
        require(fixture.network != fixture.account_network
                and before["control_peers"] == {runner.control.name(host_id), f"factory-omnigent-relay-{nonce}"}
                and before["account_peers"] == {runner.control.broker_name(host_id), f"factory-codex-gateway-{nonce}"},
                "The private control and model networks have unexpected peers")
        require(source.read_text() == CANDIDATE and (workspace / ".git").is_dir()
                and not any(fixture.spool.iterdir()), "The fenced handback did not preserve the exact candidate")
        require(all(inspect(name(host_id)) is None for name in (
            runner.control.executor_name, runner.control.broker_name, runner.control.name,
        )),
                "Factory returned a result while a managed container could still write")
        require(result["usage"] == {
            "input_tokens": 60, "output_tokens": 15, "total_tokens": 75,
        }, f"Native usage did not match the fixture: {result.get('usage')}")

        session_id = result["session_id"]
        with httpx.Client(base_url=fixture.api_url, trust_env=False, timeout=10,
                          headers={"Authorization": f"Bearer {fixture.auth_token}"}) as client:
            response = client.get(f"/v1/sessions/{session_id}")
            response.raise_for_status()
            session = response.json()
            agent = client.get(f"/v1/sessions/{session_id}/agent")
            agent.raise_for_status()
            profile = agent.json()
            transcript = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
            transcript.raise_for_status()
        require(session["agent_id"] == fixture.agent_id and session["host_id"] == host_id
                and session["harness"] == "acp" and profile["id"] == fixture.agent_id
                and profile["harness"] == "acp:factory-codex-split",
                "Omnigent did not retain the selected harness and exact host")
        items = transcript.json()["data"]
        transcript_text = json.dumps(items)
        if result["reply"] != ANSWER:
            assistant = [item for item in items if item.get("role") == "assistant"]
            print(json.dumps({"reply": result["reply"], "assistant_items": assistant}), file=sys.stderr)
        require(PROMPT in transcript_text and "fixture_result" in transcript_text
                and "Run command in worker" in transcript_text and "Apply patch in worker" in transcript_text,
                "Omnigent did not retain the native assistant and tool transcript")
        requests = [json.loads(line) for line in (fixture.root / "model/model.jsonl").read_text().splitlines()]
        require(len(requests) == 3 and requests[0]["item"]["name"] == "exec_command"
                and requests[1]["item"]["name"] == "apply_patch", "Unexpected mock model response sequence")
        outputs = {item["call_id"]: str(item["output"]) for item in requests[-1]["request"]["input"]
                   if item.get("call_id") and "output" in item}
        require(ISOLATION in outputs.get("fixture_shell", ""),
                "The worker shell did not verify account files, the host token, and sockets were absent")
        require("Success. Updated the following files" in outputs.get("fixture_patch", ""),
                "The mock model did not receive the successful native patch receipt")
        require(result["reply"] == ANSWER, "Factory did not return the native assistant's structured reply")
        print(json.dumps({
            "managed_session": session_id, "managed_host": host_id, "harness": session["harness"],
            "agent_profile": profile["harness"],
            "model_requests": len(requests), "usage": result["usage"], "native_transcript": True,
            "candidate_only_in_isolated_worker_before_fence": True,
            "three_containers_fenced": True, "sealed_workspace_returned": True,
            "account_and_control_networks_separate": True,
            "owner_host_filesystem_api": before["owner_filesystem_api"],
            "bind_mounts_writable": {role: before[role][0] for role in ("worker", "account", "chat")},
            "worker_image_id": fixture.worker_image, "fixture": True,
        }))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve-fixture", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--omni", type=Path, help="Matching Omnigent CLI")
    parser.add_argument("--models", type=Path, help="Pinned models.json from the split Codex fixture")
    parser.add_argument("--image", default=IMAGE, help="Preloaded split worker image tag")
    parser.add_argument("--docker-host", default=os.environ.get("FACTORY_DOCKER_HOST"))
    parser.add_argument("--container-user", help="Override the fixture UID:GID")
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    if args.serve_fixture:
        HTTPServer(("0.0.0.0", 9080), FixtureModel).serve_forever()
    else:
        if not args.omni or not args.models:
            parser.error("--omni and --models are required")
        run_fixture(args)


if __name__ == "__main__":
    main()
