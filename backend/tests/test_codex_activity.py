import json
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.codex import activity
from app.codex.projection import project_usage


@pytest.fixture
def rollout(tmp_path, monkeypatch):
    home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    tid = str(uuid4())
    path = home / "sessions" / "2025/01/02" / f"rollout-2025-01-02T03-04-05-{tid}.jsonl"
    path.parent.mkdir(parents=True)
    return {"id": tid, "path": str(path), "status": {"type": "notLoaded"}}, path


def event(kind, **payload):
    return json.dumps({"type": "event_msg", "payload": {"type": kind, **payload}}).encode() + b"\n"


def test_activity_distinguishes_complete_aborted_and_resumed(rollout):
    thread, path = rollout
    path.write_bytes(event("task_started") + event("task_complete") + event("item_completed"))
    first = activity.inspect_activity(thread)
    assert not first.busy and first.stamp
    for kind, busy in (("task_started", True), ("turn_aborted", False), ("task_started", True)):
        with path.open("ab") as stream:
            stream.write(event(kind))
        last = activity.inspect_activity(thread)
        assert last.busy is busy and first.stamp != last.stamp
        first = last
    if os.name == "nt":
        assert activity.inspect_activity({**thread, "path": "\\\\?\\" + str(path)}) == first
    old = time.time() - activity._STALE_AFTER - 10
    os.utime(path, (old, old))
    assert not activity.inspect_activity(thread).busy


def test_activity_across_chunks_counters_only(rollout):
    thread, path = rollout
    token_count = event("token_count", info={
        "last_token_usage": {"total_tokens": 256, "input_tokens": -1},
        "total_token_usage": {"input_tokens": 500, "cached_input_tokens": 150, "output_tokens": 12},
        "model_context_window": 8192, "extra": "discard",
    })
    content = (event("task_started") + token_count + event("task_complete")
               + event("item_completed", message="task_started", data="x" * activity._CHUNK)
               + event("token_count", info=None) + b'{"broken":')
    path.write_bytes(content)
    result = activity.inspect_activity(thread)
    assert result.stamp == f"{path.stat().st_mtime_ns}:{len(content)}"
    assert not result.busy and "discard" not in str(result.usage)
    assert project_usage(result.usage) == {
        "context": 256, "limit": 8192, "input": 500, "cached": 150, "output": 12,
    }


def test_activity_bounded_read_and_unknown_large_turn(rollout):
    thread, path = rollout
    path.write_bytes(event("task_complete") + event("task_started")
                     + event("item_completed", data="x" * activity._MAX_SCAN))
    with path.open("rb") as stream:
        assert list(activity._reverse_lines(stream, path.stat().st_size)) == [b""]
    assert activity.inspect_activity(thread).busy
    with path.open("ab") as stream:
        stream.write(event("turn_aborted"))
    assert not activity.inspect_activity(thread).busy


def test_activity_usage_record_matches_the_correct_thread(rollout):
    thread, path = rollout
    record = {"type": "token_usage_record", "payload": {
        "thread_id": str(uuid4()), "thread_token_usage": {"input_tokens": 567},
        "usage": {"total_tokens": 89},
    }}
    path.write_bytes(event("task_complete") + json.dumps(record).encode())
    assert activity.inspect_activity(thread).usage is None
    record["payload"]["thread_id"] = thread["id"]
    path.write_bytes(event("task_complete") + json.dumps(record).encode())
    assert project_usage(activity.inspect_activity(thread).usage) == {
        "context": 89, "limit": 0, "input": 567, "cached": 0, "output": 0,
    }


def test_activity_rejects_unrelated_files_and_network_paths(rollout, tmp_path):
    thread, path = rollout
    assert activity.inspect_activity(thread) == activity.Activity()
    path.write_bytes(event("task_started"))
    wrong = tmp_path / path.name
    wrong.write_bytes(event("task_started"))
    assert activity.inspect_activity({**thread, "id": str(uuid4())}) == activity.Activity()
    for invalid in (wrong, path.name, path.parent / ".." / path.parent.name / path.name,
                    "//example.invalid/path", r"\\?\UNC\example.invalid\file", str(path) + ":data"):
        assert activity.inspect_activity({**thread, "path": str(invalid)}) == activity.Activity()
    os.link(path, tmp_path / "another-name")
    assert activity.inspect_activity(thread) == activity.Activity()


@pytest.mark.parametrize("link", ["parent", "file", "junction"])
def test_activity_checks_each_component_before_open(rollout, monkeypatch, link):
    thread, path = rollout
    path.write_bytes(event("task_started"))
    lstat = Path.lstat
    target = path if link == "file" else path.parent

    def fake_lstat(p):
        if p == target:
            if link == "junction":
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return SimpleNamespace(st_mode=stat.S_IFLNK)
        return lstat(p)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    assert activity.inspect_activity(thread) == activity.Activity()


def test_rotated_rollout_keeps_thread_uuid_in_first_position(rollout):
    thread, old = rollout
    generation = str(uuid4())
    new = old.with_name(f"{old.stem}_{generation}.jsonl")
    old.write_bytes(event("task_complete"))
    new.write_bytes(event("task_started"))
    thread["path"] = str(new)
    before = time.time() - activity._STALE_AFTER - 30
    os.utime(new, (before, before))
    assert activity.inspect_activity({**thread, "updatedAt": int(time.time())}).busy
    assert activity.inspect_activity({**thread, "id": generation}) == activity.Activity()
    for suffix in ("_other", "_" + generation + "_old", "_" + generation + "_" + str(uuid4())):
        bad = new.with_name(f"{old.stem}{suffix}.jsonl")
        bad.write_bytes(event("task_complete"))
        assert not activity.inspect_activity({**thread, "path": str(bad)}).stamp


@pytest.mark.parametrize("status,completed,expected", [
    ("interrupted", None, "busy"), ("inProgress", None, "busy"),
    ("completed", 1700000000, "closed"), ("failed", 1700000000, "closed"),
    ("interrupted", 1700000000, "closed"), ("completed", None, ""),
    ("completed", True, ""), ("other", 1700000000, ""),
])
def test_persisted_activity_needs_a_real_completion(status, completed, expected):
    last = dict(id="t", status=status, completedAt=completed)
    result = activity.turn_activity({"data": [last]})
    assert bool(result.stamp) == bool(expected)
    assert result.busy == (expected == "busy")
