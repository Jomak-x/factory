"""Exact-job outcomes shared only by the broker and controller."""

import json
import os
import re
import stat
from tempfile import NamedTemporaryFile

from .worker_control import HOST_ID


PAUSE_FILE = "account-pause.json"
PUBLIC_SEARCH_FILE = "public-search-completed"
TURN_DEADLINE_FILE = "turn-deadline"
ACTIVITY_FILE = "worker-activity.json"
PAUSE_REASONS = frozenset({"authorization", "quota", "quota_unknown", "account_busy"})


class UnreadableAccountPauseReceipt(ValueError):
    """An existing broker receipt could not be authenticated or read."""


def record_account_pause(account_dir, job_id, reason):
    if not HOST_ID.fullmatch(job_id) or reason not in PAUSE_REASONS:
        raise ValueError("Invalid Codex account pause")
    descriptor = os.open(account_dir / PAUSE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as receipt:
        json.dump({"job_id": job_id, "reason": reason}, receipt)


def read_account_pause(account_dir, job_id, *, require_readable=False):
    """The broker saves this receipt before reporting its turn failure to Omnigent."""
    try:
        descriptor = os.open(account_dir / PAUSE_FILE, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as receipt:
            info = os.fstat(receipt.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or not 0 < info.st_size <= 256):
                raise ValueError("Invalid account-stop receipt metadata")
            result = json.loads(receipt.read(256))
        if not isinstance(result, dict) or result.get("job_id") != job_id:
            raise ValueError("Account-stop receipt belongs to another job")
        reason = result.get("reason")
        if not isinstance(reason, str) or reason not in PAUSE_REASONS:
            raise ValueError("Invalid account-stop receipt reason")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        if require_readable:
            raise UnreadableAccountPauseReceipt("Unable to verify the broker's account-stop receipt") from None
        return None
    return reason


def record_public_search(account_dir, job_id):
    _record_job_marker(account_dir, job_id, PUBLIC_SEARCH_FILE)


def record_turn_deadline(account_dir, job_id):
    _record_job_marker(account_dir, job_id, TURN_DEADLINE_FILE)


def _record_job_marker(account_dir, job_id, filename):
    if not HOST_ID.fullmatch(job_id):
        raise ValueError("Invalid Codex job")
    descriptor = os.open(account_dir / filename,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as receipt:
        receipt.write(f"{job_id}\n".encode())


def read_public_search(account_dir, job_id):
    """Read the optional broker proof without changing the existing job binding."""
    return _read_job_marker(account_dir, job_id, PUBLIC_SEARCH_FILE)


def read_turn_deadline(account_dir, job_id):
    return _read_job_marker(account_dir, job_id, TURN_DEADLINE_FILE)


def _read_job_marker(account_dir, job_id, filename):
    expected = f"{job_id}\n".encode()
    try:
        descriptor = os.open(account_dir / filename, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as receipt:
            info = os.fstat(receipt.fileno())
            return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077
                    and info.st_size == len(expected) and receipt.read(len(expected)) == expected)
    except OSError:
        return False


ACTIVITY_COUNTS = frozenset({
    "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens",
    "last_request_tokens", "peak_request_tokens", "context_window", "usage_samples",
    "commands", "patches", "tool_calls", "subagents_started", "subagents_completed",
    "subagent_input_tokens", "subagent_cached_input_tokens", "subagent_output_tokens", "subagent_total_tokens",
    "subagents_usage_reported", "subagents_cache_reported",
})
ACTIVITY_TOOLS = frozenset({
    "commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall", "webSearch",
    "imageView", "imageGeneration", "collabAgentToolCall",
})


def worker_activity_fields(activity):
    result = {key: value for key, value in activity.items()
              if key in ACTIVITY_COUNTS and type(value) is int and 0 <= value < 2**53}
    if isinstance(tool := activity.get("active_tool"), str) and tool in ACTIVITY_TOOLS:
        result["active_tool"] = tool
    models = activity.get("subagent_models")
    if isinstance(models, list):
        models = sorted({model for model in models[:5] if isinstance(model, str)
                         and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}", model)})
        if models:
            result["subagent_models"] = models
    return result


def record_worker_activity(account_dir, job_id, activity):
    with NamedTemporaryFile(dir=account_dir, mode="w", encoding="utf-8", delete_on_close=False) as receipt:
        json.dump({"job_id": job_id, **worker_activity_fields(activity)}, receipt)
        receipt.close()
        os.replace(receipt.name, account_dir / ACTIVITY_FILE)


def read_worker_activity(account_dir, job_id):
    try:
        descriptor = os.open(account_dir / ACTIVITY_FILE, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as receipt:
            info = os.fstat(receipt.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or not 0 < info.st_size <= 2048):
                return {}
            data = json.loads(receipt.read(2048))
    except (OSError, ValueError, RecursionError):
        return {}
    return worker_activity_fields(data) if isinstance(data, dict) and data.get("job_id") == job_id else {}
