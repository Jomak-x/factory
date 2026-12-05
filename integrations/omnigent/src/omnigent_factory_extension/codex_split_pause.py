"""Exact-job outcomes shared only by the broker and controller."""

import json
import os
import stat

from .worker_control import HOST_ID


PAUSE_FILE = "account-pause.json"
PUBLIC_SEARCH_FILE = "public-search-completed"
PAUSE_REASONS = frozenset({"authorization", "quota", "quota_unknown", "account_busy"})


def record_account_pause(account_dir, job_id, reason):
    if not HOST_ID.fullmatch(job_id) or reason not in PAUSE_REASONS:
        raise ValueError("Invalid Codex account pause")
    descriptor = os.open(account_dir / PAUSE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as receipt:
        json.dump({"job_id": job_id, "reason": reason}, receipt)


def read_account_pause(account_dir, job_id):
    """The broker saves this receipt before reporting its turn failure to Omnigent."""
    try:
        descriptor = os.open(account_dir / PAUSE_FILE, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as receipt:
            info = os.fstat(receipt.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or not 0 < info.st_size <= 256):
                return None
            result = json.loads(receipt.read(256))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(result, dict) or result.get("job_id") != job_id:
        return None
    reason = result.get("reason")
    return reason if isinstance(reason, str) and reason in PAUSE_REASONS else None


def record_public_search(account_dir, job_id):
    if not HOST_ID.fullmatch(job_id):
        raise ValueError("Invalid Codex research job")
    descriptor = os.open(account_dir / PUBLIC_SEARCH_FILE,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as receipt:
        receipt.write(f"{job_id}\n".encode())


def read_public_search(account_dir, job_id):
    """Read the optional broker proof without changing the existing job binding."""
    expected = f"{job_id}\n".encode()
    try:
        descriptor = os.open(account_dir / PUBLIC_SEARCH_FILE, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as receipt:
            info = os.fstat(receipt.fileno())
            return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077
                    and info.st_size == len(expected) and receipt.read(len(expected)) == expected)
    except OSError:
        return False
