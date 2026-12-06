"""Stage and activate only Factory releases built by CI from the current GitHub main."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, build_opener
from zipfile import BadZipFile, ZipFile


COMMIT = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
WORKFLOW = ".github/workflows/factory-ci.yml"
BUNDLE_NAME = "factory-release.tar.gz"
MAX_DOWNLOAD = 768 * 1024**2
MAX_UNPACKED = 2 * 1024**3
ALLOWED_ROOTS = {"factory", "host-wheels", "controller-wheels", "bootstrap", "manifest.json"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private(path, *, directory):
    path = Path(path)
    require(path.is_absolute() and path.resolve() == path, f"Use an absolute, nonsymlink path for {path.name}")
    info = path.stat()
    require((path.is_dir() if directory else path.is_file()) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077, f"{path.name} must be private and owned by the release user")
    return path


def read_config(config_file):
    config = json.loads(private(config_file, directory=False).read_text())
    require(isinstance(config["repository"], str) and REPOSITORY.fullmatch(config["repository"])
            and type(config["repository_id"]) is int and config["repository_id"] > 0, "Pin a GitHub repository and ID")
    config["root"] = private(config["root"], directory=True)
    config["gh_config_dir"] = private(config["gh_config_dir"], directory=True)
    gh = Path(config["gh"])
    require(gh.is_absolute() and gh.is_file(), "Set the absolute path to the operator-installed gh binary")
    config["gh"] = gh
    units = config["units"]
    require(isinstance(units, list) and units and all(
        isinstance(unit, str) and re.fullmatch(r"[a-zA-Z0-9_.@-]+\.(?:service|socket|target)", unit)
        and not unit.startswith("-") for unit in units
    ), "Configure the ordered systemd user units for this stack")
    require(len(set(units)) == len(units), "Systemd units must be unique")
    health = config["health"]
    require(isinstance(health, list) and len(health) >= 2 and len(set(health)) == len(health),
            "Configure separate Factory and Omnigent health URLs")
    for address in health:
        url = urlsplit(address)
        require(url.scheme == "http" and url.hostname == "127.0.0.1" and url.port and not url.username
                and not url.password and not url.query and not url.fragment, "Health checks must use loopback URLs")
    state = [private(item, directory=True) for item in config["state"]]
    require(len(state) >= 2 and len(set(state)) == len(state), "Configure both persistent state directories")
    for item in state:
        others = [config["root"], config["gh_config_dir"], *(other for other in state if other != item)]
        require(all(not item.is_relative_to(other) and not other.is_relative_to(item) for other in others),
                "Release files, GitHub credentials, and persistent state directories must be separate")
    config["state"] = state
    config["factory_data"] = private(config["factory_data"], directory=True)
    require(config["factory_data"] in state, "Factory data must be one of the stopped snapshot directories")
    return config


class GitHub:
    def __init__(self, config):
        self.repo = config["repository"]
        self.repo_id = config["repository_id"]
        self.gh = config["gh"]
        self.env = {
            "PATH": os.environ["PATH"], "HOME": os.environ["HOME"],
            "GH_CONFIG_DIR": str(config["gh_config_dir"]), "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1",
        }

    def api(self, endpoint, output=subprocess.PIPE):
        result = subprocess.run(
            [self.gh, "api", "--hostname", "github.com", "--method", "GET", f"repos/{self.repo}{endpoint}"],
            env=self.env, stdout=output, stderr=subprocess.DEVNULL, timeout=120, check=False,
        )
        if result.returncode:
            raise RuntimeError(f"GitHub could not read the release metadata or artifact for {self.repo}")
        return json.loads(result.stdout) if output == subprocess.PIPE else None

    def main(self):
        repo = self.api("")
        require(repo["id"] == self.repo_id and repo["full_name"].casefold() == self.repo.casefold()
                and repo["default_branch"] == "main", "GitHub repository identity or default branch changed")
        ref = self.api("/git/ref/heads/main")
        commit = ref["object"]["sha"]
        require(ref["ref"] == "refs/heads/main" and COMMIT.fullmatch(commit), "GitHub did not return an exact main SHA")
        return commit

    def artifact(self, commit):
        query = urlencode({"branch": "main", "event": "push", "head_sha": commit})
        runs = self.api(f"/actions/workflows/factory-ci.yml/runs?{query}")["workflow_runs"]
        if not runs:
            return None
        run = runs[0]
        require(run["path"] == WORKFLOW and run["event"] == "push" and run["head_branch"] == "main"
                and run["head_sha"] == commit and run["repository"]["id"] == self.repo_id
                and run["head_repository"]["id"] == self.repo_id, "Workflow run did not build the configured main")
        if run["status"] != "completed" or run["conclusion"] != "success":
            return None
        run_id, attempt = run["id"], run["run_attempt"]
        require(type(run_id) is int and run_id > 0 and type(attempt) is int and attempt > 0,
                "GitHub returned invalid workflow run identifiers")
        name = f"factory-main-{commit}-{attempt}"
        entries = self.api(f"/actions/runs/{run_id}/artifacts?{urlencode({'name': name})}")["artifacts"]
        entries = [entry for entry in entries if entry["name"] == name and not entry["expired"]]
        if not entries:
            return None
        require(len(entries) == 1, "Expected one immutable release artifact for this workflow attempt")
        artifact_id = entries[0]["id"]
        require(type(artifact_id) is int and artifact_id > 0, "GitHub returned an invalid artifact ID")
        artifact = self.api(f"/actions/artifacts/{artifact_id}")
        digest = artifact.get("digest")
        identity = artifact.get("workflow_run") or {}
        require(artifact["id"] == artifact_id and artifact["name"] == name and artifact["expired"] is False
                and re.fullmatch("sha256:[0-9a-f]{64}", digest or "") and 0 < artifact["size_in_bytes"] <= MAX_DOWNLOAD
                and identity.get("id") == run_id and identity.get("head_sha") == commit
                and identity.get("head_branch") == "main" and identity.get("repository_id") == self.repo_id
                and identity.get("head_repository_id") == self.repo_id, "Release artifact metadata was incomplete or inconsistent")
        return artifact_id, digest

    def download(self, artifact, destination):
        artifact_id, digest = artifact
        archive = destination.parent / "download.zip"
        with archive.open("xb") as output:
            self.api(f"/actions/artifacts/{artifact_id}/zip", output=output)
        with archive.open("rb") as source:
            require(archive.stat().st_size <= MAX_DOWNLOAD and "sha256:" + hashlib.file_digest(source, "sha256").hexdigest() == digest,
                    "Downloaded release archive did not match the GitHub artifact digest")
        with ZipFile(archive) as source:
            entries = source.infolist()
            require(len(entries) == 1 and entries[0].filename == BUNDLE_NAME
                    and 0 < entries[0].file_size <= MAX_DOWNLOAD, "GitHub artifact must contain one release bundle")
            with source.open(entries[0]) as bundle, destination.open("xb") as output:
                shutil.copyfileobj(bundle, output)


def unpack(bundle, destination, commit):
    with tarfile.open(bundle, "r:gz") as archive:
        seen = set()
        size = 0
        for member in archive:
            path = PurePosixPath(member.name)
            size += member.size
            require(not path.is_absolute() and path.parts and ".." not in path.parts and path not in seen
                    and path.parts[0] in ALLOWED_ROOTS and (member.isfile() or member.isdir())
                    and size <= MAX_UNPACKED and len(seen) < 40_000, "Release bundle contains an unsupported path or file")
            seen.add(path)
            archive.extract(member, destination, filter="data")
    manifest = json.loads((destination / "manifest.json").read_text())
    require(manifest["schema"] == 1 and manifest["factory_commit"] == commit and manifest["python"] == "3.12"
            and manifest["platform"] == "linux-x86_64" and COMMIT.fullmatch(manifest["omnigent_commit"])
            and COMMIT.fullmatch(manifest["omnigent_tree"]), "Release manifest does not match the requested runtime")
    pin = (destination / "factory/deploy/release/omnigent.ref").read_text().strip()
    require(pin == manifest["omnigent_commit"], "The packaged Omnigent revision differs from Factory's tracked pin")
    return manifest


def run(*args, timeout=120, cwd=None):
    subprocess.run(args, check=True, timeout=timeout, cwd=cwd)


def install_runtime(destination):
    require(sys.version_info[:2] == (3, 12) and sys.platform == "linux" and os.uname().machine == "x86_64",
            "The release wheelhouse requires CPython 3.12 on Linux x86_64")
    host = sorted((destination / "host-wheels").glob("*.whl"))
    controller = sorted((destination / "controller-wheels").glob("*.whl"))
    seed = list((destination / "bootstrap").glob("pip-*.whl"))
    require(host and controller and len(seed) == 1, "The release is missing its offline dependency or installer wheels")
    venv = destination / "venv"
    run(sys.executable, "-m", "venv", "--without-pip", str(venv))
    python = venv / "bin/python"
    run(python, "-Ic", "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); runpy.run_module('pip', run_name='__main__')",
        seed[0], "install", "--no-index", "--no-deps", seed[0])
    run(python, "-Im", "pip", "install", "--no-index", "--no-deps", *host)
    run(python, "-Im", "pip", "install", "--no-index", "--no-deps", *controller)
    run(python, "-Im", "pip", "check")
    run(python, "-Ic", """
from pathlib import Path
import omnigent
import omnigent_client
import omnigent_factory_board.plugin
import omnigent_factory_extension.plugin
assert Path(omnigent.__file__).with_name("server").joinpath("static/web-ui/index.html").is_file()
""")
    run(python, "-c", "from factory.app import make_app", cwd=destination / "factory")
    require(os.access(destination / "factory/deploy/omnigent/relay.sh", os.X_OK),
            "The packaged Omnigent relay launcher is not executable")


def stage(bundle, destination, commit, digest, installer=install_runtime):
    if destination.exists():
        receipt = json.loads((destination / "installed.json").read_text())
        require(receipt["factory_commit"] == commit and receipt["artifact_digest"] == digest,
                "Installed release identity differs from the current successful build")
        return receipt
    destination.mkdir(mode=0o700)
    try:
        manifest = unpack(bundle, destination, commit)
        installer(destination)
        receipt = {**manifest, "artifact_digest": digest}
        (destination / "installed.json").write_text(json.dumps(receipt, sort_keys=True) + "\n")
        return receipt
    except BaseException:
        shutil.rmtree(destination)
        raise


def switch(current, release):
    with tempfile.TemporaryDirectory(prefix=".pointer-", dir=current.parent) as staging:
        pointer = Path(staging) / "current"
        pointer.symlink_to(release)
        os.replace(pointer, current)


def current_release(config):
    pointer = config["root"] / "current"
    if not pointer.is_symlink():
        require(not pointer.exists(), "The current release path must be a symlink")
        return None
    release = pointer.resolve(strict=True)
    require(release.parent == config["root"] / "releases" and COMMIT.fullmatch(release.name)
            and (release / "installed.json").is_file(), "The active pointer must name a prepared release")
    return release


def ensure_private_workspaces_released(factory_data):
    database = factory_data / "factory.sqlite3"
    if not database.exists():
        return
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='repository_reservations'").fetchone():
            return
        claim = db.execute("""SELECT 1 FROM repository_reservations c JOIN runs r ON r.id=c.run_id
            WHERE c.kind='takeover' AND c.attempt=r.attempt AND r.state!='taken_over' LIMIT 1""").fetchone()
        if claim is None and db.execute("SELECT 1 FROM sqlite_schema WHERE name='events'").fetchone():
            # A merged PR's retained checkout can be opened without reserving repository edit paths.
            claim = db.execute("""SELECT 1 FROM runs r JOIN events grant_event ON grant_event.run_id=r.id
                WHERE r.state='merged' AND grant_event.kind='ci_repair_takeover'
                  AND json_extract(grant_event.data,'$.attempt')=r.attempt
                  AND json_extract(grant_event.data,'$.candidate_sha')=r.candidate_sha
                  AND NOT EXISTS (SELECT 1 FROM events closed WHERE closed.run_id=r.id
                                  AND closed.kind='repository_released' AND closed.idx>grant_event.idx)
                LIMIT 1""").fetchone()
    require(claim is None, "Release editing access to the private repair workspace on its current controller "
            "before switching or restoring releases")


def ensure_idle(factory_data):
    ensure_private_workspaces_released(factory_data)
    database = factory_data / "factory.sqlite3"
    if not database.exists():
        return
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1) as db:
        active = db.execute("""
            SELECT 1 FROM projects p
            WHERE p.status='active' AND (
                p.issue_intake=1 OR EXISTS (
                    SELECT 1 FROM runs r WHERE r.project_id=p.id
                    AND r.state IN ('queued', 'build', 'verify', 'review', 'publish', 'awaiting_ci', 'stopping')
                )
            ) LIMIT 1
        """).fetchone()
        if active is None and any(column[1] == "mayhem_exited" for column in db.execute("PRAGMA table_info(projects)")):
            active = db.execute("""
                SELECT 1 FROM projects p JOIN runs r ON r.project_id=p.id
                WHERE p.mayhem_exited=1 AND r.state IN ('build', 'verify', 'review', 'publish', 'awaiting_ci', 'stopping')
                LIMIT 1
            """).fetchone()
    require(active is None, "Factory has active dispatch. Wait for it to settle or pause it before promotion")


class Services:
    def __init__(self, config):
        self.units = config["units"]
        self.health = config["health"]
        self.http = build_opener(ProxyHandler({}))

    def stop(self):
        run("systemctl", "--user", "stop", *reversed(self.units))
        for unit in self.units:
            status = subprocess.check_output(
                ["systemctl", "--user", "show", "--property=ActiveState", "--value", unit], text=True, timeout=10,
            ).strip()
            require(status in {"inactive", "failed"}, "Could not confirm that the whole stack stopped")

    def start(self):
        run("systemctl", "--user", "start", *self.units)

    def healthy(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                for unit in self.units:
                    run("systemctl", "--user", "is-active", "--quiet", unit, timeout=5)
                for address in self.health:
                    with self.http.open(address, timeout=2) as response:
                        require(response.status == 200 and response.geturl() == address, "The service health URL redirected")
                return
            except (URLError, OSError, subprocess.SubprocessError):
                time.sleep(2)
        raise RuntimeError("The Factory and Omnigent services did not become healthy")


def snapshot(config):
    backup = Path(tempfile.mkdtemp(prefix="stopped-", dir=config["root"] / "backups"))
    for index, source in enumerate(config["state"]):
        shutil.copytree(source, backup / str(index), symlinks=True)
    return backup


def restore(config, backup):
    for index, destination in enumerate(config["state"]):
        # Keep the attempted migration for inspection and restore into the same configured path.
        retained = Path(tempfile.mkdtemp(prefix=".factory-rollback-", dir=destination.parent))
        shutil.copytree(backup / str(index), retained / "restore", symlinks=True)
        os.rename(destination, retained / "attempt")
        try:
            os.rename(retained / "restore", destination)
        except OSError:
            os.rename(retained / "attempt", destination)
            raise


def activate(config, services, release, github):
    root = config["root"]
    current = root / "current"
    previous = current_release(config)
    ensure_idle(config["factory_data"])
    journal = root / "promotion.json"
    try:
        services.stop()
        ensure_idle(config["factory_data"])
        require(github.main() == release.name, "GitHub main advanced before promotion")
        backup = snapshot(config)
        with journal.open("x") as output:
            json.dump({"previous": str(previous) if previous else None, "candidate": str(release),
                       "backup": str(backup)}, output)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        if previous:
            services.start()
        raise
    try:
        switch(current, release)
        services.start()
        services.healthy()
    except BaseException:
        services.stop()
        # The candidate may have handed back a checkout after the stopped snapshot.
        ensure_private_workspaces_released(config["factory_data"])
        restore(config, backup)
        if previous:
            switch(current, previous)
            services.start()
            services.healthy()
        elif current.is_symlink():
            current.unlink()
        journal.unlink()
        raise
    journal.unlink()
    print(f"Activated Factory main {release.name}")


def update(config, *, prepare_only=False):
    root = config["root"]
    with (root / "update.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not (root / "promotion.json").exists(), "A stopped snapshot and interrupted promotion need inspection")
        for name in ("releases", "backups"):
            (root / name).mkdir(mode=0o700, exist_ok=True)
            private(root / name, directory=True)
        github = GitHub(config)
        commit = github.main()
        destination = root / "releases" / commit
        if current_release(config) == destination:
            print(f"Factory already uses main {commit}")
            return
        artifact = github.artifact(commit)
        if artifact is None:
            print(f"Waiting for a successful release build on main {commit}")
            return
        with tempfile.TemporaryDirectory(prefix=".fetch-", dir=root) as scratch:
            bundle = Path(scratch) / BUNDLE_NAME
            github.download(artifact, bundle)
            receipt = stage(bundle, destination, commit, artifact[1])
        print(f"Prepared Factory {commit} with Omnigent {receipt['omnigent_commit']}")
        if not prepare_only:
            activate(config, Services(config), destination, github)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    sync = actions.add_parser("update")
    sync.add_argument("--config", type=Path, required=True)
    sync.add_argument("--prepare-only", action="store_true")
    verify = actions.add_parser("verify-bundle")
    verify.add_argument("bundle", type=Path)
    verify.add_argument("commit")
    verify.add_argument("--browser", action="store_true")
    verify.add_argument("--firstmate", action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "update":
            update(read_config(args.config), prepare_only=args.prepare_only)
        else:
            require(COMMIT.fullmatch(args.commit), "Use the exact Factory commit of this release")
            with tempfile.TemporaryDirectory(prefix="factory-release-verify-") as scratch:
                candidate = Path(scratch) / args.commit
                stage(args.bundle, candidate, args.commit, None)
                if args.firstmate:
                    run(str(candidate / "venv/bin/python"), "-m", "unittest", "discover", "-s",
                        "integrations/firstmate", "-v", cwd=candidate / "factory", timeout=120)
                if args.browser:
                    # The existing acceptance test starts the installed wheel from outside its source.
                    (candidate / ".venv").symlink_to(candidate / "venv")
                    run(sys.executable, str(candidate / "factory/integrations/omnigent/native/tests/smoke_native_pr.py"),
                        str(candidate), "--installed-host", "--factory-release", args.commit,
                        "--output", str(Path(scratch) / "browser"), timeout=360)
            print(f"Verified offline install of Factory {args.commit}")
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error, tarfile.TarError,
            BadZipFile, subprocess.SubprocessError) as error:
        print(f"Factory release did not complete. {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
