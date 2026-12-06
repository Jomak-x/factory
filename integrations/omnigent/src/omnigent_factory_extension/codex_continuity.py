"""Retain one native Codex rollout per approved worker, outside disposable jobs."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import NamedTemporaryFile


THREAD = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
ROLLOUT = re.compile(r"sessions/[0-9]{4}/[0-9]{2}/[0-9]{2}/rollout-[0-9T:-]+-([0-9a-f-]{36})\.jsonl")
MAX_HEADER = 1024
MAX_ROLLOUT = 64 * 1024 * 1024
JOB_HISTORY = "codex-history"
CONTEXT_RECEIPT = "codex-context.json"
USAGE_KEYS = {"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens"}


def validate_context(value):
    if not isinstance(value, dict) or set(value) != {"thread", "rollout", "usage"}:
        raise ValueError("Invalid retained Codex context")
    thread, path, usage = value["thread"], value["rollout"], value["usage"]
    match = ROLLOUT.fullmatch(path) if isinstance(path, str) else None
    if (not isinstance(thread, str) or not THREAD.fullmatch(thread) or not match or match[1] != thread
            or not isinstance(usage, dict) or set(usage) - USAGE_KEYS
            or any(type(count) is not int or not 0 <= count < 2**53 for count in usage.values())):
        raise ValueError("Invalid retained Codex context")
    return value


class RolloutTooLarge(ValueError):
    """The verified rollout exceeds the private context retention limit."""


class RolloutWriteFailed(OSError):
    """A verified rollout could not be written to the private context store."""


@contextmanager
def private_file(path, limit, *, size_error=ValueError):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size <= 0):
            raise ValueError("Unsafe or oversized retained Codex context")
        if info.st_size > limit:
            raise size_error("Oversized retained Codex context")
        yield handle


def read_snapshot_header(source):
    header = source.readline(MAX_HEADER)
    if not header.endswith(b"\n"):
        raise ValueError("Invalid retained Codex context header")
    return validate_context(json.loads(header))


def record_context(account, thread, rollout, usage):
    root = account / "codex"
    path = Path(rollout or "")
    if not path.is_relative_to(root):
        raise ValueError("Codex returned a rollout outside its private home")
    receipt = validate_context({"thread": thread, "rollout": str(path.relative_to(root)), "usage": usage})
    descriptor = os.open(account / CONTEXT_RECEIPT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(receipt, output)


def retain_context(job, target):
    account = job / "account"
    marker = account / CONTEXT_RECEIPT
    if not marker.exists():
        return False
    # The broker writes this marker after its single bound prompt completes.
    with private_file(marker, MAX_HEADER) as source:
        receipt = validate_context(json.load(source))
    seeded = job / JOB_HISTORY
    if seeded.exists():
        with private_file(seeded, MAX_ROLLOUT + MAX_HEADER) as source:
            if read_snapshot_header(source)["thread"] != receipt["thread"]:
                raise ValueError("The broker did not continue the retained Codex conversation")
    root = account / "codex"
    rollout = root / receipt["rollout"]
    if rollout.resolve(strict=True) != rollout:
        raise ValueError("A retained Codex rollout cannot contain symlinks")
    with private_file(rollout, MAX_ROLLOUT, size_error=RolloutTooLarge) as source:
        try:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if target.parent.resolve(strict=True) != target.parent:
                raise ValueError("A Codex context directory cannot contain symlinks")
            with NamedTemporaryFile(dir=target.parent, delete=False) as output:
                temporary = Path(output.name)
                try:
                    output.write(json.dumps(receipt).encode() + b"\n")
                    shutil.copyfileobj(source, output)
                    output.close()
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)
        except OSError as error:
            raise RolloutWriteFailed("Could not write the retained Codex rollout") from error
    return True


def seed_context(job, codex_home):
    snapshot = job / JOB_HISTORY
    if not snapshot.exists():
        return None
    with private_file(snapshot, MAX_ROLLOUT + MAX_HEADER) as source:
        receipt = read_snapshot_header(source)
        rollout = codex_home / receipt["rollout"]
        rollout.parent.mkdir(mode=0o700, parents=True)
        descriptor = os.open(rollout, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            shutil.copyfileobj(source, output)
    return receipt
