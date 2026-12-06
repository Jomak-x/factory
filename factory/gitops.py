"""Git operations used by the controller. Executed without inherited credentials."""
import os
import re
import selectors
import signal
import subprocess
import time
from pathlib import Path


class Interrupted(Exception):
    pass


class TransientFailure(RuntimeError):
    retryable = True


class DraftBaseMoved(RuntimeError):
    message = "GitHub base moved after verification. A fresh candidate and checks are required."

    def __init__(self):
        super().__init__(self.message)


class PreviousDraftEdited(RuntimeError):
    def __init__(self, branch, number, previous_sha, expected_digest):
        super().__init__("The previous draft description was edited on GitHub.")
        self.branch, self.number = branch, number
        self.previous_sha, self.expected_digest = previous_sha, expected_digest


class PublishedDraftEdited(RuntimeError):
    def __init__(self, branch, number):
        super().__init__(f"Draft #{number} changed after the verified commit reached {branch}.")
        self.branch, self.number = branch, number


class WorkerFenceError(RuntimeError):
    fence_scope = "docker"


class RequiredOutputLines:
    """Match complete lines without retaining noisy verifier output."""

    def __init__(self, lines):
        if (not isinstance(lines, list) or not 1 <= len(lines) <= 8
                or any(not isinstance(line, str) or not 1 <= len(line) <= 160
                       or not line.isprintable() or line != line.strip() for line in lines)
                or len(set(lines)) != len(lines)):
            raise ValueError("Verifier required_output_lines must contain one to eight unique, printable lines")
        self.lines = {line.encode(): line for line in lines}
        self.limit = max(map(len, self.lines)) + 1  # Leave room for CRLF.
        self.pending = b""
        self.observed = None

    def feed(self, chunk):
        if self.observed is None:
            self.observed = set()
        if not chunk:
            chunk = b"\n"
        *complete, tail = chunk.split(b"\n")
        for part in complete:
            if self.pending is not None:
                raw = (self.pending + part).removesuffix(b"\r")
                if raw in self.lines:
                    self.observed.add(self.lines[raw])
            self.pending = b""
        if self.pending is not None:
            self.pending = self.pending + tail if len(self.pending) + len(tail) <= self.limit else None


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


def git_prefix(path: Path, *args, byte_limit):
    """Read an exact stdout prefix and detect overflow without buffering the rest."""
    env = {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    command = ["git", "-c", "core.hooksPath=/dev/null", *args]
    deadline = time.monotonic() + 30
    output = bytearray()
    with subprocess.Popen(
        command, cwd=path, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
    ) as proc, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        try:
            while len(output) <= byte_limit:
                if not selector.select(max(0, deadline - time.monotonic())):
                    raise RuntimeError("Git comparison timed out")
                chunk = os.read(proc.stdout.fileno(), min(4096, byte_limit + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
            if len(output) > byte_limit:
                return bytes(output[:byte_limit]), True
            if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise RuntimeError("Git comparison failed")
            return bytes(output), False
        except subprocess.TimeoutExpired:
            raise RuntimeError("Git comparison timed out") from None
        finally:
            proc.stdout.close()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    proc.kill()


def safe_ref(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.\/-]{0,150}", value) or ".." in value:
        raise ValueError("Invalid Git reference")
    return value
