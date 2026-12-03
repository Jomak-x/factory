"""Read bounded, display-only events from Firstmate's documented v1 ledger."""

import json
import os
from pathlib import Path
import re
import stat
from typing import Literal, get_args

from pydantic import BaseModel, Field

MAX_TAIL_BYTES = 64 * 1024
MAX_EVENTS = 20
TASK_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,95}")
EventName = Literal["task.dispatched", "task.status", "task.pr_ready", "task.merged", "task.cleaned_up"]
TaskState = Literal["working", "needs-decision", "blocked", "paused", "done", "failed", "resolved", "unknown"]
TaskKind = Literal["ship", "scout", "secondmate", "unknown"]


class FleetEvent(BaseModel):
    event: EventName
    task: str
    written_at: int
    state: TaskState | None = None
    kind: TaskKind | None = None


class FleetActivity(BaseModel):
    status: Literal["available", "not_configured", "unavailable"]
    events: list[FleetEvent] = Field(default_factory=list)
    truncated: bool = False
    incomplete_tail: bool = False


def _read_tail(path: Path) -> tuple[bytes, bool, bool]:
    if path.anchor != "/" or ".." in path.parts or not path.name:
        raise ValueError("The Firstmate export path must be absolute")

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directory_flags)
    try:
        for part in path.parts[1:-1]:
            next_parent = os.open(part, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = next_parent
        owner = os.geteuid()
        parent_info = os.fstat(parent)
        if parent_info.st_uid != owner or parent_info.st_mode & 0o077:
            raise PermissionError("The Firstmate export directory must be private")
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise PermissionError("The Firstmate export must be a private regular file")
            start = max(0, info.st_size - MAX_TAIL_BYTES)
            offset = max(0, start - 1)
            length = info.st_size - offset
            tail = os.pread(descriptor, length, offset)
            if len(tail) != length:
                raise OSError("The Firstmate export changed during the read")
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)

    incomplete = bool(tail and not tail.endswith(b"\n"))
    if start:
        tail = tail[1:] if tail.startswith(b"\n") else tail.partition(b"\n")[2]
    return tail, start > 0, incomplete


def _event(line: bytes) -> FleetEvent | None:
    try:
        raw = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(raw, dict) or type(raw.get("v")) is not int or raw["v"] != 1:
        return None
    event, task, written_at = raw.get("event"), raw.get("task"), raw.get("ts")
    if (event not in get_args(EventName) or not isinstance(task, str) or not TASK_ID.fullmatch(task)
            or type(written_at) is not int or not 0 <= written_at <= 253402300799):
        return None
    state = kind = None
    if event == "task.status":
        state = raw.get("state") if raw.get("state") in get_args(TaskState) else "unknown"
    if event == "task.dispatched":
        kind = raw.get("kind") if raw.get("kind") in get_args(TaskKind) else "unknown"
    return FleetEvent(event=event, task=task, written_at=written_at, state=state, kind=kind)


def read_fleet_activity(configured_path: str) -> FleetActivity:
    """Return recent reported activity. Ledger text and links stay in the export."""
    if not configured_path:
        return FleetActivity(status="not_configured")
    try:
        tail, truncated, incomplete = _read_tail(Path(configured_path))
    except (OSError, ValueError):
        return FleetActivity(status="unavailable")

    events = []
    seen = set()
    for line in reversed(tail.split(b"\n")[:-1]):
        event = _event(line)
        if event is None:
            continue
        key = (event.event, event.task, event.written_at, event.state, event.kind)
        if key in seen:
            continue
        if len(events) == MAX_EVENTS:
            truncated = True
            break
        seen.add(key)
        events.append(event)
    return FleetActivity(status="available", events=events, truncated=truncated, incomplete_tail=incomplete)
