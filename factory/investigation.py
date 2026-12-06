"""Bounded quality checks over Git objects. No checkout or repository code execution."""
import hashlib
import json
import os
import re
import selectors
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
MAX_SCOPES = 6
MAX_FINDINGS = 40
MAX_BLOB = 96_000
MAX_TREE = 384_000
MAX_FILES = 40
SWEEP_SECONDS = 25
REVIEW_DOCUMENTS = ("AGENTS.md", "CONTRIBUTING.md", "TEST.md", "REVIEW.md", "REVIEW_RUBRIC.md", "RUBRIC.md")
SOURCE_SUFFIXES = (".py", ".js", ".ts", ".jsx", ".tsx", ".go", ".rs", ".rb", ".java")
COMMENT = re.compile(r"^\s*(?:#|//|/\*|\*)\s*(FIXME|TODO)\b[: -]*")
MERGE_MARKER = re.compile(r"^(?:<{7} |>{7} |\|{7} )")
RULE_NAMES = {
    "conflict-marker": "Check a committed merge conflict marker",
    "todo": "Review an explicit TODO comment",
    "fixme": "Review an explicit FIXME comment",
}
GIT_ENV = {
    "PATH": os.environ.get("PATH", ""),
    "HOME": "/nonexistent",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_LAZY_FETCH": "1",
}


class SnapshotError(RuntimeError):
    pass


class SnapshotLimit(SnapshotError):
    pass


def scopes_for(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_SCOPES:
        raise ValueError(f"Provide between one and {MAX_SCOPES} repository scopes")
    for path in value:
        if not isinstance(path, str) or not 1 <= len(path) <= 220 or not path.isprintable():
            raise ValueError("Use printable repository-relative paths")
        if path != "." and (
            "\\" in path or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise ValueError("Use repository-relative paths without traversal")
    return list(dict.fromkeys(value))


def read_object(repo, args, deadline, limit):
    """Read a bounded amount of Git output before a shared monotonic deadline."""
    if time.monotonic() >= deadline:
        raise SnapshotLimit("The investigation time limit was reached")
    if not repo.is_dir():
        raise SnapshotError("The pinned repository is unavailable")
    command = ["git", "--no-pager", "--no-replace-objects", "--literal-pathspecs",
               "-c", "protocol.allow=never", *args]
    with subprocess.Popen(
        command, cwd=repo, env=GIT_ENV, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc, selectors.DefaultSelector() as ready:
        ready.register(proc.stdout, selectors.EVENT_READ)
        data = bytearray()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not ready.select(remaining):
                    raise SnapshotLimit("The investigation time limit was reached")
                chunk = os.read(proc.stdout.fileno(), min(65_536, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > limit:
                    raise SnapshotLimit("The Git object listing exceeded the investigation limit")
            if proc.wait(max(0, deadline - time.monotonic())) != 0:
                raise SnapshotError("The pinned Git object could not be read")
        except subprocess.TimeoutExpired as error:
            raise SnapshotLimit("The investigation time limit was reached") from error
        finally:
            if proc.poll() is None:
                proc.kill()
    return bytes(data)


def pinned_review_guidance(repo, commit, changed_paths):
    """Collect a small set of regular base documents for the changed paths and their ancestors."""
    directories = {""}
    for path in changed_paths:
        parts = path.split("/")
        if len(path) <= 220 and path.isprintable() and not {"", ".", ".."}.intersection(parts):
            directories.update("/".join(parts[:depth]) for depth in range(1, len(parts)))
    scopes = sorted(directories, key=lambda path: (path.count("/"), path))[:24]
    names = [f"{directory}/{name}" if directory else name for directory in scopes for name in REVIEW_DOCUMENTS]
    names.append(".github/CONTRIBUTING.md")
    requested = {os.fsencode(name): name for name in names}
    deadline = time.monotonic() + 2
    guidance = []
    remaining = 10_000
    try:
        tree = read_object(repo, ["ls-tree", "-rlz", "--full-tree", commit, "--", *names], deadline, MAX_TREE)
        for record in tree.split(b"\0")[:-1]:
            metadata, path = record.split(b"\t", 1)
            if path not in requested:
                continue
            mode, kind, digest, size = metadata.split()
            if kind != b"blob" or mode not in {b"100644", b"100755"} or int(size) > min(5_000, remaining):
                continue
            content = read_object(repo, ["cat-file", "blob", digest.decode("ascii")], deadline, 5_000)
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if text.strip() and "\0" not in text:
                guidance.append({"path": requested[path], "text": text})
                remaining -= len(content)
    except (OSError, SnapshotError):
        # Repository guidance is advisory. The approved checks still control verification.
        pass
    return guidance


def matching_files(repo, commit, scope, deadline):
    args = ["ls-tree", "-r", "-l", "-z", "--full-tree", commit]
    if scope != ".":
        args.extend(["--", scope])
    tree = read_object(repo, args, deadline, MAX_TREE)
    matches = []
    for record in tree.split(b"\0")[:-1]:
        metadata, name = record.split(b"\t", 1)
        mode, kind, digest, size = metadata.split()
        try:
            path = name.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if (
            kind == b"blob" and mode in {b"100644", b"100755"} and
            path.isprintable() and path.endswith(SOURCE_SUFFIXES)
        ):
            matches.append((path, digest.decode("ascii"), int(size)))
    return matches


def finding_for(commit, path, line, source, rule, scope):
    # The source digest makes the receipt verifiable without persisting code lines or secrets.
    digest = hashlib.sha256(source.encode()).hexdigest()
    identity = json.dumps([commit, path, line, rule], ensure_ascii=False).encode()
    return {
        "id": hashlib.sha256(identity).hexdigest()[:24],
        "rule": rule,
        "title": RULE_NAMES[rule],
        "commit": commit,
        "path": path,
        "line": line,
        "line_sha256": digest,
        "scopes": [scope],
    }


def investigate_scope(repo, commit, scope, deadline):
    outcome = {"path": scope, "state": "complete", "files_checked": 0,
               "note": None, "findings": []}
    try:
        files = matching_files(repo, commit, scope, deadline)
        for path, digest, size in files[:MAX_FILES]:
            if size > MAX_BLOB:
                outcome["state"] = "partial"
                continue
            source = read_object(repo, ["cat-file", "blob", digest], deadline, MAX_BLOB)
            try:
                lines = source.decode("utf-8").splitlines()
            except UnicodeDecodeError:
                outcome["state"] = "partial"
                continue
            outcome["files_checked"] += 1
            for number, line in enumerate(lines, 1):
                comment = COMMENT.match(line)
                rule = comment[1].lower() if comment else None
                if MERGE_MARKER.match(line):
                    rule = "conflict-marker"
                if rule:
                    outcome["findings"].append(finding_for(commit, path, number, line, rule, scope))
                if len(outcome["findings"]) >= MAX_FINDINGS:
                    outcome.update(state="partial", note="Finding limit reached")
                    return outcome
        if len(files) > MAX_FILES:
            outcome.update(state="partial", note="Source file limit reached")
        elif outcome["state"] == "partial":
            outcome["note"] = "Oversized or non-UTF-8 source files were skipped"
    except SnapshotLimit as error:
        outcome.update(state="partial", note=str(error))
    except SnapshotError as error:
        outcome.update(state="failed", note=str(error))
    return outcome


def investigate(repo, commit, scopes):
    """Investigate a full local commit ID with up to three parallel scope readers."""
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise SnapshotError("Provide a full Git commit ID")
    scopes = scopes_for(scopes)
    deadline = time.monotonic() + SWEEP_SECONDS
    resolved = read_object(repo, ["rev-parse", "--verify", f"{commit}^{{commit}}"], deadline, 96)
    if resolved.decode("ascii").strip() != commit:
        raise SnapshotError("The supplied object must be the exact commit")
    with ThreadPoolExecutor(max_workers=3) as workers:
        pending = [workers.submit(investigate_scope, repo, commit, scope, deadline) for scope in scopes]
        reports = [job.result() for job in pending]
    findings = {}
    for report in reports:
        for item in report.pop("findings"):
            if item["id"] in findings:
                findings[item["id"]]["scopes"].extend(item["scopes"])
            else:
                findings[item["id"]] = item
    status = "complete"
    if len(findings) > MAX_FINDINGS or any(report["state"] != "complete" for report in reports):
        status = "partial"
    ordered = sorted(findings.values(), key=lambda row: (row["path"], row["line"], row["rule"]))
    return {"state": status, "reports": reports, "findings": ordered[:MAX_FINDINGS]}
