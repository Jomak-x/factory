"""Git operations used by the controller. Executed without inherited credentials."""
import os
import re
import signal
import subprocess
from pathlib import Path


class Interrupted(Exception):
    pass


class TransientFailure(RuntimeError):
    retryable = True


class DraftBaseMoved(RuntimeError):
    message = "GitHub base moved after verification. A fresh candidate and checks are required."

    def __init__(self):
        super().__init__(self.message)


class WorkerFenceError(RuntimeError):
    fence_scope = "docker"


def execute(args, *, cwd=None, env=None, timeout=60, interrupted=lambda: False):
    env = env if env is not None else {
        "PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
    }
    if interrupted():
        raise Interrupted()
    with subprocess.Popen(
        args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", start_new_session=True,
    ) as proc:
        elapsed = 0
        while True:
            try:
                output, _ = proc.communicate(timeout=min(0.2, timeout - elapsed))
                return proc.returncode, output[-16000:]
            except subprocess.TimeoutExpired:
                elapsed += 0.2
                cancel = interrupted()
                if cancel or elapsed >= timeout:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.communicate()
                    if cancel:
                        raise Interrupted()
                    return 124, "Command timed out"


def git(path: Path, *args, env=None):
    code, output = execute(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Factory",
         "-c", "user.email=factory@example.invalid", *args], cwd=path, env=env,
    )
    if code:
        raise RuntimeError(f"Git {args[0]} failed: {output[:500]}")
    return output.strip()


def safe_ref(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.\/-]{0,150}", value) or ".." in value:
        raise ValueError("Invalid Git reference")
    return value
