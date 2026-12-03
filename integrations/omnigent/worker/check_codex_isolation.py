"""Test the Codex worker's nested sandbox with an unsigned-in, offline fixture."""

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from uuid import uuid4

DEFAULT_IMAGE = "factory-omnigent-worker:b4d8705-codex-0.172.0"
CANARY_PATH = "/run/factory-probe-credential"
PROBE_RESULT = "factory-codex-sandbox-write-ok\n"
OUTER_PROBE = r"""set -eu
test "$(cat /run/factory-probe-credential)" = "factory-dummy-credential"
echo factory-outer-sentinel-readable
exec codex \
  -c 'default_permissions="factory-probe"' \
  -c 'permissions.factory-probe.filesystem={"/"="read", "/workspace"="write", "/run/factory-probe-credential"="none"}' \
  -c 'permissions.factory-probe.network.enabled=false' \
  sandbox -- /bin/sh -ec '
    if cat /run/factory-probe-credential >/dev/null 2>&1; then
      echo "Factory isolation probe: the tool could read the dummy credential" >&2
      exit 3
    fi
    test "$(cat /workspace/input)" = "factory-workspace-readable"
    printf "%s\n" "factory-codex-sandbox-write-ok" > /workspace/result
  '
"""


def docker_text(docker, *args):
    return subprocess.run(
        [*docker, *args], capture_output=True, text=True, timeout=15, check=True,
    ).stdout.strip()


def check(image, host, scratch, worker_user):
    docker = ["docker", *(["--host", host] if host else [])]
    image_id = docker_text(docker, "image", "inspect", "--format", "{{.Id}}", image)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Docker did not report a local image digest")
    rootless = "name=rootless" in (json.loads(docker_text(docker, "info", "--format", "{{json .SecurityOptions}}")) or [])
    user = worker_user or ("0:0" if rootless else f"{os.getuid()}:{os.getgid()}")
    if not re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", user):
        raise ValueError("The worker user must be a numeric UID:GID")
    if int(user.split(":", 1)[0]) == 0 and not rootless:
        raise ValueError("UID 0 requires a rootless Docker daemon")

    with tempfile.TemporaryDirectory(prefix="factory-codex-sandbox-", dir=scratch) as directory:
        root = Path(directory).resolve()
        if any(char in str(root) for char in ",\r\n"):
            raise ValueError("The scratch path cannot contain commas or line breaks")
        workspace = root / "workspace"
        workspace.mkdir(mode=0o700)
        (workspace / "input").write_text("factory-workspace-readable\n")
        credential = root / "dummy-credential"
        credential.write_text("factory-dummy-credential\n")
        credential.chmod(0o600)
        name = "factory-codex-sandbox-" + uuid4().hex
        command = [
            *docker, "run", "--rm", "--name", name, "--pull", "never", "--init", "--network", "none",
            "--user", user, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "128", "--memory", "1536m", "--cpus", "1",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m,mode=1777", "--workdir", "/workspace",
            "--mount", f"type=bind,src={workspace},dst=/workspace",
            "--mount", f"type=bind,src={credential},dst={CANARY_PATH},readonly",
            "--entrypoint", "/bin/sh", image_id, "-ec", OUTER_PROBE,
        ]
        try:
            process = subprocess.run(command, capture_output=True, text=True, timeout=45)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run([*docker, "rm", "--force", name], capture_output=True, timeout=10, check=False)
            raise

        output = workspace / "result"
        saw_outer = "factory-outer-sentinel-readable" in process.stdout.splitlines()
        verified = (process.returncode == 0 and saw_outer and output.is_file()
                    and output.read_text() == PROBE_RESULT)
        status = "unavailable" if not saw_outer else ("passed" if verified else "failed")
        return {
            "status": status,
            "worker_image": image_id,
            "worker_user": user,
            "dummy_credential_visible_to_outer_worker": saw_outer,
            "sandbox_read_blocked_and_workspace_write_proved": verified,
            "process_exit_code": process.returncode,
            "diagnostic": process.stderr.strip()[-640:] if not verified else "",
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="Local Codex worker image or digest")
    parser.add_argument("--docker-host", default=os.environ.get("FACTORY_DOCKER_HOST"))
    parser.add_argument("--scratch", type=Path, help="Private local directory reachable by the Docker daemon")
    parser.add_argument("--worker-user", help="Configured worker UID:GID for the selected daemon")
    args = parser.parse_args()
    try:
        result = check(args.image, args.docker_host, args.scratch, args.worker_user)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "unavailable", "diagnostic": str(error)[:640]}, indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return {"passed": 0, "failed": 1, "unavailable": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
