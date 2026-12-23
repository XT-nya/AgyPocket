"""Read-only hints from the desktop rollout when app-server reports notLoaded.

Separate app-server processes can see the same history but not each other's
in-memory turn state. These hints are not an exclusive lock.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator
from uuid import UUID

_CHUNK = 64 * 1024
_MAX_SCAN = 1024 * 1024
_STALE_AFTER = 6 * 3600
_GENERATION = r"(?:_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})?"
_FINISHED = {"task_complete", "task_completed", "turn_aborted", "task_aborted"}
_COUNTERS = {
    "input_tokens": "inputTokens",
    "cached_input_tokens": "cachedInputTokens",
    "output_tokens": "outputTokens",
    "reasoning_output_tokens": "reasoningOutputTokens",
    "total_tokens": "totalTokens",
}


@dataclass(frozen=True)
class Activity:
    busy: bool = False
    stamp: str = ""  # Empty means unavailable, not proof of an idle thread.
    usage: dict | None = None
    inferred: bool = False  # Large tail without a lifecycle marker.


def _local_path(raw: str) -> Path:
    # Desktop on Windows emits extended-length drive paths. Never probe a
    # network share, device namespace, alternate stream, or parent traversal.
    name = raw.replace("\\", "/") if os.name == "nt" else raw
    if os.name == "nt" and re.match(r"^//\?/[A-Za-z]:/", name):
        name = name[4:]
    path = Path(name)
    if (not path.is_absolute() or name.startswith(("//", "\\\\")) or ".." in path.parts
            or (os.name == "nt" and ":" in name[2:])):
        raise ValueError("Not a local path")
    return path


def _rollout(thread: dict) -> tuple[Path, os.stat_result]:
    tid = str(thread.get("id") or "").lower()
    if str(UUID(tid)) != tid:
        raise ValueError("Invalid thread ID")
    home = _local_path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"))
    path = _local_path(str(thread.get("path") or ""))
    relative = path.relative_to(home / "sessions")
    # A continuation can have another UUID after the thread UUID. Only the
    # first ID identifies the thread. Do not discover files by suffix or glob.
    if not re.fullmatch(
        r"(?:\d{4}/\d{2}/\d{2}/)?rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-"
        + re.escape(tid) + _GENERATION + r"\.jsonl", relative.as_posix(), flags=re.IGNORECASE | re.ASCII,
    ):
        raise ValueError("Not this thread's rollout")

    # Inspect each ancestor before touching its children, including Windows
    # junctions. Resolve() alone would allow links back into the sessions tree.
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Linked path")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Not a standalone regular file")
    return path, info


def _reverse_lines(stream: BinaryIO, size: int) -> Iterator[bytes]:
    """Only read further back if the last chunk lacks a task marker or usage."""
    offset, stop = size, max(0, size - _MAX_SCAN)
    rest = b""
    while offset > stop:
        length = min(_CHUNK, offset - stop)
        offset -= length
        stream.seek(offset)
        lines = (stream.read(length) + rest).split(b"\n")
        rest = lines[0]
        yield from reversed(lines[1:])
    if not stop and rest:
        yield rest


def _counters(values: object) -> dict:
    if not isinstance(values, dict):
        return {}
    return {
        key: values[src] for src, key in _COUNTERS.items()
        if type(values.get(src)) is int and values[src] >= 0
    }


def _usage(info: dict) -> dict | None:
    total = _counters(info.get("total_token_usage"))
    last = _counters(info.get("last_token_usage"))
    if not (total or last):
        return None
    limit = info.get("model_context_window")
    return {"total": total, "last": last, "modelContextWindow": limit if type(limit) is int and limit > 0 else 0}


def _scan(stream: BinaryIO, size: int, tid: str) -> tuple[bool | None, dict | None]:
    busy = usage = fallback = None
    for line in _reverse_lines(stream, size):
        # Do not deserialize tool results, reasoning, or chat transcripts.
        is_usage_record = b'"token_usage_record"' in line[:256]
        if not is_usage_record and (b'"event_msg"' not in line[:256] or not any(
            key in line[:512] for key in (b'"task_', b'"turn_aborted"', b'"token_count"')
        )):
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
            continue
        payload = record["payload"]
        if record.get("type") == "token_usage_record" and payload.get("thread_id") == tid:
            # Newer paginated rollouts can have raw usage without a token_count event.
            if fallback is None:
                fallback = _usage({"total_token_usage": payload.get("thread_token_usage"),
                                   "last_token_usage": payload.get("usage")})
            continue
        if record.get("type") != "event_msg" or not isinstance(payload.get("type"), str):
            continue
        kind = payload["type"]
        if busy is None and (kind == "task_started" or kind in _FINISHED):
            busy = kind == "task_started"
        if usage is None and kind == "token_count" and isinstance(payload.get("info"), dict):
            usage = _usage(payload["info"])
        if busy is not None and usage is not None:
            break
    return busy, usage or fallback


def inspect_activity(thread: dict) -> Activity:
    """Use only metadata returned by app-server, never a client-supplied path."""
    try:
        path, info = _rollout(thread)
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                return Activity()
            stamp = f"{opened.st_mtime_ns}:{opened.st_size}"
            busy, usage = _scan(stream, opened.st_size, thread["id"])
            end = os.fstat(stream.fileno())
            if (end.st_mtime_ns, end.st_size) != (opened.st_mtime_ns, opened.st_size):
                return Activity(True, stamp, usage)
    except (ValueError, OSError, OverflowError):
        return Activity()
    # A large turn can push its start marker beyond the scan budget. Favour
    # avoiding a second writer until we see completion or the file goes stale.
    # Windows can retain an earlier mtime for the lifetime of a writer handle.
    updated = thread.get("updatedAt")
    modified = max(opened.st_mtime, updated) if type(updated) in (int, float) else opened.st_mtime
    recent = time.time() - modified < _STALE_AFTER
    return Activity(busy is not False and recent, stamp, usage, inferred=busy is None)


def turn_activity(page: dict) -> Activity:
    """Independently verify an unavailable rollout using persisted turn metadata.

    App-server reads its own compressed history. An open turn in another
    process can be reported as interrupted *without* a completion timestamp.
    """
    rows = page.get("data")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return Activity()
    last = rows[0]
    status, ended, key = last.get("status"), last.get("completedAt"), last.get("id")
    if not isinstance(key, str) or not key or len(key) > 256:
        return Activity()
    if status == "inProgress" or (status == "interrupted" and ended is None):
        return Activity(True, f"active:{key}")
    if status not in ("completed", "failed", "interrupted") or type(ended) is not int or ended <= 0:
        return Activity()
    return Activity(False, f"closed:{key}:{ended}")
