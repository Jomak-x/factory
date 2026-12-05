"""Publish a verified maintenance patch or summarize an inventory run."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode

from .upkeep import ENTRY_ID, SHA, SKILL_PATH, VALUE, edit_paths, inventory, result_paths


BRANCH = "factory/upstream-maintenance"
MARKER = "Factory-Upstream-Run"
STATES = {"passed", "blocked", "candidate", "current", "error", "observed", "pending"}
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SCAN_INPUTS = {".github/workflows/factory-upstream.yml", "deploy/upstream/inventory.json",
               "deploy/upstream/upkeep.py", "deploy/upstream/repair.py", "deploy/upstream/publish.py"}
OMNIGENT_OVERLAY = {f"integrations/omnigent/native/{name}"
                    for name in ("upstream.patch", "chat-ui.patch", "check_upgrade.py")}


def input_paths(entry):
    return edit_paths(entry) | (OMNIGENT_OVERLAY if entry["mode"] == "overlay" else set())


def changes_between(api, base, head):
    if base == head:
        return set()
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ValueError("Expected exact commits to compare maintenance inputs")
    comparison = api(f"/compare/{base}...{head}")
    files = comparison.get("files")
    if (comparison.get("status") != "ahead" or comparison.get("merge_base_commit", {}).get("sha") != base
            or not isinstance(files, list) or len(files) >= 300):
        raise ValueError("Could not verify how main changed. Run a fresh maintenance check.")
    return {path for file in files for key in ("filename", "previous_filename") if (path := file.get(key))}


def report_data(report, entries):
    if (report.get("schema") != 1 or not SHA.fullmatch(report.get("base", ""))
            or type(report.get("deliver")) is not bool or not isinstance(report.get("entries"), list)):
        raise ValueError("Invalid maintenance report")
    by_id = {}
    for item in report["entries"]:
        key = item.get("id", "")
        if not ENTRY_ID.fullmatch(key) or key not in entries or key in by_id or item["status"] not in STATES:
            raise ValueError("Invalid or duplicate maintenance result")
        for field in ("current", "candidate"):
            value = item.get(field)
            if value is not None and (not isinstance(value, str) or not VALUE.fullmatch(value)):
                raise ValueError("Invalid maintenance pin")
        if 'repair' in item and (key != 'omnigent-host' or not isinstance(item['repair'], str)
                                 or not SHA.fullmatch(item['repair'])):
            raise ValueError('Invalid Omnigent overlay repair receipt')
        by_id[key] = item
    if by_id.keys() != entries.keys():
        raise ValueError("Maintenance report does not cover the inventory")
    return by_id


def display(value):
    if value is None:
        return "—"
    return f"`{value}`"


def summary(report, results, entries, url=None):
    lines = ["## Factory upstream maintenance", "", f"Scanned main at `{report['base']}`."]
    if url:
        lines.extend(["", f"[Workflow checks and report]({url})"])
    lines.extend(["", "| Upstream | Current | Candidate | Result |", "| --- | --- | --- | --- |"])
    for key, item in results.items():
        status = item["status"].replace("-", " ")
        detail = item.get("detail", "")
        if not isinstance(detail, str) or not re.fullmatch(r"[a-zA-Z0-9 ./_-]{0,200}", detail):
            detail = ""
        if detail:
            status = f"{status}. {detail}"
        label = entries[key]["label"]
        lines.append(f"| {label} | {display(item.get('current'))} | {display(item.get('candidate'))} | {status} |")
    sections = [("Factory skills", report.get("skills", []))]
    sections.extend((f"{entries[key]['label']} skills at the tracked pin", item["skills"])
                    for key, item in results.items() if "skills" in item)
    for title, paths in sections:
        if isinstance(paths, list) and all(isinstance(path, str) and SKILL_PATH.fullmatch(path) for path in paths):
            lines.extend(["", f"### {title}", ""])
            lines.extend(f"- `{path}`" for path in paths)
    return "\n".join(lines) + "\n"


def capture(*command):
    return subprocess.run(command, capture_output=True, text=True, check=True, timeout=90).stdout


def remote_git(*arguments):
    return capture("git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", *arguments)


def github(repo, endpoint):
    return json.loads(capture("gh", "api", f"repos/{repo}{endpoint}"))


def publish(report, results, entries, patch):
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ["GITHUB_RUN_ID"]
    base = report["base"]
    if (not REPOSITORY.fullmatch(repo) or not run_id.isdecimal() or not report["deliver"]
            or capture("git", "rev-parse", "HEAD").strip() != base or os.environ["GITHUB_SHA"] != base):
        raise ValueError("Maintenance artifact is not from this main run")
    origin = capture("git", "remote", "get-url", "origin").strip()
    if origin.removesuffix(".git") != f"https://github.com/{repo}":
        raise ValueError("Unexpected maintenance push target")
    def api(endpoint):
        return github(repo, endpoint)

    passing = [entries[key] for key, item in results.items() if item["status"] == "passed"]
    tracked = SCAN_INPUTS.union(*(input_paths(entry) for entry in passing))

    def verify_inputs():
        head = api("/git/ref/heads/main")["object"]["sha"]
        changed = changes_between(api, base, head) & tracked
        if changed:
            raise ValueError(f"Maintenance inputs changed on main: {', '.join(sorted(changed))}")

    verify_inputs()
    owner = repo.split("/", 1)[0]
    query = urlencode({"head": f"{owner}:{BRANCH}", "base": "main", "state": "open"})
    pulls = github(repo, f"/pulls?{query}")
    if len(pulls) > 1:
        raise ValueError("Multiple open maintenance pull requests")
    ref = f"refs/heads/{BRANCH}"
    remote = remote_git("ls-remote", "--heads", "origin", ref).split()
    previous = remote[0] if remote else ""
    if previous:
        remote_git("fetch", "--no-tags", "origin", ref)
        message = capture("git", "show", "-s", "--format=%B", "FETCH_HEAD")
        if (capture("git", "rev-parse", "FETCH_HEAD").strip() != previous
                or not re.search(rf"^{MARKER}: [0-9]+$", message, re.MULTILINE)
                or (pulls and pulls[0]["head"]["sha"] != previous)):
            raise ValueError("The maintenance branch contains changes outside the updater")
    if not patch.is_file() or not 0 < patch.stat().st_size <= 8 * 1024 * 1024:
        raise ValueError("Missing or oversized verified update patch")
    approved = set().union(*(result_paths(entry, results[entry['id']]) for entry in passing))
    capture("git", "apply", "--index", "--", str(patch.resolve()))
    changes = set(capture("git", "diff", "--cached", "--name-only", "-z").split("\0")) - {""}
    if not changes or changes - approved:
        raise ValueError("Verified patch edits files outside passing inventory entries")
    summary_flags = capture("git", "diff", "--cached", "--summary")
    if summary_flags.strip():
        raise ValueError("Maintenance patches must preserve tracked file types and modes")
    # A patch file can contain lines made entirely of a unified diff context prefix.
    capture('git', 'diff', '--cached', '--check', '--', '.',
            *(f':(exclude){path}' for path in sorted(changes & OMNIGENT_OVERLAY)))
    unchanged = (previous and capture("git", "rev-parse", "FETCH_HEAD^").strip() == base
                 and capture("git", "rev-parse", "FETCH_HEAD^{tree}").strip() == capture("git", "write-tree").strip())
    if not unchanged:
        capture("git", "-c", "user.name=Factory Upstream", "-c",
                "user.email=github-actions[bot]@users.noreply.github.com", "-c", "core.hooksPath=/dev/null",
                "commit", "-m", "Refresh Factory upstream dependencies", "-m", f"{MARKER}: {run_id}")
        verify_inputs()
        remote_git("push", f"--force-with-lease={ref}:{previous}", "origin", f"HEAD:{ref}")
    url = f"https://github.com/{repo}/actions/runs/{run_id}"
    body = summary(report, results, entries, url)
    arguments = ["--repo", repo, "--body-file", "-"]
    if pulls:
        command = ["gh", "pr", "edit", str(pulls[0]["number"]), *arguments]
    else:
        command = ["gh", "pr", "create", "--base", "main", "--head", BRANCH,
                   "--title", "Refresh Factory upstream dependencies", *arguments]
    subprocess.run(command, input=body, text=True, check=True, timeout=90)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("summary", "pr"))
    parser.add_argument("report", type=Path)
    parser.add_argument("patch", type=Path, nargs="?")
    args = parser.parse_args()
    try:
        entries = {entry["id"]: entry for entry in inventory(Path.cwd())["components"]}
        report = json.loads(args.report.read_text())
        results = report_data(report, entries)
        if args.action == "summary":
            print(summary(report, results, entries))
        else:
            publish(report, results, entries, args.patch)
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr[:1500], file=sys.stderr)
        sys.exit(f"Factory upstream publishing: {error}")


if __name__ == "__main__":
    main()
