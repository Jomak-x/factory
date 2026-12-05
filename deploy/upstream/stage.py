"""Deliver verified upstream findings as reviewable drafts in one Factory chat."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile

from deploy.release.main_release import GitHub, private, read_config, require

from .publish import SCAN_INPUTS, changes_between, input_paths, report_data
from .upkeep import SHA, inventory


WORKFLOW = "factory-upstream.yml"
MAX_ARTIFACT = 9 * 1024 * 1024
MAX_REPORT = 128 * 1024
CHAT = re.compile(r"(?:[0-9a-f]{32}|conv_[a-zA-Z0-9_-]{1,175})")
PLAN = re.compile(r"[0-9a-f]{12}")
PIN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:+~-]{0,95}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read_stage_config(path):
    config = json.loads(private(path, directory=False).read_text())
    origin = urlsplit(config["factory_url"])
    require(origin.scheme == "http" and origin.hostname == "127.0.0.1" and origin.port
            and not (origin.username or origin.password or origin.query or origin.fragment or origin.path),
            "Configure the Factory controller's HTTP loopback origin")
    require(CHAT.fullmatch(config["source_session"]), "Configure an owned Omnigent chat ID")
    token = private(config["stage_token_file"], directory=False).read_text().strip()
    require(re.fullmatch(r"[A-Za-z0-9_-]{20,256}", token), "Configure a private Factory staging token")
    return config, token


def load_artifact(github, run, patch_output=None):
    run_id, attempt = run["id"], run["run_attempt"]
    require(type(run_id) is int and run_id > 0 and type(attempt) is int and attempt > 0,
            "Invalid maintenance run identity")
    name = f"factory-upstream-{run_id}-{attempt}"
    metadata = github.api(f"/actions/runs/{run_id}/artifacts?{urlencode({'name': name})}")
    matches = [item for item in metadata["artifacts"] if item["name"] == name and item["expired"] is False]
    if not matches:
        return None
    require(len(matches) == 1, "Expected one report for this maintenance attempt")
    artifact = matches[0]
    require(type(artifact["id"]) is int and artifact["id"] > 0
            and type(artifact["size_in_bytes"]) is int and 0 < artifact["size_in_bytes"] <= MAX_ARTIFACT
            and re.fullmatch(r"sha256:[0-9a-f]{64}", artifact.get("digest", "")),
            "Invalid maintenance artifact metadata")
    identity = artifact["workflow_run"]
    require(identity["id"] == run_id and identity["head_sha"] == run["head_sha"]
            and identity["head_branch"] == "main" and identity["repository_id"] == github.repo_id
            and identity["head_repository_id"] == github.repo_id, "Maintenance artifact belongs to another run")
    if run["conclusion"] != "success":
        # A publish failure may leave a valid, successfully verified discovery report.
        jobs = github.api(f"/actions/runs/{run_id}/attempts/{attempt}/jobs")["jobs"]
        if not any(job["name"] == "check" and job["conclusion"] == "success" for job in jobs):
            return None
    with tempfile.TemporaryFile() as payload:
        github.api(f"/actions/artifacts/{artifact['id']}/zip", output=payload)
        require(payload.tell() == artifact["size_in_bytes"], "Maintenance artifact size changed")
        payload.seek(0)
        digest = hashlib.file_digest(payload, "sha256").hexdigest()
        require(f"sha256:{digest}" == artifact["digest"], "Maintenance artifact checksum did not match")
        with ZipFile(payload) as archive:
            files = archive.infolist()
            reports = [item for item in files if item.filename == "report.json"]
            require(len(reports) == 1 and 0 < reports[0].file_size <= MAX_REPORT
                    and all(item.filename in {"report.json", "updates.patch"} for item in files),
                    "Unexpected maintenance artifact contents")
            with archive.open(reports[0]) as report:
                result = json.loads(report.read(MAX_REPORT + 1))
            if patch_output is not None:
                patches = [item for item in files if item.filename == 'updates.patch']
                require(len(patches) == 1 and patches[0].file_size <= 8 * 1024 * 1024,
                        'Expected one bounded verified maintenance patch')
                patch_output.write_bytes(archive.read(patches[0]))
    require(result.get("base") == run["head_sha"], "Maintenance report does not match its scan base")
    return result


def latest_report(github, completed):
    query = urlencode({"branch": "main", "status": "completed", "per_page": 10})
    runs = github.api(f"/actions/workflows/{WORKFLOW}/runs?{query}")["workflow_runs"]
    for run in runs:
        if (run["path"] != f".github/workflows/{WORKFLOW}" or run["head_branch"] != "main"
                or run["event"] not in {"schedule", "workflow_dispatch"}
                or run["repository"]["id"] != github.repo_id or run["head_repository"]["id"] != github.repo_id):
            continue
        key = f"{run['id']}-{run['run_attempt']}"
        if key in completed:
            return None
        report = load_artifact(github, run)
        if report is not None and report.get("deliver") is True:
            return key, report
    return None


def plan_for(entry, result, chat, base):
    current, candidate = result["current"], result["candidate"]
    require(PIN.fullmatch(current) and PIN.fullmatch(candidate) and current != candidate,
            "The blocked update lacks exact pins")
    require(SHA.fullmatch(base), "The update lacks a scan base")
    request = json.dumps([entry["id"], current, candidate], separators=(",", ":"))
    request_id = hashlib.sha256(request.encode()).hexdigest()[:40]
    title = f"Refresh {entry['label']}"[:100]
    locations = ", ".join(pin["file"] for pin in entry.get("pins", []))
    goal = f"Upgrade {entry['label']} from {current} to {candidate}. Reproduce the failed or manual upgrade checks on the approved base."
    description = (f"Use the tracked upstream {entry['upstream']['name']} and its exact candidate above. "
                   f"Review the existing pins in {locations}. {entry['check']} "
                   "Keep the related pins, integrity values, and inventory synchronized. "
                   "Record the source revision, changed paths, and check results in the draft PR.")
    return {"title": title, "goal": goal, "mode": "pr", "source_session": chat,
            "expected_base": base, "request_id": request_id,
            "tasks": [{"key": entry["id"], "title": title, "description": description}]}


def stage_plan(origin, token, plan):
    data = json.dumps(plan, ensure_ascii=False).encode()
    request = Request(f"{origin}/api/stage", data=data, method="POST",
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=45) as response:
            require(response.status == 201, "Factory did not acknowledge staging")
            result = json.loads(response.read(4096))
    except HTTPError as error:
        raise RuntimeError(f"Factory rejected the maintenance draft (HTTP {error.code})") from None
    require(PLAN.fullmatch(result["id"]) and type(result["revision"]) is int and result["revision"] >= 1,
            "Factory returned an invalid staging receipt")
    return result["id"]


def save_receipts(path, receipts):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(receipts, output)
            output.flush()
            os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def sync(release_config, stage_config):
    config, token = read_stage_config(stage_config)
    github = GitHub(read_config(release_config))
    base = github.main()
    cache = stage_config.with_name("upstream-stage-receipts.json")
    try:
        receipts = json.loads(private(cache, directory=False).read_text())
    except FileNotFoundError:
        receipts = {"session": config["source_session"], "runs": [], "drafts": []}
    require(receipts["session"] == config["source_session"], "Maintenance receipts belong to another chat")
    available = latest_report(github, receipts["runs"])
    if available is None:
        print("No deliverable maintenance result on current main.")
        return
    run, report = available
    changed = changes_between(github.api, report["base"], base)
    if changed & SCAN_INPUTS:
        print("The maintenance inventory or scanner changed. Awaiting a fresh scan.")
        return
    components = {entry["id"]: entry for entry in inventory(Path.cwd())["components"]}
    results = report_data(report, components)
    failures = []
    for key, item in results.items():
        if item["status"] == "blocked":
            entry = components[key]
            if changed and (input_paths(entry) & changed or
                            item.get("detail", "").startswith("The combined update failed")):
                print(f"Awaiting a fresh scan for {key} after changes on main.")
                continue
            try:
                plan = plan_for(entry, item, config["source_session"], base)
                if plan["request_id"] in receipts["drafts"]:
                    continue
                receipt = stage_plan(config["factory_url"], token, plan)
            except (ValueError, KeyError, OSError, RuntimeError) as error:
                failures.append(key)
                print(f"Could not stage {key}: {error}", file=sys.stderr)
            else:
                receipts["drafts"] = [*receipts["drafts"][-255:], plan["request_id"]]
                save_receipts(cache, receipts)
                print(f"Maintenance draft for {key}: {receipt}")
    require(not failures, "Some maintenance drafts need a retry")
    receipts["runs"] = [*receipts["runs"][-63:], run]
    save_receipts(cache, receipts)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-config", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    try:
        sync(args.release_config, args.config)
    except (ValueError, KeyError, OSError, RuntimeError, BadZipFile) as error:
        sys.exit(f"Factory maintenance staging: {error}")


if __name__ == "__main__":
    main()
