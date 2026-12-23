"""Bulk desktop alignment with synthetic SQLite indexes and isolated mobile caches."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app.agy import local_sync
from app.agy.sessions import ChatMessage, session_store


@pytest.fixture
def desktop(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = isolated_env / "home"
    root = home / ".gemini" / "antigravity"
    root.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(local_sync, "get_allowed_media_roots", lambda: [root / "brain"])
    monkeypatch.setattr(local_sync, "load_sticker_map", lambda: {})
    return root


def _index(root: Path, *ids: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "conversation_summaries.db")) as db, db:
        db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
        db.executemany("INSERT INTO conversation_summaries VALUES (?, ?)", [(cid, cid) for cid in ids])
    for cid in ids:
        logs = root / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        step = {"type": "PLANNER_RESPONSE", "step_index": 1, "content": f"reply {cid}", "status": "DONE"}
        (logs / "transcript.jsonl").write_text(json.dumps(step) + "\n", encoding="utf-8")


def _observe_io(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    read = Mock(wraps=session_store._read_all_unlocked)
    write = Mock(wraps=session_store._write_all_unlocked)
    monkeypatch.setattr(session_store, "_read_all_unlocked", read)
    monkeypatch.setattr(session_store, "_write_all_unlocked", write)
    return read, write


def test_align_batches_status_changes_and_skips_unchanged_writes(desktop: Path, monkeypatch):
    ids = [f"align-{n}" for n in range(8)]
    _index(desktop, *ids)
    pulled = local_sync.pull_local_sessions(ids, roots=[desktop])
    fps = {s["agy_conversation_id"]: s["sync_fingerprint"] for s in pulled["synced_sessions"]}
    for session in pulled["synced_sessions"]:
        session_store.update_session(session["id"], app_status="error")

    read, write = _observe_io(monkeypatch)
    result = local_sync.align_local_sessions(fps, roots=[desktop])
    assert read.call_count == 1
    assert write.call_count == 1
    assert result["counts"]["up_to_date"] == len(ids)
    assert all(s["app_status"] == "idle" for s in session_store.list_sessions())

    read.reset_mock()
    write.reset_mock()
    result = local_sync.align_local_sessions(fps, roots=[desktop])
    assert result["counts"]["up_to_date"] == len(ids)
    assert read.call_count == 1
    write.assert_not_called()


def test_pull_batches_mixed_entries_preserving_local_metadata(desktop: Path, monkeypatch):
    ids = ["cached-a", "cached-b", "linked", "added-a", "added-b", "unrequested"]
    _index(desktop, *ids)
    local_sync.pull_local_sessions(ids[:2], roots=[desktop])
    link = session_store.create_session(
        project_id="bound-project", workspace_dir=str(desktop), permission_mode="readonly", model="local-model",
    )
    session_store.update_session(link.id, agy_conversation_id="linked", sync_fingerprint="stale")

    read, write = _observe_io(monkeypatch)
    with patch.object(local_sync, "parse_transcript_messages", wraps=local_sync.parse_transcript_messages) as parse:
        result = local_sync.pull_local_sessions(ids[:-1], roots=[desktop])
    assert 1 <= read.call_count <= 2
    assert write.call_count == 1
    assert result["parsed_count"] == parse.call_count == 3
    assert result["cache_hit_count"] == 2
    rows = {s["agy_conversation_id"]: s for s in result["synced_sessions"]}
    assert set(rows) == set(ids[:-1])
    assert rows["linked"]["id"] == link.id
    for key in ("project_id", "workspace_dir", "permission_mode", "model"):
        assert rows["linked"][key] == getattr(link, key)
    assert rows["linked"]["messages"][0]["content"] == "reply linked"
    assert {s["agy_conversation_id"] for s in session_store.list_sessions()} == set(rows)

    read.reset_mock()
    write.reset_mock()
    result = local_sync.pull_local_sessions(ids[:-1], roots=[desktop])
    assert result["parsed_count"] == 0
    assert result["cache_hit_count"] == len(ids) - 1
    assert 1 <= read.call_count <= 2
    write.assert_not_called()


def test_pull_respects_edits_made_while_parsing(desktop: Path, monkeypatch):
    _index(desktop, "changing")
    target = session_store.create_session()
    session_store.update_session(target.id, agy_conversation_id="changing", sync_fingerprint="old")
    other = session_store.create_session(title="before")
    parse = local_sync.parse_transcript_messages

    def parse_with_edits(*args, **kwargs):
        result = parse(*args, **kwargs)
        # Interleave the same store operations as a live watcher, without timing races.
        assert not session_store._lock.locked()
        session_store.update_session(other.id, title="edited outside the pull")
        session_store.update_session(
            target.id, permission_mode="readonly", model="new-model", sync_fingerprint="live",
            messages=[ChatMessage(role="assistant", content="newer live answer")],
        )
        return result

    monkeypatch.setattr(local_sync, "parse_transcript_messages", parse_with_edits)
    local_sync.pull_local_sessions(["changing"], roots=[desktop])
    assert session_store.get_session(other.id).title == "edited outside the pull"
    current = session_store.get_session(target.id)
    assert current.permission_mode == "readonly"
    assert current.model == "new-model"
    assert current.sync_fingerprint == "live"
    assert current.messages[0].content == "newer live answer"


def test_align_incomplete_database_does_not_prune_history(desktop: Path):
    cli = desktop.parent / "antigravity-cli"
    _index(cli, "still-visible")
    (desktop / "conversation_summaries.db").write_bytes(b"not a SQLite database")
    saved = session_store.upsert_synced_session(
        agy_conv_id="hidden-by-read-failure", title="keep", workspace_dir="",
        messages=[ChatMessage(role="user", content="preserve")],
        sync_fingerprint="saved", step_count=1, updated_at=123,
    )
    try:
        result = local_sync.align_local_sessions({}, roots=[desktop, cli])
    except RuntimeError:
        pass
    except HTTPException as exc:
        assert exc.status_code == 503
    else:
        assert saved.id not in result["pruned_session_ids"]
    assert session_store.get_session(saved.id) == saved


def test_matching_phone_fingerprint_repairs_missing_pc_copy(desktop: Path):
    _index(desktop, "repair")
    first = local_sync.align_local_sessions({}, roots=[desktop])
    fps = {"repair": first["items"][0]["fingerprint"]}
    aligned = local_sync.align_local_sessions(fps, roots=[desktop])
    assert aligned["counts"]["needs_update"] == 1
    assert not aligned["items"][0]["server_cached"]
    response = local_sync.pull_local_sessions(client_fingerprints=fps, roots=[desktop])
    assert response["parsed_count"] == 1
    assert response["synced_sessions"][0]["agy_conversation_id"] == "repair"
    assert local_sync.align_local_sessions(fps, roots=[desktop])["counts"]["up_to_date"] == 1


def test_mobile_sync_compression_and_index_error(desktop: Path, client):
    import secrets

    _index(desktop, "mobile")
    transcript = desktop / "brain/mobile/.system_generated/logs/transcript.jsonl"
    transcript.write_text(json.dumps({"type": "PLANNER_RESPONSE", "content": "mobile " * 1600,
                                      "step_index": 1, "status": "DONE"}) + "\n", encoding="utf-8")
    setup = client.post("/api/auth/setup", json={"passphrase": secrets.token_urlsafe(20)})
    headers = {"X-CSRF-Token": setup.json()["csrf_token"], "Accept-Encoding": "gzip"}
    pull = client.post("/api/sync/local/pull", json={"conversation_ids": ["mobile"]}, headers=headers)
    assert pull.status_code == 200
    assert pull.headers["content-encoding"] == "gzip"
    assert pull.headers["cache-control"] == "no-store"
    assert int(pull.headers["content-length"]) < len(pull.content)
    assert pull.json()["synced_sessions"][0]["messages"][0]["content"].startswith("mobile")
    headers["Accept-Encoding"] = "identity"
    plain = client.post("/api/sync/local/pull", json={"conversation_ids": ["mobile"]}, headers=headers)
    assert plain.status_code == 200 and "content-encoding" not in plain.headers
    assert plain.json()["synced_sessions"] == pull.json()["synced_sessions"]
    (desktop / "conversation_summaries.db").write_bytes(b"invalid")
    result = client.post("/api/sync/local/align", json={}, headers=headers)
    assert result.status_code == 503
    assert session_store.find_by_agy_conversation_id("mobile") is not None
