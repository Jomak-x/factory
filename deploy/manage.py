"""Local deployment checks and stopped data backups for a single controller."""
import argparse
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import tarfile
import tempfile
from urllib.parse import quote

from factory.gitops import execute, git
from factory.live import FactoryLive, GitHubApp, sha
from factory.profiles import Profiles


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
    github = GitHubApp(live["repository"], live, discover_installation=True)
    return check_github_installation(github)


def preflight(config_path, data, check_github=False, *, check_account=None):
    data = data.resolve()
    config = read_live_config(config_path)
    if data.exists() and (not data.is_dir() or data.stat().st_uid != os.getuid() or data.stat().st_mode & 0o077):
        raise ValueError("Factory data must be a private directory owned by the controller account")
    live = FactoryLive(config["live"], data / "repository")
    profiles = Profiles(config)
    if live.omnigent and live.omnigent.subscription_split:
        require_image(live.docker, live.verifier_image)
        accounts = preflight_subscriptions(live, config.get("accounts"), data)
        accounts.validate_profile_routing(profiles)
        print("Split Codex configuration, app key permissions, pinned images, and isolated account networks passed")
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
        print("Live configuration, app key permissions, pinned images, and internal Docker network passed")
    if check_github:
        check_github_installation(live.github)
        token = live.github.token("checkout")
        checked = live.github.request(
            "GET", f"{live.github.repo_api}/git/ref/heads/{quote(live.base_branch, safe='/')}", token,
        )
        sha(checked["object"]["sha"])
        print("Single-repository GitHub App installation and read-only base branch access passed")


def validate_data(data):
    db_path = data / "factory.sqlite3"
    mirror = data / "repository"
    if not db_path.is_file() or not mirror.is_dir():
        raise ValueError("The data directory does not contain a Factory database and Git evidence")
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise RuntimeError("The Factory SQLite integrity check failed")
    git(mirror, "fsck", "--no-dangling")


def backup(data, archive):
    data, archive = data.resolve(), archive.absolute()
    if archive.resolve().is_relative_to(data):
        raise ValueError("Place the backup outside the active data directory")
    if archive.exists() or archive.is_symlink():
        raise FileExistsError("The backup destination already exists")
    with (data / "controller.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Stop the Factory controller before creating a backup") from None
        validate_data(data)
        with tempfile.NamedTemporaryFile(dir=archive.parent, prefix=".factory-backup-", suffix=".tar.gz") as temporary:
            os.chmod(temporary.name, 0o600)
            with tarfile.open(fileobj=temporary, mode="w:gz") as bundle:
                bundle.add(data, arcname="factory-data", filter=lambda entry: (
                    None if entry.name == "factory-data/controller.lock" else entry
                ))
            temporary.flush()
            os.fsync(temporary.fileno())
            os.link(temporary.name, archive)
    print(f"Backed up Factory data to {archive}")


def restore(archive, data):
    destination = data.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Restore to a new directory that does not exist")
    with tempfile.TemporaryDirectory(prefix=".factory-restore-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "factory-data"
        # The data filter blocks path escapes, unsafe special files, and external symlinks.
        with tarfile.open(archive, "r:gz") as bundle:
            members = bundle.getmembers()
            if not members or any(
                entry.name != "factory-data" and not entry.name.startswith("factory-data/")
                for entry in members
            ):
                raise ValueError("This is not a Factory backup archive")
            bundle.extractall(temporary, members=members, filter="data")
        staged.chmod(0o700)
        validate_data(staged)
        destination.mkdir(mode=0o700)
        try:
            staged.rename(destination)
        except OSError:
            if destination.exists() and not any(destination.iterdir()):
                destination.rmdir()
            raise
    print(f"Restored verified Factory data to {destination}")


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
    except (RuntimeError, ValueError, OSError, KeyError, tarfile.TarError, sqlite3.Error) as error:
        parser.exit(1, f"Factory {args.action} failed: {error}\n")


if __name__ == "__main__":
    main()
