"""Session persistence for mobile chat workbench."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Any

from pydantic import BaseModel, Field

from app.config import PermissionTier, get_data_dir, load_settings


SILENCE_SECONDS = 300


class ChatMessage(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    role: str  # "user" | "assistant" | "system"
    content: str = ""
    thought: str = ""
    cards: list[dict[str, Any]] = Field(default_factory=list)
    timeline: list[dict[str, Any]] = Field(default_factory=list)
    media: list[dict[str, str]] = Field(default_factory=list)
    started_at: float = 0.0
    finished_at: float = 0.0
    work_duration_sec: float = 0.0
    step_count: int = 0
    tool_count: int = 0
    timestamp: float = Field(default_factory=time.time)
    status: str = "done"  # "streaming" | "done" | "error" | "aborted"


class ChatSession(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    title: str = "新对话"
    agy_conversation_id: str = ""
    project_id: str = ""
    workspace_dir: str = ""
    permission_mode: PermissionTier = "auto"
    model: str = ""
    active_model: str = ""
    app_status: str = "idle"
    source: str = "pocket"  # "pocket" | "antigravity_local"
    sync_fingerprint: str = ""
    last_synced_at: float = 0.0
    step_count: int = 0
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    messages: list[ChatMessage] = Field(default_factory=list)


def sync_message_status(messages: list[ChatMessage], status: str) -> None:
    for msg in messages:
        if msg.role != "assistant":
            continue
        if status == "running" and msg is messages[-1] and msg.status == "done":
            msg.status = "streaming"
        elif msg.status in {"running", "streaming"} and (status != "running" or msg is not messages[-1]):
            if status == "error":
                msg.status = "error"
            elif status == "aborted":
                msg.status = "aborted"
            else:
                msg.status = "done"


class SessionStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def _path(self):
        return get_data_dir() / "sessions.json"

    def _read_all_unlocked(self, *, strict: bool = False) -> list[ChatSession]:
        path = self._path()
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            sessions = [ChatSession(**item) for item in raw]
        except Exception as exc:
            if strict:
                raise RuntimeError("会话缓存暂时不可读，已保留原文件。") from exc
            return []

        changed = False
        for session in sessions:
            if not session.agy_conversation_id:
                continue
            if session.app_status == "running" and time.time() - session.updated_at > SILENCE_SECONDS:
                session.app_status = "idle"
                changed = True
            if session.app_status != "running" and any(
                m.role == "assistant" and m.status in {"running", "streaming"} for m in session.messages
            ):
                sync_message_status(session.messages, session.app_status)
                changed = True
        if changed:
            self._write_all_unlocked(sessions)
        return sessions

    def _write_all_unlocked(self, sessions: list[ChatSession]) -> None:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
        payload = [s.model_dump() for s in sessions]
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        try:
            tmp.write_text(content, encoding="utf-8")
            last_err: Exception | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(0.02 * (attempt + 1))
            if last_err is not None:
                raise last_err
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = self._read_all_unlocked()
            sessions.sort(key=lambda s: s.updated_at, reverse=True)
            return [
                {
                    "id": s.id,
                    "title": s.title,
                    "agy_conversation_id": s.agy_conversation_id,
                    "project_id": s.project_id,
                    "workspace_dir": s.workspace_dir,
                    "permission_mode": s.permission_mode,
                    "model": s.model,
                    "active_model": s.active_model,
                    "app_status": s.app_status,
                    "created_at": s.created_at,
                    "updated_at": s.updated_at,
                    "message_count": len(s.messages),
                    "source": s.source,
                    "sync_fingerprint": s.sync_fingerprint,
                    "last_synced_at": s.last_synced_at,
                    "step_count": s.step_count,
                }
                for s in sessions
            ]

    def create_session(
        self,
        title: str | None = None,
        workspace_dir: str | None = None,
        permission_mode: PermissionTier | None = None,
        model: str | None = None,
        project_id: str | None = None,
    ) -> ChatSession:
        settings = load_settings()
        chosen_model = model if model is not None else settings.model
        session = ChatSession(
            title=(title or "新对话").strip() or "新对话",
            project_id=project_id if project_id is not None else settings.default_project_id,
            workspace_dir=workspace_dir or settings.workspace_dir,
            permission_mode=permission_mode or settings.default_permission_mode,
            model=chosen_model,
            active_model=chosen_model,
        )
        with self._lock:
            sessions = self._read_all_unlocked()
            sessions.insert(0, session)
            self._write_all_unlocked(sessions)
        return session

    def get_session(self, session_id: str) -> ChatSession | None:
        with self._lock:
            for s in self._read_all_unlocked():
                if s.id == session_id:
                    return s
        return None

    def update_session(self, session_id: str, **updates: Any) -> ChatSession | None:
        with self._lock:
            sessions = self._read_all_unlocked()
            for idx, s in enumerate(sessions):
                if s.id == session_id:
                    data = s.model_dump()
                    for k, v in updates.items():
                        if v is not None and k in data:
                            data[k] = v
                    data["updated_at"] = time.time()
                    updated = ChatSession(**data)
                    if "app_status" in updates:
                        sync_message_status(updated.messages, updated.app_status)
                    sessions[idx] = updated
                    self._write_all_unlocked(sessions)
                    return updated
        return None

    def append_message(self, session_id: str, msg: ChatMessage) -> ChatSession | None:
        with self._lock:
            sessions = self._read_all_unlocked()
            for idx, s in enumerate(sessions):
                if s.id == session_id:
                    if s.title == "新对话" and msg.role == "user" and msg.content.strip():
                        clean = " ".join(msg.content.strip().split())
                        s.title = clean[:28] + ("..." if len(clean) > 28 else "")
                    s.messages.append(msg)
                    s.updated_at = time.time()
                    sessions[idx] = s
                    self._write_all_unlocked(sessions)
                    return s
        return None

    def update_last_assistant_message(
        self,
        session_id: str,
        msg_id: str,
        content: str,
        thought: str,
        cards: list[dict[str, Any]],
        status: str,
        agy_conversation_id: str | None = None,
    ) -> None:
        with self._lock:
            sessions = self._read_all_unlocked()
            for idx, s in enumerate(sessions):
                if s.id == session_id:
                    if agy_conversation_id:
                        s.agy_conversation_id = agy_conversation_id
                    for m_idx in range(len(s.messages) - 1, -1, -1):
                        if s.messages[m_idx].id == msg_id:
                            s.messages[m_idx].content = content
                            s.messages[m_idx].thought = thought
                            s.messages[m_idx].cards = cards
                            s.messages[m_idx].status = status
                            break
                    s.updated_at = time.time()
                    sessions[idx] = s
                    self._write_all_unlocked(sessions)
                    return

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            sessions = self._read_all_unlocked()
            remaining = [s for s in sessions if s.id != session_id]
            if len(remaining) == len(sessions):
                return False
            self._write_all_unlocked(remaining)
            return True

    def local_snapshot(
        self,
        statuses: dict[str, str] | None = None,
        excluded: set[str] | None = None,
        *,
        prune_missing: bool = False,
    ) -> tuple[dict[str, ChatSession], list[str]]:
        """Read once. Apply a completed index scan and any status changes under one lock."""
        excluded = excluded or set()
        with self._lock:
            sessions = self._read_all_unlocked(strict=True)
            kept: list[ChatSession] = []
            removed_ids: list[str] = []
            by_cid: dict[str, ChatSession] = {}
            changed = False
            for s in sessions:
                cid = (s.agy_conversation_id or "").strip()
                if s.source == "antigravity_local" and cid:
                    if cid in excluded or (prune_missing and statuses and cid not in statuses):
                        removed_ids.append(s.id)
                        continue
                kept.append(s)
                if not cid or cid in by_cid:
                    continue
                by_cid[cid] = s
                if statuses and statuses.get(cid) and statuses[cid] != s.app_status:
                    s.app_status = statuses[cid]
                    sync_message_status(s.messages, s.app_status)
                    changed = True
            if removed_ids or changed:
                self._write_all_unlocked(kept)
            return by_cid, removed_ids

    def prune_local_sessions(
        self, valid_agy_ids: set[str], excluded_agy_ids: set[str] | None = None,
    ) -> list[str]:
        """Compatibility helper for callers that only have a list of known IDs."""
        _, removed = self.local_snapshot(
            dict.fromkeys(valid_agy_ids, ""), excluded_agy_ids, prune_missing=True,
        )
        return removed

    def commit_local_changes(
        self,
        before: dict[str, ChatSession],
        changes: dict[str, ChatSession],
    ) -> dict[str, ChatSession]:
        """Merge a batch parsed outside the lock. A newer live edit or deletion wins."""
        if not changes:
            return before
        with self._lock:
            sessions = self._read_all_unlocked(strict=True)
            positions: dict[str, int] = {}
            for i, session in enumerate(sessions):
                if session.agy_conversation_id:
                    positions.setdefault(session.agy_conversation_id, i)
            created = []
            changed = False
            for cid, updated in changes.items():
                pos = positions.get(cid)
                current = sessions[pos] if pos is not None else None
                if current != before.get(cid):
                    continue
                if pos is None:
                    created.append(updated)
                else:
                    sessions[pos] = updated
                changed = True
            if changed:
                self._write_all_unlocked(created + sessions)
            result = {cid: sessions[i] for cid, i in positions.items()}
            result.update((s.agy_conversation_id, s) for s in created)
            return result

    def find_by_agy_conversation_id(self, agy_conv_id: str) -> ChatSession | None:
        if not agy_conv_id:
            return None
        with self._lock:
            for s in self._read_all_unlocked():
                if s.agy_conversation_id == agy_conv_id:
                    return s
        return None

    @staticmethod
    def build_synced_session(
        previous: ChatSession | None,
        agy_conv_id: str,
        title: str,
        workspace_dir: str,
        messages: list[ChatMessage],
        sync_fingerprint: str,
        step_count: int,
        updated_at: float,
        project_id: str = "",
        active_model: str = "",
        app_status: str = "idle",
    ) -> ChatSession:
        sync_message_status(messages, app_status)
        now = time.time()
        if previous is None:
            settings = load_settings()
            previous = ChatSession(
                id=f"local-{agy_conv_id[:12]}", title=f"反重力会话 {agy_conv_id[:8]}",
                agy_conversation_id=agy_conv_id, created_at=updated_at or now,
                workspace_dir=settings.workspace_dir, permission_mode=settings.default_permission_mode,
            )
        return previous.model_copy(update={
            "title": title or previous.title,
            "project_id": project_id or previous.project_id,
            "workspace_dir": workspace_dir or previous.workspace_dir,
            "active_model": active_model or previous.active_model or previous.model,
            "app_status": app_status or previous.app_status,
            "source": "antigravity_local",
            "sync_fingerprint": sync_fingerprint,
            "last_synced_at": now,
            "step_count": step_count,
            "updated_at": updated_at or now,
            "messages": messages,
        })

    def upsert_synced_session(
        self, agy_conv_id: str, title: str, workspace_dir: str, messages: list[ChatMessage],
        sync_fingerprint: str, step_count: int, updated_at: float,
        project_id: str = "", active_model: str = "", app_status: str = "idle",
    ) -> ChatSession:
        with self._lock:
            sessions = self._read_all_unlocked(strict=True)
            pos = next((i for i, s in enumerate(sessions) if s.agy_conversation_id == agy_conv_id), None)
            saved = self.build_synced_session(
                sessions[pos] if pos is not None else None, agy_conv_id, title, workspace_dir, messages,
                sync_fingerprint, step_count, updated_at, project_id, active_model, app_status,
            )
            if pos is None:
                sessions.insert(0, saved)
            else:
                sessions[pos] = saved
            self._write_all_unlocked(sessions)
            return saved


session_store = SessionStore()
