"""Exercise only the Orders fixture through a running Omnigent VPS instance."""
import argparse
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx


CASES = (
    ("plan", "plan", False, 0),
    ("single", "pr", False, 1),
    ("stacked", "pr", True, 2),
    ("auto", "auto", True, 3),
)


def read_operator(path):
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise ValueError("Use a mode-600 fixture credential file")
    variables = dict(line.split("=", 1) for line in path.read_text().splitlines())
    return {
        "username": variables["FACTORY_NATIVE_USER"],
        "password": variables["FACTORY_NATIVE_ADMIN_PASSWORD"],
    }


def request(client, method, path, *, expected=200, **options):
    response = client.request(method, path, **options)
    if response.status_code != expected:
        raise AssertionError(f"{method} {path} returned {response.status_code}, expected {expected}")
    return response.json()


def create_session(client, origin, agent_id, title):
    response = client.post("/v1/sessions", headers={"Origin": origin}, json={
        "agent_id": agent_id, "title": title,
    })
    if response.status_code not in (200, 201):
        raise AssertionError(f"Native session creation returned {response.status_code}")
    return response.json()["id"]


def chat_request(client, origin, chat, *, expected=200, **payload):
    return request(
        client, "POST", f"/v1/extensions/factory-chat/{chat}", expected=expected,
        headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"}, json=payload,
    )


def board_request(client, origin, chat, *, expected=200, **payload):
    return request(
        client, "POST", f"/v1/extensions/factory-chat/{chat}/board", expected=expected,
        headers={"Origin": origin, "X-Omnigent-Factory-Chat": "1"}, json=payload,
    )


def project_for(view, project_id):
    return next(project for project in view["projects"] if project["id"] == project_id)


def wait_for_drafts(client, origin, chat, project_id, count, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        view = chat_request(client, origin, chat, action="state")
        project = project_for(view, project_id)
        runs = [task["run"] for task in project["tasks"]]
        if len(runs) == count and all(run and run["state"] == "draft" for run in runs):
            return runs
        if any(run and run["state"] in {"needs_you", "failed", "cancelled"} for run in runs):
            raise AssertionError("A fixture task stopped before creating a simulated draft")
        time.sleep(0.4)
    raise TimeoutError(f"Timed out waiting for {count} simulated draft(s) in chat")


def verify_case(client, origin, chat, foreign_chat, case, timeout):
    label, mode, stack, count = case
    plan = {
        "title": f"VPS smoke · {label}",
        "goal": "Verify order changes in the private fixture.",
        "mode": mode, "stack": stack,
        "max_tasks": 3, "max_rounds": 3, "max_minutes": 10,
    }
    staged = chat_request(
        client, origin, chat, action="stage", plan=plan, request_id=uuid4().hex
    )["projects"][0]
    project_id, first_revision = staged["id"], staged["revision"]
    assert staged["source_session"] == chat
    assert staged["approved_revision"] is None
    assert all(task["run"] is None for task in staged["tasks"])
    snapshot = staged["chat_snapshot"]
    assert snapshot["label"] == "Orders fixture"
    assert snapshot["checks"] and len(snapshot["checks_sha256"]) == 64
    assert len(snapshot["base_sha"]) == 40
    assert staged["max_tasks"] == 3 and staged["max_minutes"] == 10 and staged["max_rounds"] == 3

    revision = first_revision
    if label == "single":
        edited = chat_request(
            client, origin, chat, action="stage", project_id=project_id, revision=first_revision,
            plan={**plan, "goal": "Treat a missing item list as zero and preserve non-empty totals."},
        )["projects"][0]
        revision = edited["revision"]
        assert revision == first_revision + 1
        chat_request(client, origin, chat, expected=409, action="send",
                     project_id=project_id, revision=first_revision)
        chat_request(client, origin, foreign_chat, expected=404, action="send",
                     project_id=project_id, revision=revision)

    sent = chat_request(client, origin, chat, action="send", project_id=project_id, revision=revision)
    project = project_for(sent, project_id)
    assert project["approved_revision"] == revision
    if not count:
        assert all(task["run"] is None for task in project["tasks"])
        return

    runs = wait_for_drafts(client, origin, chat, project_id, count, timeout)
    by_key = {run["task_key"]: run for run in runs}
    parent = by_key["totals"]
    assert parent["base_sha"] == snapshot["base_sha"]
    assert any(event["kind"] == "challenge" for event in parent["events"])
    for run in runs:
        checks = [event["data"] for event in run["events"] if event["kind"] == "verification"]
        assert checks and checks[-1]["passed"]
        assert checks[-1]["candidate_sha"] == run["candidate_sha"] == run["pr"]["commit"]
    if stack:
        child = by_key["tags"]
        assert child["base_sha"] == parent["candidate_sha"]
        assert child["pr"]["base"] == parent["pr"]["head"]
    if label == "single":
        follow_up = chat_request(
            client, origin, chat, action="follow_up", project_id=project_id, request_id=uuid4().hex,
            plan={**plan, "mode": "plan"},
        )["projects"][0]
        assert follow_up["parent_project_id"] == project_id
        assert follow_up["approved_revision"] is None


def wait_for_board(client, origin, chat, timeout, predicate, **payload):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        view = board_request(client, origin, chat, action="state", **payload)
        result = predicate(view)
        if result is not None:
            return result
        time.sleep(0.4)
    raise TimeoutError("Timed out waiting for the Factory board fixture")


def verify_board(client, origin, chat, foreign_chat, base_sha, timeout):
    def board(**payload):
        return board_request(client, origin, chat, **payload)

    lease = board(
        action="create", title="Verify claim fencing", description="Exercise a read-only claim and release.",
        request_id=uuid4().hex,
    )["task"]
    claim = board(action="claim", task_id=lease["id"], role="investigator")["task"]["claim"]
    board(action="release", task_id=lease["id"], fence=claim["fence"])
    successor = board(action="claim", task_id=lease["id"], role="investigator")["task"]["claim"]
    assert successor["fence"] > claim["fence"]
    board(expected=409, action="heartbeat", task_id=lease["id"], fence=claim["fence"])
    board(action="release", task_id=lease["id"], fence=successor["fence"])

    task = board(
        action="create", title="Verify Factory handoffs",
        description="Prove investigation, builder isolation, and reviewer evidence for totals.",
        request_id=uuid4().hex,
    )["task"]
    staged = board(action="stage_task", task_id=task["id"])
    assert staged["task"]["linked"] and staged["task"]["role"] == "builder"
    assert board(action="stage_task", task_id=task["id"])["project_id"] == staged["project_id"]
    plan = project_for(chat_request(client, origin, chat, action="state"), staged["project_id"])
    assert plan["approved_revision"] is None
    chat_request(client, origin, chat, action="send", project_id=plan["id"], revision=plan["revision"])
    draft, = wait_for_drafts(client, origin, chat, plan["id"], 1, timeout)

    def completed_thread(view):
        thread = view["thread"]
        return thread if thread["task"]["state"] == "completed" else None

    thread = wait_for_board(client, origin, chat, timeout, completed_thread, task_id=task["id"])
    assert thread["task"]["candidate"] == draft["pr"]["commit"]
    handoffs = [note["data"] for note in thread["notes"] if note["kind"] == "handoff"]
    assert handoffs[0]["role"] == "investigator"
    assert any(handoff["role"] == "builder" for handoff in handoffs)
    assert handoffs[-1]["role"] == "reviewer" and handoffs[-1]["outcome"] == "accepted"

    swarm = board(action="start_swarm", commit=base_sha, scopes=[".", "orders.py"], request_id=uuid4().hex)["swarm"]

    def finished_swarm(view):
        return next((item for item in view["swarms"] if item["id"] == swarm["id"]
                     and item["state"] in {"complete", "failed"}), None)

    finished = wait_for_board(client, origin, chat, timeout, finished_swarm)
    assert finished["state"] == "complete" and finished["commit"] == base_sha
    assert len(finished["reports"]) == 2
    assert all(report["files_checked"] == 1 for report in finished["reports"])
    foreign = board_request(client, origin, foreign_chat, action="state")
    assert foreign["tasks"] == [] and foreign["swarms"] == []
    print("VPS board claims, investigated→built→reviewed handoffs, and read-only swarm fixture passed.", flush=True)


def smoke(origin, login, only, timeout):
    url = urlsplit(origin)
    loopback = url.hostname in {"127.0.0.1", "::1", "localhost"}
    if (
        url.path or url.query or url.fragment or url.username or url.password or not url.hostname
        or (url.scheme != "https" and not (loopback and url.scheme == "http"))
    ):
        raise ValueError("Use the HTTPS fixture origin or an HTTP loopback origin with no path")
    with httpx.Client(base_url=origin, trust_env=False, timeout=15) as client:
        request(client, "POST", "/auth/login", json=login)
        agents = request(client, "GET", "/v1/agents")["data"]
        if not agents:
            raise AssertionError("The Omnigent fixture needs a registered agent for native sessions")
        first = next(case for case in CASES if only is None or case[0] == only)
        chat = create_session(client, origin, agents[0]["id"], "Factory VPS fixture smoke")
        foreign_chat = create_session(client, origin, agents[0]["id"], "Factory VPS isolation smoke")
        initial = chat_request(client, origin, chat, action="state")
        if initial.get("backend") != "demo" or initial["repository"]["label"] != "Orders fixture":
            raise ValueError("This smoke only acts on the Orders demo fixture")
        chat_request(client, "https://invalid.example", chat, expected=403, action="state")
        cases = CASES if only is None else (first,)
        for case in cases:
            verify_case(client, origin, chat, foreign_chat, case, timeout)
            print(f"VPS native chat {case[0]} fixture passed.", flush=True)
        if only is None:
            verify_board(client, origin, chat, foreign_chat, initial["repository"]["base_sha"], timeout)
        assert chat_request(client, origin, foreign_chat, action="state")["projects"] == []
    with httpx.Client(base_url=origin, trust_env=False, timeout=10) as anonymous:
        response = anonymous.post(f"/v1/extensions/factory-chat/{chat}", json={"action": "state"})
        assert response.status_code in {401, 403}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default="http://127.0.0.1:13010")
    parser.add_argument("--operator-env", type=Path, required=True)
    parser.add_argument("--only", choices=[case[0] for case in CASES])
    parser.add_argument("--timeout", type=int, default=90)
    args = parser.parse_args()
    smoke(args.origin, read_operator(args.operator_env), args.only, args.timeout)
