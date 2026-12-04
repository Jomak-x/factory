"""Local deployment checks and stopped data backups for a single controller."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import posixpath
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import quote

from factory.gitops import execute, git
from factory.live import FactoryLive, GitHubApp, sha
from factory.profiles import Profiles
from factory.sqlite_snapshot import read_stopped_database


ARCHIVE_ROOT = "factory-data"
TRANSIENT_MEMBERS = {f"{ARCHIVE_ROOT}/controller.lock", f"{ARCHIVE_ROOT}/factory.sqlite3-shm"}
DIRTY_BACKUP = ("Factory data has an unclean or unverified worker runtime. Reopen it on the original "
                "runtime and data path, then stop Factory cleanly before moving the data.")


def require_image(docker, image):
    code, _ = execute([*docker, "image", "inspect", image], timeout=15)
    if code:
        raise RuntimeError(f"Preload this pinned image in the configured Docker engine: {image}")


def preflight_subscriptions(live, settings, data):
    from factory.accounts import AccountRoutes
    from factory.codex_broker_probe import BrokerAccountProbe

    if not isinstance(settings, dict):
        raise ValueError("Split Codex requires named broker subscription routes")
    control = live.omnigent.control
    probe = BrokerAccountProbe(control, live.container_user, data)
    accounts = AccountRoutes(settings, broker_probe=probe)
    brokers = [route.broker for route in accounts.routes.values() if route.broker]
    for broker in brokers:
        directory = control.check_credential_directory(broker.credential_directory)
        if directory.is_relative_to(data) or data.is_relative_to(directory):
            raise ValueError("Keep the Codex account outside Factory controller data")
        if live.owner_publish_login:
            live.github.require_separate(directory)
        control.check_account_network(broker.network, broker.egress_proxy)
    if live.container_user.partition(":")[0] == "0":
        result = control.call("info", "--format", "{{json .SecurityOptions}}")
        if result.returncode or "name=rootless" not in result.stdout:
            raise RuntimeError("UID 0 requires the dedicated rootless Docker daemon")
    for image in dict.fromkeys(broker.image for broker in brokers):
        require_image(live.docker, image)
    return accounts


def check_github_installation(github):
    jwt = github.jwt()
    installation = github.request("GET", f"{github.repo_api}/installation", jwt)
    if not isinstance(installation, dict):
        raise RuntimeError("GitHub App installation response is invalid")
    installation_id = installation.get("id")
    app_id = installation.get("app_id")
    account = installation.get("account")
    login = account.get("login") if isinstance(account, dict) else None
    permissions = {"metadata": "read", "contents": "write", "pull_requests": "write", "checks": "read"}
    if github.issue_label:
        permissions["issues"] = "read"
    if (type(installation_id) is not int or installation_id <= 0
            or (github.installation is not None and str(installation_id) != github.installation)
            or type(app_id) is not int or str(app_id) != github.app
            or not isinstance(login, str) or login.casefold() != github.owner.casefold()
            or installation.get("repository_selection") != "selected"
            or "suspended_at" not in installation or installation["suspended_at"] is not None
            or installation.get("permissions") != permissions):
        raise RuntimeError("GitHub App installation must match the configured IDs, account, and permissions")

    # A repository-filtered token would hide extra installation grants from this check.
    issued = github.request("POST", f"/app/installations/{installation_id}/access_tokens", jwt,
                            {"permissions": {"contents": "read"}})
    if not isinstance(issued, dict) or not isinstance(issued.get("token"), str) or not issued["token"]:
        raise RuntimeError("GitHub did not issue an installation inventory token")
    inventory = github.request("GET", "/installation/repositories?per_page=2", issued["token"])
    if not isinstance(inventory, dict):
        raise RuntimeError("GitHub App installation must contain exactly the configured repository")
    repositories = inventory.get("repositories")
    if (type(inventory.get("total_count")) is not int or inventory["total_count"] != 1
            or not isinstance(repositories, list) or len(repositories) != 1 or not isinstance(repositories[0], dict)
            or str(repositories[0].get("full_name", "")).casefold() != github.repository.casefold()):
        raise RuntimeError("GitHub App installation must contain exactly the configured repository")
    return installation_id


def read_live_config(config_path):
    config = json.loads(config_path.read_text())
    if not isinstance(config, dict) or not isinstance(config.get("live"), dict) or not config["live"]:
        raise ValueError("Supply a deployment JSON file with a live section")
    return config


def github_installation(config_path):
    live = read_live_config(config_path)["live"]
    if "github_user" in live:
        raise ValueError("GitHub CLI publishing uses preflight --check-github")
    github = GitHubApp(live["repository"], live, discover_installation=True)
    return check_github_installation(github)


def preflight(config_path, data, check_github=False, *, check_account=None):
    data = data.resolve()
    config = read_live_config(config_path)
    if data.exists() and (not data.is_dir() or data.stat().st_uid != os.getuid() or data.stat().st_mode & 0o077):
        raise ValueError("Factory data must be a private directory owned by the controller account")
    live = FactoryLive(config["live"], data / "repository")
    profiles = Profiles(config)
    profiles.validate_checks(live)
    github_credential = "GitHub CLI login directory" if live.owner_publish_login else "app key permissions"
    if live.omnigent and live.omnigent.subscription_split:
        require_image(live.docker, live.verifier_image)
        accounts = preflight_subscriptions(live, config.get("accounts"), data)
        accounts.validate_profile_routing(profiles)
        print(f"Split Codex configuration, {github_credential}, pinned images, and isolated account networks passed")
        if check_account is not None:
            route = accounts.routes.get(check_account or accounts.default)
            if route is None or route.broker is None:
                raise ValueError("Select a configured Codex broker subscription for the account check")
            accounts.select(route.id)
            print("Codex subscription identity and reported included usage passed")
    else:
        if any(profile.get("builder") for profile in profiles.items.values()):
            raise ValueError("Profile builders require a split Codex subscription deployment")
        if check_account is not None:
            raise ValueError("The account check requires a split Codex subscription deployment")
        for image in (live.goose_image, live.verifier_image):
            require_image(live.docker, image)
        code, internal = execute([
            *live.docker, "network", "inspect", "--format", "{{.Internal}}", live.goose_network,
        ], timeout=15)
        if code or internal.strip() != "true":
            raise RuntimeError("The configured Goose network is missing or is not internal")
        print(f"Live configuration, {github_credential}, pinned images, and internal Docker network passed")
    if check_github:
        if live.owner_publish_login:
            token = live.github.token("publish")
        else:
            check_github_installation(live.github)
            token = live.github.token("checkout")
        checked = live.github.request(
            "GET", f"{live.github.repo_api}/git/ref/heads/{quote(live.base_branch, safe='/')}", token,
        )
        sha(checked["object"]["sha"])
        if live.owner_publish_login:
            print(f"GitHub CLI login as {live.owner_publish_login}, repository push permission, and base branch access passed")
        else:
            print("Single-repository GitHub App installation and read-only base branch access passed")


def archive_path(name):
    parts = name.split("/")
    if parts[0] != ARCHIVE_ROOT or any(part in ("", ".", "..") for part in parts):
        raise ValueError("Factory archive entries must stay inside factory-data")


def validate_member(member):
    archive_path(member.name)
    if member.issym():
        archive_path(posixpath.normpath(posixpath.join(posixpath.dirname(member.name), member.linkname)))
    elif member.islnk():
        archive_path(member.linkname)
    elif not member.isdir() and not member.isfile():
        raise ValueError("Factory archives can contain only directories, regular files and internal links")
    return member


def validate_members(members):
    entries = {}
    for member in members:
        validate_member(member)
        if member.name in entries:
            raise ValueError("Factory archive contains a duplicate entry")
        entries[member.name] = member
    if ARCHIVE_ROOT not in entries or not entries[ARCHIVE_ROOT].isdir():
        raise ValueError("Factory archive needs a real factory-data root directory")
    for member in members:
        parent = posixpath.dirname(member.name)
        while parent:
            if parent in entries and not entries[parent].isdir():
                raise ValueError("Factory archive entry traverses a non-directory")
            parent = posixpath.dirname(parent)
        if member.islnk() and (member.linkname not in entries or not entries[member.linkname].isfile()):
            raise ValueError("Factory archive hard links must reference an archived regular file")


def validate_links(data):
    root = data.resolve()
    for directory, subdirs, files in os.walk(root):
        for name in (*subdirs, *files):
            path = Path(directory) / name
            if path.is_symlink() and (Path(os.readlink(path)).is_absolute() or not path.resolve().is_relative_to(root)):
                raise ValueError("Factory data contains a symbolic link outside its portable root")


def read_backup_database(connection):
    if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RuntimeError("The Factory SQLite integrity check failed")
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"projects", "runs", "events"} <= tables:
        raise ValueError("The database does not contain the Factory tables")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
    if "state" not in columns:
        raise ValueError("The database does not contain Factory run state")
    commits = set()
    needs_repository = False
    for column in ("base_sha", "candidate_sha"):
        if column in columns:
            for (commit,) in connection.execute(f"""SELECT DISTINCT {column} FROM runs
                WHERE state NOT IN ('merged','cancelled') AND {column} IS NOT NULL"""):
                commits.add(sha(commit))
            pinned = connection.execute(f"SELECT 1 FROM runs WHERE {column} IS NOT NULL LIMIT 1").fetchone()
            needs_repository |= pinned is not None
    project_columns = {row[1] for row in connection.execute("PRAGMA table_info(projects)")}
    if "chat_snapshot" in project_columns:
        for (commit,) in connection.execute("""SELECT DISTINCT json_extract(chat_snapshot,'$.base_sha') FROM projects
            WHERE json_extract(chat_snapshot,'$.base_sha') IS NOT NULL"""):
            commits.add(sha(commit))
    event_columns = {row[1] for row in connection.execute("PRAGMA table_info(events)")}
    if "kind" in event_columns:
        needs_repository |= connection.execute("""SELECT 1 FROM events
            WHERE kind IN ('pinned','candidate','verification','takeover_saved','taken_over','account_pause','publish_intent')
            LIMIT 1""").fetchone() is not None
    runtime_columns = {row[1] for row in connection.execute("PRAGMA table_info(worker_runtime)")}
    runtime = (connection.execute("SELECT clean FROM worker_runtime WHERE id=1").fetchone()
               if {"id", "clean"} <= runtime_columns else None)
    needs_repository |= bool(commits)
    if runtime is not None:
        return commits, needs_repository, runtime != (1,)
    fence = " OR worker_fence IS NOT NULL" if "worker_fence" in columns else ""
    interrupted = connection.execute(f"""SELECT 1 FROM runs
        WHERE state IN ('build','verify','review','publish','stopping'){fence} LIMIT 1""").fetchone()
    return commits, needs_repository, interrupted is not None


def validate_repository(mirror, commits):
    dot_git = mirror / ".git"
    git_dir = dot_git if dot_git.exists() or dot_git.is_symlink() else mirror
    directories = [git_dir, git_dir / "objects", git_dir / "refs"]
    if (any(path.is_symlink() or not path.is_dir() for path in directories)
            or any(path.is_symlink() or not path.is_file() for path in (git_dir / "HEAD", git_dir / "config"))):
        raise ValueError("Factory evidence needs a self-contained bare or demo Git repository")
    objects = git_dir / "objects"
    dependencies = (git_dir / "commondir", git_dir / "shallow", objects / "info/alternates",
                    objects / "info/http-alternates", *objects.glob("pack/*.promisor"))
    if any(path.exists() or path.is_symlink() for path in dependencies):
        raise ValueError("Factory Git evidence cannot use alternates, linked worktrees or partial mirrors")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
           "GIT_NO_REPLACE_OBJECTS": "1"}
    location = f"--git-dir={git_dir}"
    config = ["git", location, "config", "--local", "--no-includes"]
    code, _ = execute([*config, "--name-only", "--get-regexp",
                       r"^(core\.worktree|extensions\.partialclone|include\.path|includeif\..*\.path)$"],
                      cwd=mirror, env=env)
    if code != 1:
        raise ValueError("Factory Git evidence cannot use external config or partial mirrors")
    promisor = subprocess.run([*config, "--type=bool", "--get-regexp", r"^remote\..*\.promisor$"],
                              text=True, capture_output=True, cwd=mirror, env=env, timeout=60)
    if promisor.returncode not in (0, 1) or any(not line.endswith(" false") for line in promisor.stdout.splitlines()):
        raise ValueError("Factory Git evidence cannot use partial mirrors")
    git(mirror, location, "fsck", "--no-dangling", env=env)
    if commits:
        expected = sorted(commits)
        result = subprocess.run(["git", location, "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                                input="\n".join(expected) + "\n", text=True, capture_output=True,
                                cwd=mirror, env=env, timeout=60)
        if result.returncode or result.stdout.splitlines() != [f"{commit} commit" for commit in expected]:
            raise ValueError("Factory Git evidence is missing an exact commit needed to resume a run")


def validate_data(data):
    db_path = data / "factory.sqlite3"
    mirror = data / "repository"
    if db_path.is_symlink() or not db_path.is_file():
        raise ValueError("Factory data needs a real factory.sqlite3 database file")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file()):
            raise ValueError("Factory SQLite sidecars must be regular files")
    validate_links(data)
    with read_stopped_database(db_path) as connection:
        commits, needs_repository, dirty = read_backup_database(connection)
    if mirror.is_symlink() or ((mirror.exists() or needs_repository) and not mirror.is_dir()):
        raise ValueError("Factory data needs a real repository directory for its Git evidence")
    if mirror.is_dir():
        validate_repository(mirror, commits)
    return dirty


def backup(data, archive):
    data, archive = data.resolve(), archive.absolute()
    if archive.resolve().is_relative_to(data):
        raise ValueError("Place the backup outside the active data directory")
    if archive.exists() or archive.is_symlink():
        raise FileExistsError("The backup destination already exists")
    lock_path = data / "controller.lock"
    if lock_path.is_symlink() or (lock_path.exists() and not lock_path.is_file()):
        raise ValueError("Factory controller lock must be a regular file")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Stop the Factory controller before creating a backup") from None
        dirty = validate_data(data)
        with tempfile.NamedTemporaryFile(dir=archive.parent, prefix=".factory-backup-", suffix=".tar.gz") as temporary:
            os.chmod(temporary.name, 0o600)
            with tarfile.open(fileobj=temporary, mode="w:gz") as bundle:
                bundle.add(data, arcname=ARCHIVE_ROOT, filter=lambda entry: (
                    None if entry.name in TRANSIENT_MEMBERS else validate_member(entry)
                ))
            temporary.flush()
            os.fsync(temporary.fileno())
            os.link(temporary.name, archive)
    print(f"Backed up Factory data to {archive}")
    if dirty:
        print(DIRTY_BACKUP, file=sys.stderr)


def restore(archive, data):
    destination = data.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Restore to a new directory that does not exist")
    with tempfile.TemporaryDirectory(prefix=".factory-restore-", dir=destination.parent) as temporary:
        staged = Path(temporary) / ARCHIVE_ROOT
        with tarfile.open(archive, "r:gz") as bundle:
            members = bundle.getmembers()
            validate_members(members)
            retained = [member for member in members if member.name not in TRANSIENT_MEMBERS]
            bundle.extractall(temporary, members=retained, filter="data")
        staged.chmod(0o700)
        dirty = validate_data(staged)
        destination.mkdir(mode=0o700)
        try:
            staged.rename(destination)
        except OSError:
            if destination.exists() and not any(destination.iterdir()):
                destination.rmdir()
            raise
    print(f"Restored verified Factory data to {destination}")
    if dirty:
        print(DIRTY_BACKUP, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    check = actions.add_parser("preflight")
    check.add_argument("--config", required=True, type=Path)
    check.add_argument("--data", required=True, type=Path)
    check.add_argument("--check-github", action="store_true", help="Verify read-only installed App access")
    check.add_argument("--check-account", nargs="?", const="", metavar="ROUTE",
                       help="Check a broker subscription without inference. Omit ROUTE to check the configured default.")
    install = actions.add_parser("github-installation", help="Print the verified GitHub App installation ID")
    install.add_argument("--config", required=True, type=Path)
    for name in ("backup", "restore"):
        action = actions.add_parser(name)
        action.add_argument("--data", required=True, type=Path)
        action.add_argument("--archive", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.action == "preflight":
            preflight(args.config, args.data, args.check_github, check_account=args.check_account)
        elif args.action == "github-installation":
            print(github_installation(args.config))
        elif args.action == "backup":
            backup(args.data, args.archive)
        else:
            restore(args.archive, args.data)
    except (RuntimeError, ValueError, OSError, KeyError, subprocess.TimeoutExpired, tarfile.TarError, sqlite3.Error) as error:
        parser.exit(1, f"Factory {args.action} failed: {error}\n")


if __name__ == "__main__":
    main()
