#!/usr/bin/python3
"""Install the pinned, workspace-contained Pi harness for a connected Linux host."""

import argparse
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


NEON_HOST = re.compile(r"https://br-[a-z0-9-]+-api\.ai\.[a-z0-9.-]+\.neon\.tech")
NEON_TOKEN = re.compile(r"nt_live_[A-Za-z0-9_.-]{16,512}")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
ADAPTIVE_CLAUDE = re.compile(r"claude-(?:opus|sonnet|haiku|fable)-5(?:-\d+)?")
ADAPTIVE_CLAUDE_4 = {"claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-4-6"}
PROVIDER = "neon"
OMNIGENT_PROVIDER = "neon-pi"
SERVICE = "omnigent-pi-neon-catalog.service"
TIMER = "omnigent-pi-neon-catalog.timer"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass(frozen=True)
class Host:
    home: Path
    node_dir: Path
    credential_dir: Path
    host_config_dir: Path
    host_data_dir: Path
    version: str

    @property
    def root(self):
        return self.home / ".local/share/factory/pi-neon"

    @property
    def pi_dir(self):
        return self.home / ".pi/agent"

    @property
    def package(self):
        return self.root / self.version

    @property
    def cli(self):
        return self.package / "node_modules/.bin/pi"

    @property
    def launcher(self):
        return self.home / ".local/bin/pi"

    @property
    def token_file(self):
        return self.credential_dir / "gateway.token"

    def environment(self):
        return {**os.environ, "PATH": f"{self.node_dir / 'bin'}:{os.defpath}:{os.environ.get('PATH', '')}"}


def read_object(path, *, missing=None):
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        if missing is None:
            raise
        return missing
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return data


def read_host(path, version=None):
    data = read_object(path)
    directories = {key: Path(data[key]).expanduser().resolve(strict=True) for key in (
        "node_dir", "credential_dir", "host_config_dir", "host_data_dir"
    )}
    if not all(directory.is_dir() for directory in directories.values()):
        raise ValueError("The Node, credential, configuration, and data directories must exist")
    version = version or data["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Pi must be pinned to a release version")
    return Host(home=Path.home().resolve(), version=version, **directories)


def private_text(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"{path.name} must be a private file owned by the VPS user")
    return path.read_text().strip()


def atomic_write(path, content, mode=0o600):
    if path.is_symlink():
        raise ValueError(f"Refusing to replace {path.name} symlink")
    if path.is_file() and path.read_text() == content and stat.S_IMODE(path.stat().st_mode) == mode:
        return
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as staging:
        pending = Path(staging.name)
        staging.write(content)
        staging.flush()
        os.fchmod(staging.fileno(), mode)
        os.fsync(staging.fileno())
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def write_object(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def model_wire(model_id, lab, base):
    if lab == "anthropic":
        wire = {"api": "anthropic-messages", "baseUrl": base + "/anthropic"}
        if ADAPTIVE_CLAUDE.fullmatch(model_id) or model_id in ADAPTIVE_CLAUDE_4:
            wire["compat"] = {"forceAdaptiveThinking": True}
        return wire
    if lab == "openai" and not model_id.startswith("gpt-oss-"):
        return {"api": "openai-responses", "baseUrl": base + "/openai/v1"}
    if lab == "google" and model_id.startswith("gemini-"):
        return {"api": "google-generative-ai", "baseUrl": base + "/gemini/v1beta"}
    return {"compat": {"supportsDeveloperRole": False, "supportsStore": False}}


def chat_models(live, public, base):
    models = []
    excluded = Counter()
    for row in live:
        model_id = row["id"]
        if not MODEL_ID.fullmatch(model_id):
            raise ValueError("Neon returned an invalid model identifier")
        if row.get("enabled") is not True:
            excluded["unavailable"] += 1
            continue
        model = public[model_id]
        operation = model.get("type", "chat")
        if model.get("released") is False or operation != "chat" or "text" not in model["modalities"]["output"]:
            excluded[operation] += 1
            continue
        cost = model["cost"]
        models.append({
            "id": model_id,
            "name": f"{model['name']} (Neon)",
            "reasoning": bool(model.get("reasoning")),
            "input": [kind for kind in ("text", "image") if kind in model["modalities"]["input"]],
            "cost": {"input": cost["input"], "output": cost["output"],
                     "cacheRead": cost.get("cache_read", 0), "cacheWrite": cost.get("cache_write", 0)},
            "contextWindow": model["limit"]["context"],
            "maxTokens": model["limit"]["output"],
            **model_wire(model_id, model["lab"], base),
        })
    if not models or len({entry["id"] for entry in models}) != len(models):
        raise ValueError("Neon returned an empty or duplicate chat catalog")
    return models, excluded


def fetch_provider(host):
    base = private_text(host.credential_dir / "gateway.url")
    token = private_text(host.token_file)
    if not NEON_HOST.fullmatch(base) or not NEON_TOKEN.fullmatch(token):
        raise ValueError("Expected a Neon branch gateway origin and its scoped invoke credential")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(base + "/v1/models", headers={"Authorization": "Bearer " + token})
    with opener.open(request, timeout=20) as response:
        live = json.load(response)["data"]
    with opener.open("https://neon.com/models.json", timeout=20) as response:
        public = json.load(response)["neon"]["models"]
    models, excluded = chat_models(live, public, base)
    print(f"Neon catalog: {len(live)} entries, {len(models)} Pi chat models, {dict(excluded)}")
    return {
        "name": "Neon AI Gateway",
        "baseUrl": base + "/v1",
        "api": "openai-completions",
        "apiKey": f"!/usr/bin/cat {shlex.quote(str(host.token_file))}",
        "authHeader": True,
        "models": models,
    }


def write_catalog(host, provider):
    host.pi_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = host.pi_dir / "models.json"
    catalog = read_object(path, missing={})
    catalog.setdefault("providers", {})[PROVIDER] = provider
    write_object(path, catalog)


def host_config_update(host):
    import yaml
    from omnigent.onboarding.provider_config import set_default_provider

    path = host.host_config_dir / "config.yaml"
    original = path.read_text() if path.exists() else ""
    config = yaml.safe_load(original) or {}
    providers = dict(config.get("providers", {}))
    desired = {"kind": "subscription", "cli": "pi"}
    if OMNIGENT_PROVIDER in providers and any(providers[OMNIGENT_PROVIDER].get(key) != value for key, value in desired.items()):
        raise ValueError(f"The existing Omnigent {OMNIGENT_PROVIDER} provider has a different purpose")
    providers.setdefault(OMNIGENT_PROVIDER, desired)
    configured = set_default_provider(providers, OMNIGENT_PROVIDER, "pi")
    if configured != config.get("providers"):
        config["providers"] = configured
        return yaml.safe_dump(config, sort_keys=False)
    return None


def install_package(host, lock_dir):
    if host.package.exists():
        if not host.cli.is_file() or (host.package / "package-lock.json").read_bytes() != (lock_dir / "package-lock.json").read_bytes():
            raise ValueError("The installed Pi directory differs from this package lock")
        return
    with tempfile.TemporaryDirectory(prefix=".install-", dir=host.root) as scratch:
        stage = Path(scratch) / "package"
        stage.mkdir(mode=0o700)
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(lock_dir / name, stage / name)
        subprocess.run([host.node_dir / "bin/npm", "ci", "--prefix", stage,
                        "--registry=https://registry.npmjs.org", "--ignore-scripts", "--no-audit", "--no-fund"],
                       check=True, env=host.environment())
        version = subprocess.check_output([stage / "node_modules/.bin/pi", "--version"],
                                          text=True, env=host.environment()).strip()
        if version != host.version:
            raise ValueError("The installed Pi binary reported a different version")
        stage.rename(host.package)


def install_timer(host):
    units = host.home / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    atomic_write(units / SERVICE, "[Unit]\nDescription=Refresh Neon models for Pi\n\n[Service]\nType=oneshot\n"
                 "ExecStart=%h/.local/share/factory/pi-neon/pi_neon.py sync\n", mode=0o644)
    atomic_write(units / TIMER, "[Unit]\nDescription=Refresh the Neon Pi picker\n\n[Timer]\n"
                 "OnActiveSec=6h\nOnUnitActiveSec=6h\nAccuracySec=5m\n\n[Install]\nWantedBy=timers.target\n", mode=0o644)
    for command in (["daemon-reload"], ["enable", "--now", TIMER]):
        subprocess.run(["systemctl", "--user", *command], check=True)


def install(config_path, *, refresh_timer):
    source = Path(__file__).resolve()
    lock_dir = source.with_name("pi-neon")
    version = read_object(lock_dir / "package.json")["dependencies"]["@earendil-works/pi-coding-agent"]
    host = read_host(config_path, version)
    runtime = host.root / source.name
    if (host.launcher.exists() or host.launcher.is_symlink()) and host.launcher.resolve() != runtime:
        raise ValueError("The VPS already has a separate Pi launcher at ~/.local/bin/pi")
    merged_host_config = host_config_update(host)
    subprocess.run(["/usr/bin/bwrap", "--unshare-user", "--ro-bind", "/", "/", "/usr/bin/true"], check=True)
    provider = fetch_provider(host)
    host.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    install_package(host, lock_dir)
    write_catalog(host, provider)
    settings_path = host.pi_dir / "settings.json"
    settings = read_object(settings_path, missing={})
    if "defaultProvider" not in settings:
        ids = {entry["id"] for entry in provider["models"]}
        settings["defaultProvider"] = PROVIDER
        settings["defaultModel"] = "gpt-6-luna" if "gpt-6-luna" in ids else sorted(ids)[0]
    patterns = settings.get("enabledModels", [])
    settings["enabledModels"] = list(dict.fromkeys([*patterns, "neon/*"]))
    settings.setdefault("retry", {"enabled": False})
    write_object(settings_path, settings)
    atomic_write(runtime, source.read_text(), mode=0o700)
    write_object(host.root / "config.json", {key: str(getattr(host, key)) for key in (
        "node_dir", "credential_dir", "host_config_dir", "host_data_dir", "version"
    )})
    if merged_host_config is not None:
        atomic_write(host.host_config_dir / "config.yaml", merged_host_config)
    host.launcher.parent.mkdir(parents=True, exist_ok=True)
    if not host.launcher.is_symlink():
        host.launcher.symlink_to(runtime)
    if refresh_timer:
        install_timer(host)
    print(f"Installed Pi {host.version} for the connected Omnigent host")


def sandbox_command(host, workspace, state, config, args):
    command = ["/usr/bin/bwrap", "--die-with-parent", "--unshare-user", "--unshare-pid", "--unshare-ipc",
               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run",
               "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve", "--tmpfs", "/tmp",
               "--tmpfs", pwd.getpwuid(os.getuid()).pw_dir]
    for path in (host.package, host.node_dir, host.token_file):
        command.extend(("--ro-bind", str(path), str(path)))
    for path in (workspace, state):
        command.extend(("--bind", str(path), str(path)))
    return [*command, "--ro-bind", str(config / "models.json"), str(config / "models.json"),
            "--chdir", str(workspace), "--setenv", "PI_CODING_AGENT_DIR", str(config),
            "--setenv", "XDG_CACHE_HOME", str(config / "cache"), "--unsetenv", "SSH_AUTH_SOCK",
            "--", str(host.cli), *args]


def launch(host, args):
    env = host.environment()
    if args == ["--version"] or (args and args[0] == "--list-models" and len(args) <= 2):
        os.execve(host.cli, [str(host.cli), *args], env)
    if bridge := env.get("OMNIGENT_PI_NATIVE_BRIDGE_DIR"):
        state = Path(bridge).resolve(strict=True)
        if state.parent != host.host_data_dir / "pi-native":
            raise ValueError("Pi expected a per-session Omnigent bridge directory")
    else:
        state = host.root / "terminal-state"
        state.mkdir(mode=0o700, exist_ok=True)
    workspace = Path.cwd().resolve()
    if workspace == host.home:
        workspace = state / "scratch"
        workspace.mkdir(mode=0o700, exist_ok=True)
    elif not (workspace.is_relative_to(host.home) or workspace.is_relative_to("/tmp")) or workspace == Path("/tmp"):
        raise ValueError("Select a project directory under the VPS user home or /tmp for Pi")

    config = state / "neon-pi-config"
    config.mkdir(mode=0o700, exist_ok=True)
    atomic_write(config / "models.json", (host.pi_dir / "models.json").read_text())
    if not (config / "settings.json").exists():
        atomic_write(config / "settings.json", (host.pi_dir / "settings.json").read_text())
    (config / "cache").mkdir(mode=0o700, exist_ok=True)
    command = sandbox_command(host, workspace, state, config, args)
    os.execve(command[0], command, env)


def main():
    installed = Path.home() / ".local/share/factory/pi-neon/config.json"
    if Path(sys.argv[0]).name == "pi":
        launch(read_host(installed), sys.argv[1:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    installer = subparsers.add_parser("install")
    installer.add_argument("--config", type=Path, required=True)
    installer.add_argument("--no-refresh-timer", action="store_true")
    subparsers.add_parser("sync")
    args = parser.parse_args()
    if args.action == "install":
        install(args.config, refresh_timer=not args.no_refresh_timer)
    else:
        host = read_host(installed)
        write_catalog(host, fetch_provider(host))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Pi Neon: {error}")
