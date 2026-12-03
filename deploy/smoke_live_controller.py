"""Run the approved PR workflow with real runtimes and local service doubles."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, unquote, urlsplit

from deploy.smoke import CHALLENGE, RED_MARKER, fake_config, model_network
from factory.engine import Controller
from factory.gitops import git, safe_ref
from factory.live import FactoryLive, GitHubApp, GitHubError

PUBLISH_CRASH = 76


class LocalForge:
    """Persist API receipts independently of the controller across a hard process exit."""
    repository = "example/demo"
    owner, _ = repository.split("/")
    repo_api = f"/repos/{repository}"

    def __init__(self, root, crash=False):
        self.remote = root / "forge.git"
        self.draft = root / "forge-draft.json"
        self.crash = crash

    def token(self, _):
        return "local-fixture"

    def git_env(self, _):
        return None

    def pr(self, raw):
        return GitHubApp.pr(self, raw)

    def request(self, method, path, token, data=None):
        require(token == "local-fixture", "Unexpected credentials in the forge double")
        target = urlsplit(path)
        route = target.path.removeprefix(self.repo_api)
        require(route != target.path, f"Unexpected repository request: {path}")
        if method == "GET" and route.startswith("/git/ref/heads/"):
            branch = safe_ref(unquote(route.removeprefix("/git/ref/heads/")))
            try:
                commit = git(self.remote, "rev-parse", "--verify", f"refs/heads/{branch}")
            except RuntimeError:
                raise GitHubError(method, path, 404) from None
            return {"object": {"sha": commit}}
        if method == "GET" and route == "/pulls":
            if not self.draft.exists():
                return []
            entry = json.loads(self.draft.read_text())
            head_query = parse_qs(target.query).get("head")
            return [entry] if head_query == [f"{self.owner}:{entry['head']['ref']}"] else []
        if method == "GET" and route == "/pulls/1":
            return json.loads(self.draft.read_text())
        if method == "GET" and route.endswith("/check-runs"):
            return {"total_count": 1, "check_runs": [{"status": "completed", "conclusion": "success"}]}
        if method == "POST" and route == "/pulls":
            head = safe_ref(data["head"])
            require(head.startswith("factory/") and data["draft"] is True, "Only the draft branch can publish")
            commit = git(self.remote, "rev-parse", "--verify", f"refs/heads/{head}")
            repository = {"full_name": self.repository}
            receipt = {
                "number": 1, "title": data["title"], "body": data["body"],
                "state": "open", "draft": True, "head": {"ref": head, "sha": commit, "repo": repository},
                "base": {"ref": data["base"], "repo": repository},
            }
            # Exclusive creation makes a duplicate POST fail the smoke.
            with self.draft.open("x") as saved:
                json.dump(receipt, saved)
                saved.flush()
                os.fsync(saved.fileno())
            if self.crash:
                print("Local forge saved the draft. Killing the controller before its receipt.", flush=True)
                os._exit(PUBLISH_CRASH)
            return receipt
        raise AssertionError(f"Unexpected forge call: {method} {path}")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def new_controller(root, crash=False):
    config = json.loads((root / "fixture-live.json").read_text())
    controller_data = root / "controller-data"
    live = FactoryLive(config, controller_data / "repository")
    live.github = LocalForge(root, crash)
    live.remote = str(live.github.remote)
    return Controller(controller_data, live)


def seed(root, *, lead_comment=None, include_labels=False):
    workspace = root / "seed"
    workspace.mkdir()
    git(workspace, "init", "--initial-branch=main")
    source = "def total(items):\n    return sum(items)\n"
    if lead_comment:
        source = f"{lead_comment}\n{source}"
    (workspace / "orders.py").write_text(source)
    if include_labels:
        (workspace / "labels.py").write_text("def label(value):\n    return value\n")
    git(workspace, "add", "--all")
    git(workspace, "commit", "-m", "Baseline order totals")
    git(root, "clone", "--bare", str(workspace), str(root / "forge.git"))
    return git(workspace, "rev-parse", "HEAD")


def run_until_exit(root):
    service = new_controller(root, crash=True)
    proposal = {
        "title": "Protect order totals", "goal": "Allow missing items while preserving regular totals.",
        "mode": "pr", "stack": False, "max_tasks": 1, "max_rounds": 2, "profile": "default",
    }
    tasks = service.suggest(proposal)
    require(isinstance(tasks, list) and len(tasks) == 1 and tasks[0]["key"] == "orders",
            "Structured Goose planning response did not contain the fixture task")
    project = service.create({**proposal, "tasks": tasks})
    require(not service.step(), "The controller dispatched before approval")
    service.project_action(project["id"], "approve", project["revision"])
    with service.connect() as database:
        run_id = database.execute("SELECT id FROM runs WHERE project_id = ?", (project["id"],)).fetchone()[0]
    (root / "run-id").write_text(run_id)
    for _ in range(16):
        if not service.step():
            break
    result = service.detail(run_id)["run"]
    raise RuntimeError(f"Worker did not reach the publish interruption: {result['state']} {result['error']}")


def verify_recovery(root):
    service = new_controller(root)
    try:
        run_id = (root / "run-id").read_text()
        before = service.detail(run_id)
        require(before["run"]["state"] == "publish" and before["run"]["pr"] is None,
                "A draft receipt was already recorded before recovery")
        require(service.step(), "The new controller did not resume publication")
        detail = service.detail(run_id)
        run = detail["run"]
        require(run["state"] == "draft" and run["pr"]["number"] == 1, f"Draft recovery failed: {run['error']}")
        require(not service.step(), "Recovered draft left behind duplicate work")
        events = detail["events"]
        checks = [e["data"] for e in events if e["kind"] == "verification"]
        challenges = [e["data"] for e in events if e["kind"] == "challenge"]
        require(len(challenges) == 1 and challenges[0]["finding"] == CHALLENGE and
                challenges[0]["reproduction"]["code"] != 0, "The first candidate challenge was not reproduced")
        require(len(checks) == 2 and not checks[0]["passed"] and checks[1]["passed"] and
                checks[0]["candidate_sha"] != checks[1]["candidate_sha"], "Repair did not produce fresh passing evidence")
        require(len([event for event in events if event["kind"] == "draft"]) == 1 and
                run["pr"]["commit"] == checks[1]["candidate_sha"] == run["candidate_sha"],
                "The recorded draft does not match the exact verified candidate")
        require(
            all(check["base"][0]["code"] != 0 and RED_MARKER in check["base"][0]["output"] and
                check["base"][1]["code"] == 0 and check["candidate"][1]["code"] == 0 for check in checks),
            "The verifier lost the expected baseline red or independent isolation proof",
        )
        service.run_action(run_id, "sync")
        require(service.detail(run_id)["run"]["pr"]["ci"] == "passed", "The local forge CI result was not imported")
        print("Plan approval, two real Goose candidates, challenged check reproduction, and exact draft SHA passed")
        print("Fresh controller reconciled one saved draft after a hard exit and imported its local CI result")
    finally:
        service.telemetry.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", type=Path)
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        run_until_exit(args.worker)
        return
    if args.images is None:
        parser.error("--images is required")
    docker_host = os.environ.get("FACTORY_DOCKER_HOST")
    os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
    os.environ.pop("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", None)
    with tempfile.TemporaryDirectory(prefix="factory-live-controller-smoke-", dir=args.scratch) as temp:
        root = Path(temp)
        with model_network(docker_host, controller_flow=True) as network:
            config = fake_config(root, args.images, docker_host, network)
            (root / "fixture-live.json").write_text(json.dumps(config))
            runner = FactoryLive(config, root / "controller-data" / "repository")
            seed(root)
            try:
                worker = subprocess.run(
                    [sys.executable, "-m", "deploy.smoke_live_controller", "--worker", str(root)],
                    timeout=150,
                )
                require(worker.returncode == PUBLISH_CRASH,
                        f"Expected worker crash, got exit status {worker.returncode}")
                verify_recovery(root)
            finally:
                runner.clean_orphan_containers()


if __name__ == "__main__":
    main()
