"""Discover upstream changes and prepare verified, reviewable Factory updates."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import tomllib
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .repair import BLOCKED_OVERLAY, OVERLAYS, apply_proposal, proposal_revisions


INVENTORY = Path("deploy/upstream/inventory.json")
SHA = re.compile(r"[0-9a-f]{40}")
ENTRY_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
VALUE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:+~ -]{0,95}")
VERSION = re.compile(r"v?(\d+(?:[._-]\d+){1,3})")
MAX_RESPONSE = 8 * 1024 * 1024
MODES = {"observe", "inherited", "review", "text", "controller", "npm", "vendored", "overlay"}
SKILL_PATH = re.compile(r"[A-Za-z0-9_./-]+/SKILL\.md")


def run(*command, cwd=None, timeout=90, binary=False):
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("GH_TOKEN", "GITHUB_TOKEN", "FACTORY_STAGE_TOKEN"))}
    environment["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(command, cwd=cwd, env=environment, capture_output=True, text=not binary,
                          check=True, timeout=timeout).stdout


def relative(value):
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or str(path) != value or value == ".":
        raise ValueError(f"Invalid inventory path: {value}")
    return value


def inventory(root):
    data = json.loads((root / INVENTORY).read_text())
    entries = data["components"]
    ids = {entry["id"] for entry in entries}
    if len(ids) != len(entries) or any(not ENTRY_ID.fullmatch(key) for key in ids):
        raise ValueError("Inventory component IDs must be unique and valid")
    skills = [relative(item["file"]) for item in data["skills"]]
    if len(set(skills)) != len(skills):
        raise ValueError("Inventory skill paths must be unique")
    for entry in entries:
        if entry["mode"] not in MODES or not entry.get("check"):
            raise ValueError(f"Invalid update policy for {entry['id']}")
        if entry["mode"] == "inherited" and entry["owner"] not in ids:
            raise ValueError(f"Unknown parent component for {entry['id']}")
        for pin in entry.get("pins", []):
            relative(pin["file"])
            if re.compile(pin["pattern"]).groups != 1:
                raise ValueError(f"Pin selector must capture one value for {entry['id']}")
        for path, upstream in entry.get("files", {}).items():
            relative(path)
            relative(upstream)
    for path, owners in data["manifests"].items():
        relative(path)
        if not owners or any(owner not in ids for owner in owners):
            raise ValueError(f"Unknown component in {path}")
    for skill in data["skills"]:
        if skill["owner"] != "factory" and skill["owner"] not in ids:
            raise ValueError(f"Unknown skill source for {skill['file']}")
        for path in skill["used_by"]:
            relative(path)
    return data


def dependency_names(path, file):
    if path.endswith("package.json"):
        metadata = json.loads(file.read_text())
        return {name for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
                for name in metadata.get(section, {})}
    if path.endswith("pyproject.toml"):
        metadata = tomllib.loads(file.read_text())
        project = metadata.get("project", {})
        dependencies = (project.get("dependencies", []) + metadata.get("build-system", {}).get("requires", [])
                        + [dep for group in project.get("optional-dependencies", {}).values() for dep in group])
        return {re.match(r"[A-Za-z0-9_.-]+", dep).group().lower() for dep in dependencies}
    if re.search(r"(?:^|/)requirements[^/]*\.txt$", path):
        return {match.group().lower() for line in file.read_text().splitlines()
                if (match := re.match(r"[A-Za-z0-9][A-Za-z0-9_.-]*", line))}
    if path.startswith(".github/workflows/"):
        return set(re.findall(r"\buses:\s*([\w.-]+/[\w./-]+)@", file.read_text()))
    return set()


def check_coverage(root, data):
    entries = {entry["id"]: entry for entry in data["components"]}
    registered = {entry["file"]: set(entry["used_by"]) for entry in data["skills"]}
    if (root / ".git").exists():
        tracked = set(run("git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", cwd=root).split("\0"))
    else:
        # Factory's offline verifier receives a clean source snapshot without Git metadata.
        tracked = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    actual = {name for name in tracked if name.endswith("/SKILL.md")}
    missing = actual.symmetric_difference(registered)
    if missing:
        raise ValueError("Skill file and inventory differ: " + ", ".join(sorted(missing)))
    for name in sorted(tracked):
        if not re.search(r"(?:requirements[^/]*\.txt|[^/]*requirements\.lock|package(?:-lock)?\.json|"
                         r"pyproject\.toml|Dockerfile[^/]*|[^/]*\.Dockerfile|[^/]*\.ref)$", name) and not (
            name.startswith(".github/workflows/") and name.endswith((".yml", ".yaml"))
        ):
            continue
        if name not in data["manifests"]:
            raise ValueError(f"External dependency manifest is missing from the inventory: {name}")
        expected = {entries[owner]["upstream"]["name"] for owner in data["manifests"][name]}
        absent = dependency_names(name, root / name) - expected
        if absent:
            raise ValueError(f"Dependencies missing from {name} inventory: {', '.join(sorted(absent))}")
    use = {path: set() for path in registered}
    for name in sorted(tracked):
        if re.search(r"(?:^|/)(?:profiles|live)[^/]*\.json$", name):
            profiles = json.loads((root / name).read_text())
            for profile in profiles.get("profiles", {}).values():
                for skill in profile.get("skills", []):
                    path = relative(str(PurePosixPath(profiles["skills_dir"]) / skill["file"]))
                    if path not in use:
                        raise ValueError(f"Profile skill is missing from inventory: {path}")
                    digest = hashlib.sha256((root / path).read_bytes()).hexdigest()
                    if digest != skill["sha256"]:
                        raise ValueError(f"Profile skill digest drift: {path}")
                    use[path].add(name)
        if name.startswith("integrations/") and name.endswith("/config.yaml"):
            config = (root / name).read_text()
            header = re.search(r"^skills:[^\n]*", config, re.MULTILINE)
            if not header or header.group() == "skills: []":
                continue
            if header.group().strip() != "skills:":
                raise ValueError(f"Use a block list for registered skills in {name}")
            block = re.split(r"\n[^\s#]", config[header.end():], maxsplit=1)[0]
            for line in block.splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                match = re.fullmatch(r"\s+-\s+([a-z0-9-]+)\s*", line)
                if not match:
                    raise ValueError(f"Unsupported skill registration in {name}")
                path = str(PurePosixPath(name).parent / "skills" / match[1] / "SKILL.md")
                if path not in use:
                    raise ValueError(f"Agent skill is missing from inventory: {path}")
                use[path].add(name)
    for name in registered:
        if registered[name] != use[name]:
            raise ValueError(f"Agent or profile registrations missing from skill inventory: {name}")


def read_url(url, *, github=False, raw=False, limit=MAX_RESPONSE):
    headers = {"Accept": "application/vnd.github+json"} if github else {}
    if github and (token := os.getenv("GH_TOKEN")):
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=20) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Upstream response exceeded its size limit")
    return data.decode() if raw else json.loads(data)


def api(path):
    return read_url("https://api.github.com" + path, github=True)


def version(value):
    match = VERSION.fullmatch(value)
    return tuple(int(part) for part in re.split(r"[._-]", match[1])) if match else ()


def safe_value(value):
    if not isinstance(value, str) or not VALUE.fullmatch(value):
        raise ValueError("Upstream returned an unsupported version or revision")
    return value


def latest(source):
    kind, name = source["kind"], source["name"]
    if kind == "release":
        if series := source.get("series"):
            refs = api(f"/repos/{name}/git/matching-refs/tags/v{series}.")
            values = [item["ref"].removeprefix("refs/tags/v") for item in refs]
            versions = [item for item in values if version(item)]
            if not versions:
                raise ValueError("Upstream did not return a stable release for this series")
            return max(versions, key=version)
        release = api(f"/repos/{name}/releases/latest")
        tag = release["tag_name"]
        if source.get("commit"):
            return api(f"/repos/{name}/commits/{quote(tag, safe='')}")["sha"]
        return tag.removeprefix("rust-").removeprefix("v")
    if kind == "ref":
        return api(f"/repos/{name}/commits/{quote(source['ref'], safe='')}")["sha"]
    if kind == "fork":
        diff = api(f"/repos/{name}/compare/main...{quote(source['fork'], safe=':')}")
        return f"{diff['ahead_by']} ahead, {diff['behind_by']} behind".replace(",", "")
    if kind == "pypi":
        return read_url(f"https://pypi.org/pypi/{quote(name, safe='')}/json")["info"]["version"]
    if kind == "npm":
        return read_url(f"https://registry.npmjs.org/{quote(name, safe='')}/latest")["version"]
    if kind == "docker":
        return read_url(f"https://hub.docker.com/v2/repositories/{name}/tags/{source['tag']}")["digest"]
    if kind == "neon":
        models = read_url("https://neon.com/models.json")["neon"]["models"]
        return f"{len(models)} public models"
    if kind == "ubuntu":
        return read_url("https://changelogs.ubuntu.com/meta-release-lts", raw=True).split("Version: ")[-1].splitlines()[0]
    if kind == "gnu":
        page = read_url(f"https://ftp.gnu.org/gnu/{name}/", raw=True)
        values = set(re.findall(rf"{name}-(\d+(?:\.\d+){{1,3}})\.tar", page))
        return max(values, key=version)
    if kind == "debian":
        distribution = source["distribution"]
        release = read_url(f"https://deb.debian.org/debian/dists/{distribution}/Release", raw=True)
        suite = re.search(r"^Suite: ([a-z0-9-]+)$", release, re.MULTILINE)[1]
        catalog = read_url(f"https://api.ftp-master.debian.org/madison?package={name}&text=1", raw=True)
        rows = [[field.strip() for field in line.split("|")] for line in catalog.splitlines()]
        versions = {row[1] for row in rows if len(row) == 4 and row[2] in {distribution, suite}
                    and {"amd64", "arm64"} <= set(re.split(r",\s*", row[3]))}
        if len(versions) != 1:
            raise ValueError("Could not identify the shared Debian distribution package")
        return versions.pop()
    raise ValueError(f"Unknown upstream type: {kind}")


def current(root, entry):
    values = set()
    for pin in entry.get("pins", []):
        file = root / pin["file"]
        if not file.is_file() and entry.get("optional"):
            return None
        match = re.search(pin["pattern"], file.read_text(), re.MULTILINE)
        if not match:
            raise ValueError(f"Could not read pin from {pin['file']}")
        values.add(safe_value(match[1]))
    if len(values) > 1:
        raise ValueError("The tracked pins disagree")
    return next(iter(values), entry.get("current", "operator"))


def upstream_files(entry, commit):
    result = {}
    for local, remote in entry["files"].items():
        url = quote(remote, safe="/")
        reply = api(f"/repos/{entry['upstream']['name']}/contents/{url}?ref={commit}")
        if reply["encoding"] != "base64" or reply["type"] != "file":
            raise ValueError("Vendored source was not returned as a file")
        data = base64.b64decode(reply["content"])
        if not data or len(data) > 24_000:
            raise ValueError("Vendored file is empty or too large")
        data.decode("utf-8")
        result[local] = data
    return result


def inherited_skills(entry, pin):
    name = entry["upstream"]["name"]
    tree = api(f"/repos/{name}/commits/{pin}")["commit"]["tree"]["sha"]
    result = api(f"/repos/{name}/git/trees/{tree}?recursive=1")
    if result.get("truncated"):
        raise ValueError("Upstream source tree was incomplete")
    return sorted(item["path"] for item in result["tree"]
                  if item["type"] == "blob" and SKILL_PATH.fullmatch(item["path"]))


def overlay_lineage(entry, current, candidate):
    if not SHA.fullmatch(current) or not SHA.fullmatch(candidate):
        raise ValueError('Expected exact Omnigent commits')
    repo = entry['upstream']['name']
    comparison = api(f'/repos/{repo}/compare/{current}...{candidate}?per_page=1')
    status = comparison['status']
    merge_base = comparison['merge_base_commit']['sha']
    if status == 'ahead' and merge_base == current:
        return 'candidate', ''
    if status in {'identical', 'behind'} and merge_base == candidate:
        return 'current', 'The pinned Omnigent commit already contains this candidate.'
    if status == 'diverged':
        return 'blocked', 'Candidate is on a different Omnigent lineage. Keep the pinned host.'
    raise ValueError('Could not verify the Omnigent upgrade lineage')


def discover(root, entry, repair_revisions=None):
    result = {"id": entry["id"], "label": entry["label"], "status": "observed"}
    vendored = None
    try:
        pinned = current(root, entry)
        result["current"] = pinned
        if entry["mode"] == "inherited":
            result["detail"] = f"Updated with {entry['owner']}"
            return result, vendored
        if entry['id'] == 'omnigent-host' and repair_revisions and repair_revisions[0] == pinned:
            candidate = repair_revisions[1]
        else:
            candidate = safe_value(latest(entry['upstream']))
        result["candidate"] = candidate
        if entry["mode"] == "overlay":
            result["skills"] = inherited_skills(entry, pinned)
        if pinned is None:
            result["status"] = "pending"
        elif pinned == candidate or (version(pinned) and version(candidate) and version(candidate) <= version(pinned)):
            result["status"] = "current"
        elif entry['mode'] == 'overlay':
            status, detail = overlay_lineage(entry, pinned, candidate)
            result['status'] = status
            if detail:
                result['detail'] = detail
        elif entry["mode"] == "vendored":
            if not SHA.fullmatch(candidate):
                raise ValueError("Expected an immutable skill source commit")
            vendored = upstream_files(entry, candidate)
            result["status"] = ("current" if all((root / path).read_bytes() == data for path, data in vendored.items())
                                else "candidate")
        elif entry["mode"] == "review":
            result.update(status="blocked", detail="Coupled integration pins or assets need review.")
        elif entry["mode"] != "observe":
            result["status"] = "candidate"
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        # Keep provider bodies and upstream prose out of the staging handoff.
        detail = f"Upstream returned HTTP {error.code}." if isinstance(error, HTTPError) else "Pin or upstream lookup failed."
        result.update(status="error", detail=detail)
    return result, vendored


def replace_value(file, pattern, old, new):
    data = file.read_text()
    matched = False

    def replace(match):
        nonlocal matched
        if match[1] != old:
            return match[0]
        matched = True
        start, end = match.span(1)
        offset = match.start()
        return match[0][:start-offset] + new + match[0][end-offset:]

    updated = re.sub(pattern, replace, data, flags=re.MULTILINE)
    if not matched:
        raise ValueError("Tracked pin moved")
    file.write_text(updated)


def edit_paths(entry):
    files = {pin["file"] for pin in entry.get("pins", [])}
    if entry["mode"] == "npm":
        files.add(str(PurePosixPath(entry["pins"][0]["file"]).with_name("package-lock.json")))
    if entry["mode"] == "controller":
        files.add("deploy/controller.requirements.lock")
    if entry["mode"] == "vendored":
        files.update(entry["files"])
        files.add("integrations/firstmate/test_firstmate.py")
    return files


def check_overlay(root, entry, commit):
    if not SHA.fullmatch(commit):
        raise ValueError("Expected an immutable Omnigent release commit")
    with tempfile.TemporaryDirectory(prefix="factory-upstream-overlay-") as scratch:
        run("git", "init", "--bare", "--quiet", cwd=scratch)
        run("git", "fetch", "--quiet", "--depth=1", "--no-tags",
            f"https://github.com/{entry['upstream']['name']}.git", commit, cwd=scratch, timeout=180)
        run(sys.executable, "integrations/omnigent/native/check_upgrade.py", scratch, commit, cwd=root)


def apply(root, entry, result, vendored):
    paths = edit_paths(entry)
    before = {path: (root / path).read_bytes() for path in paths}
    old, candidate = result["current"], result["candidate"]
    try:
        if entry["mode"] in {"text", "controller", "npm"}:
            if not version(old) or not version(candidate) or version(old)[0] != version(candidate)[0]:
                raise ValueError("Major or nonstandard releases require review")
        if entry["mode"] == "overlay":
            check_overlay(root, entry, candidate)
        if entry["mode"] == "vendored":
            skill = next(path for path in vendored if path.endswith("/SKILL.md"))
            test = root / "integrations/firstmate/test_firstmate.py"
            license_file = next(path for path in vendored if path.endswith("/LICENSE"))
            for label, path in (("SKILL", skill), ("LICENSE", license_file)):
                replace_value(test, rf'{label}_SHA256 = "([0-9a-f]{{64}})"',
                              hashlib.sha256(before[path]).hexdigest(), hashlib.sha256(vendored[path]).hexdigest())
            guide = root / "integrations/firstmate/README.md"
            guide.write_text(guide.read_text().replace(old, candidate).replace(old[:7], candidate[:7]))
            for path, data in vendored.items():
                (root / path).write_bytes(data)
            return
        for pin in entry["pins"]:
            replace_value(root / pin["file"], pin["pattern"], old, candidate)
        if entry["mode"] == "npm":
            run("npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund",
                "--registry=https://registry.npmjs.org", cwd=(root / entry["pins"][0]["file"]).parent, timeout=180)
        if entry["mode"] == "controller":
            lock = "deploy/controller.requirements.lock"
            run("uv", "pip", "compile", "--python-version", "3.12", "--generate-hashes", "--no-header",
                "requirements.txt", "--output-file", lock, cwd=root, timeout=180)
            output = root / lock
            header = "\n".join(before[lock].decode().splitlines()[:2])
            output.write_text(f"{header}\n{output.read_text()}")
    except (ValueError, OSError, subprocess.SubprocessError):
        for path, data in before.items():
            (root / path).write_bytes(data)
        raise


def write_report(path, report):
    path.write_text(json.dumps(report, indent=2) + "\n")


def result_paths(entry, result):
    return edit_paths(entry) | (OVERLAYS if entry['mode'] == 'overlay' and result.get('repair') else set())


def scan(root, data, report_path, report_only=False, repair_commit=None):
    if not report_only and run("git", "status", "--porcelain", cwd=root).strip():
        raise ValueError("Apply updates in a clean disposable checkout")
    entries = data["components"]
    if not report_only and not os.environ.get("CI"):
        raise ValueError("Use a disposable CI checkout to prepare changes")
    base = run("git", "rev-parse", "HEAD", cwd=root).strip()
    if not SHA.fullmatch(base):
        raise ValueError("Expected a Git commit for the maintenance report")
    repair_revisions = None
    if repair_commit and not report_only:
        repair_revisions = proposal_revisions(root, repair_commit, base)
    results = []
    with ThreadPoolExecutor(max_workers=6) as workers:
        for entry, (result, vendored) in zip(entries, workers.map(lambda item: discover(root, item, repair_revisions), entries)):
            if result["status"] == "candidate" and not report_only:
                try:
                    apply(root, entry, result, vendored)
                except (ValueError, OSError, subprocess.SubprocessError):
                    if entry['id'] == 'omnigent-host' and apply_proposal(root, repair_commit, base, entry, result, apply):
                        result.update(status='prepared', repair=repair_commit, detail='Omnigent repaired the Factory overlay.')
                    else:
                        detail = BLOCKED_OVERLAY if entry['mode'] == 'overlay' else 'Automatic pin preparation failed.'
                        result.update(status='blocked', detail=detail)
                else:
                    result["status"] = "prepared"
            results.append(result)
    write_report(report_path, {"schema": 1, "base": base, "deliver": not report_only,
                               "skills": [item["file"] for item in data["skills"]], "entries": results})


def finalize(root, data, report_path, patch, passed):
    report = json.loads(report_path.read_text())
    expected = set()
    entries = {entry["id"]: entry for entry in data["components"]}
    for item in report["entries"]:
        if item["status"] != "prepared":
            continue
        if passed:
            item["status"] = "passed"
            expected.update(result_paths(entries[item['id']], item))
        else:
            item.update(status="blocked", detail="The combined update failed Factory acceptance or packaged verification.")
    base = report["base"]
    if not SHA.fullmatch(base):
        raise ValueError("Invalid maintenance report base")
    current = set(run("git", "diff", "--name-only", base, "-z", cwd=root).split("\0")) - {""}
    if passed and (current - expected or (expected and not current)):
        raise ValueError("The proposed changes do not match the approved update paths")
    patch.write_bytes(run("git", "diff", "--binary", base, cwd=root, binary=True) if passed else b"")
    write_report(report_path, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "scan", "finalize"))
    parser.add_argument("--report", type=Path)
    parser.add_argument("--patch", type=Path)
    parser.add_argument("--passed", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--repair-commit")
    args = parser.parse_args()
    root = Path.cwd()
    try:
        data = inventory(root)
        if args.action == "check":
            check_coverage(root, data)
            print("Upstream inventory covers the tracked skill registrations and dependency manifests.")
        elif args.action == "scan":
            check_coverage(root, data)
            scan(root, data, args.report, args.report_only, args.repair_commit)
        else:
            finalize(root, data, args.report, args.patch, args.passed)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"Factory upstream maintenance: {error}")


if __name__ == "__main__":
    main()
