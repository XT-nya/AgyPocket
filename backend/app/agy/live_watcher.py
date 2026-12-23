"""Live Antigravity Desktop coordinator: Sidecar dispatch, Hook events, pause control, queue & transcript sync."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.agy.approvals import approval_manager
from app.agy.bridge_client import bridge_client
from app.agy.desktop_composer import try_send_via_desktop_ui
from app.agy.local_sync import (
    clear_running_suppression,
    clear_stopped,
    get_single_conversation_index,
    get_single_conversation_snapshot,
    mark_stopped,
    parse_transcript_messages,
    scan_local_antigravity_index,
    suppress_running_status,
)
from app.agy.media import rewrite_markdown_media
from app.agy.models_catalog import model_catalog_service
from app.agy.sessions import SILENCE_SECONDS, ChatMessage, ChatSession, session_store, sync_message_status
from app.agy.telemetry import read_conversation_telemetry
from app.config import PROJECT_ROOT, load_settings

PAUSE_LATCH_TTL_SECONDS = 45.0
PAUSE_SETTLE_SECONDS = 4.0


@dataclass
class QueuedMessage:
    id: str
    content: str
    model: str = ""
    project_id: str = ""
    attach_screenshot_path: str | None = None
    created_at: float = field(default_factory=time.time)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "content": self.content,
            "model": self.model,
            "project_id": self.project_id,
            "has_screenshot": bool(self.attach_screenshot_path),
            "created_at": self.created_at,
        }


@dataclass
class PendingUserMessage:
    id: str
    raw_prompt: str
    user_msg: ChatMessage
    sent_at: float
    assistant_placeholder: ChatMessage | None = None
    seen_ids: set[str] = field(default_factory=set)
    settling: bool = False


@dataclass
class PauseLatch:
    requested_at: float
    expires_at: float
    last_user_input: str = ""
    terminated: bool = False


class DesktopLiveCoordinator:
    """Manages active Antigravity Desktop App sessions, pause latches, queued sends & live sync."""

    def __init__(self) -> None:
        self._watchers: dict[str, asyncio.Task[None]] = {}
        self._wake_events: dict[str, tuple[int, asyncio.Event]] = {}
        self._session_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._session_epochs: dict[str, int] = {}
        self._live_models: dict[str, str] = {}
        self._pending_user_msgs: dict[str, list[PendingUserMessage]] = {}
        self._queues: dict[str, list[QueuedMessage]] = {}
        self._flushing_sessions: set[str] = set()
        self._active_sessions: set[str] = set()
        self._done_broadcast: set[str] = set()
        self._pause_by_session: dict[str, PauseLatch] = {}
        self._pause_by_conv: dict[str, PauseLatch] = {}
        self._last_sync_sig: dict[str, tuple[Any, ...]] = {}

    # ------------------------------------------------------------------
    # Concurrency & State Helpers
    # ------------------------------------------------------------------

    def _get_lock(self, session_id: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        key = (loop_id, session_id)
        lock = self._session_locks.get(key)
        if lock is None:
            if len(self._session_locks) > 128:
                stale_keys = [k for k in self._session_locks if k[0] != loop_id]
                for k in stale_keys:
                    self._session_locks.pop(k, None)
            lock = asyncio.Lock()
            self._session_locks[key] = lock
        return lock

    def get_sync_seq(self, session_id: str) -> int:
        return self._session_epochs.get(session_id, 0)

    def _next_seq(self, session_id: str) -> int:
        nxt = self._session_epochs.get(session_id, 0) + 1
        self._session_epochs[session_id] = nxt
        return nxt

    def is_running(self, session_id: str) -> bool:
        if self._is_session_paused(session_id):
            return False
        sess = session_store.get_session(session_id)
        return bool(sess and sess.app_status == "running")

    def is_paused(self, session_id: str) -> bool:
        return self._is_session_paused(session_id)

    def any_running(self) -> bool:
        return any(
            s.get("app_status") == "running" and not self._is_session_paused(str(s.get("id") or ""))
            for s in session_store.list_sessions()
        )

    def get_live_model(self, conversation_id: str) -> str:
        return self._live_models.get(conversation_id, "")

    def get_queue(self, session_id: str) -> list[dict[str, Any]]:
        return [item.to_public_dict() for item in self._queues.get(session_id, [])]

    def _is_session_paused(self, session_id: str) -> bool:
        latch = self._pause_by_session.get(session_id)
        if latch is None:
            return False
        if time.time() > latch.expires_at:
            self._pause_by_session.pop(session_id, None)
            return False
        return True

    def _is_conv_paused(self, conversation_id: str) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        latch = self._pause_by_conv.get(cid)
        if latch is None:
            return False
        if time.time() > latch.expires_at:
            self._pause_by_conv.pop(cid, None)
            return False
        return True

    def _clear_pause_latch(self, session_id: str = "", conversation_id: str = "") -> None:
        sid = (session_id or "").strip()
        cid = (conversation_id or "").strip()
        if sid:
            self._pause_by_session.pop(sid, None)
        if cid:
            self._pause_by_conv.pop(cid, None)
            clear_running_suppression(cid)
            clear_stopped(cid)

    def should_pause_conversation(
        self,
        conversation_id: str,
        *,
        invocation_num: int | None = None,
        last_user_input: str = "",
    ) -> bool:
        """Check whether an incoming hook for this conversation should terminate/deny execution."""
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        latch = self._pause_by_conv.get(cid)
        if latch is None:
            return False
        now = time.time()
        if now > latch.expires_at:
            self._clear_pause_latch(conversation_id=cid)
            return False

        # If a brand-new turn started directly in Antigravity Desktop (`invocationNum == 0`),
        # release the old pause latch so desktop-initiated follow-ups run normally.
        if invocation_num == 0:
            cleaned_input = " ".join((last_user_input or "").split())
            input_changed = bool(
                cleaned_input and latch.last_user_input and cleaned_input != latch.last_user_input
            )
            if latch.terminated or input_changed or (now - latch.requested_at > 2.5):
                sess = session_store.find_by_agy_conversation_id(cid)
                self._clear_pause_latch(session_id=sess.id if sess else "", conversation_id=cid)
                return False

        if latch.terminated:
            return False
        return True

    def _wake(self, conversation_id: str) -> None:
        entry = self._wake_events.get(conversation_id)
        if entry is not None:
            _, ev = entry
            try:
                ev.set()
            except Exception:
                pass

    def ensure_watching(self, session_id: str, conversation_id: str) -> None:
        cid = (conversation_id or "").strip()
        if not cid:
            return
        if self._is_conv_paused(cid) or self._is_session_paused(session_id):
            return
        loop_id = id(asyncio.get_running_loop())
        existing = self._watchers.get(cid)
        if existing and not existing.done():
            self._wake(cid)
            return
        self._wake_events[cid] = (loop_id, asyncio.Event())
        task = asyncio.create_task(self._watch_loop(session_id, cid))
        self._watchers[cid] = task

    async def stop_all(self) -> None:
        tasks = list(self._watchers.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._watchers.clear()
        self._wake_events.clear()
        self._active_sessions.clear()
        self._done_broadcast.clear()
        self._pause_by_session.clear()
        self._pause_by_conv.clear()
        self._last_sync_sig.clear()
        self._pending_user_msgs.clear()

    # ------------------------------------------------------------------
    # Pause / Abort (Anti-Bounce + Official Hook Termination)
    # ------------------------------------------------------------------

    async def request_pause(self, session_id: str) -> dict[str, Any]:
        """Pause a running session cleanly without bouncing back to running."""
        sess = session_store.get_session(session_id)
        conv_id = (sess.agy_conversation_id or "").strip() if sess else ""

        last_user = ""
        if sess:
            for m in reversed(sess.messages):
                if m.role == "user" and m.content.strip():
                    last_user = " ".join(m.content.split())
                    break

        now = time.time()
        latch = PauseLatch(
            requested_at=now,
            expires_at=now + PAUSE_LATCH_TTL_SECONDS,
            last_user_input=last_user,
            terminated=False,
        )
        self._pause_by_session[session_id] = latch
        if conv_id:
            self._pause_by_conv[conv_id] = latch
            suppress_running_status(conv_id, duration=PAUSE_LATCH_TTL_SECONDS)

        # Cancel any running watcher FIRST so it cannot overwrite idle back to running.
        self._active_sessions.discard(session_id)
        self._pending_user_msgs.pop(session_id, None)
        self._last_sync_sig.pop(session_id, None)
        if conv_id:
            self._wake_events.pop(conv_id, None)
            task = self._watchers.pop(conv_id, None)
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await approval_manager.deny_for_conversation(
                conv_id,
                reason="用户已从 AgyPocket 手机端暂停当前任务。",
            )

        async with self._get_lock(session_id):
            sess = session_store.get_session(session_id)
            if not sess:
                return {"ok": False, "paused": False, "sync_seq": self.get_sync_seq(session_id)}

            idx_item = None
            if conv_id:
                idx_item = await asyncio.to_thread(get_single_conversation_index, conv_id)
                if idx_item is not None:
                    mark_stopped(idx_item)

            # Mark any streaming assistant message as aborted while keeping session status idle
            messages = list(sess.messages)
            sync_message_status(messages, "aborted")
            updated = session_store.update_session(
                session_id,
                app_status="idle",
                sync_fingerprint=(idx_item.fingerprint if idx_item else sess.sync_fingerprint),
                messages=messages,
            )
            seq = self._next_seq(session_id)
            self._done_broadcast.add(session_id)

            if updated:
                queue_payload = self.get_queue(session_id)
                await approval_manager.broadcast(
                    {
                        "type": "session_synced",
                        "session_id": updated.id,
                        "agy_conversation_id": conv_id,
                        "session": updated.model_dump(),
                        "app_status": "idle",
                        "running": False,
                        "paused": True,
                        "sync_seq": seq,
                        "queued_messages": queue_payload,
                    }
                )
                await approval_manager.broadcast(
                    {
                        "type": "run_done",
                        "session_id": updated.id,
                        "status": "aborted",
                        "app_status": "idle",
                        "paused": True,
                        "sync_seq": seq,
                        "message_id": updated.messages[-1].id if updated.messages else "",
                        "agy_conversation_id": conv_id,
                        "timestamp": time.time(),
                    }
                )
            return {
                "ok": True,
                "paused": True,
                "sync_seq": seq,
                "queued_messages": self.get_queue(session_id),
            }

    async def stop_watching_session(self, session_id: str) -> bool:
        """Backwards-compatible alias for request_pause."""
        res = await self.request_pause(session_id)
        return bool(res.get("ok"))

    # ------------------------------------------------------------------
    # Queued Messages (Desktop-Style 待发送条条 + Live Mid-Turn Injection)
    # ------------------------------------------------------------------

    async def queue_message(
        self,
        session_id: str,
        prompt: str,
        model_id: str = "",
        project_id: str = "",
        attach_screenshot_path: str | None = None,
        queue_id: str = "",
    ) -> dict[str, Any]:
        cleaned = (prompt or "").strip()
        if not cleaned:
            return {"ok": False, "queued": False, "queue": self.get_queue(session_id)}

        # If the session already finished on the backend (not manually paused), dispatch right away
        # so the message never sits stranded in the queue without a future Stop trigger.
        currently_running = self.is_running(session_id) or (session_id in self._active_sessions)
        if not currently_running and not self._is_session_paused(session_id):
            asyncio.create_task(
                self.send_prompt(
                    session_id=session_id,
                    prompt=cleaned,
                    model_id=model_id,
                    project_id=project_id,
                    attach_screenshot_path=attach_screenshot_path,
                )
            )
            return {
                "ok": True,
                "queued": False,
                "dispatched": True,
                "queue": self.get_queue(session_id),
                "sync_seq": self.get_sync_seq(session_id),
            }

        qid = (queue_id or "").strip()[:40] or f"q-{uuid.uuid4().hex[:8]}"
        if any(item.id == qid for item in self._queues.get(session_id, [])):
            return {"ok": True, "queued": True, "queue": self.get_queue(session_id),
                    "sync_seq": self.get_sync_seq(session_id)}
        item = QueuedMessage(
            id=qid,
            content=cleaned,
            model=(model_id or "").strip(),
            project_id=(project_id or "").strip(),
            attach_screenshot_path=attach_screenshot_path,
        )
        self._queues.setdefault(session_id, []).append(item)
        seq = self._next_seq(session_id)
        queue_payload = self.get_queue(session_id)
        await approval_manager.broadcast(
            {
                "type": "queue_updated",
                "session_id": session_id,
                "queue": queue_payload,
                "sync_seq": seq,
            }
        )
        return {
            "ok": True,
            "queued": True,
            "dispatched": False,
            "item": item.to_public_dict(),
            "queue": queue_payload,
            "sync_seq": seq,
        }

    async def cancel_queued_message(self, session_id: str, queue_id: str) -> dict[str, Any]:
        q = self._queues.get(session_id, [])
        before = len(q)
        remaining = [item for item in q if item.id != queue_id]
        if remaining:
            self._queues[session_id] = remaining
        else:
            self._queues.pop(session_id, None)
        removed = len(remaining) < before
        seq = self._next_seq(session_id)
        queue_payload = self.get_queue(session_id)
        await approval_manager.broadcast(
            {
                "type": "queue_updated",
                "session_id": session_id,
                "queue": queue_payload,
                "sync_seq": seq,
            }
        )
        return {"ok": removed, "queue": queue_payload, "sync_seq": seq}

    async def send_queued_now(self, session_id: str, queue_id: str) -> dict[str, Any]:
        """Pop one queued message and immediately inject it into the conversation without interrupting."""
        q = self._queues.get(session_id, [])
        target: QueuedMessage | None = None
        remaining: list[QueuedMessage] = []
        for item in q:
            if target is None and item.id == queue_id:
                target = item
            else:
                remaining.append(item)
        if target is None:
            return {"ok": False, "queue": self.get_queue(session_id), "sync_seq": self.get_sync_seq(session_id)}

        if remaining:
            self._queues[session_id] = remaining
        else:
            self._queues.pop(session_id, None)

        seq = self._next_seq(session_id)
        queue_payload = self.get_queue(session_id)
        await approval_manager.broadcast(
            {
                "type": "queue_updated",
                "session_id": session_id,
                "queue": queue_payload,
                "sync_seq": seq,
            }
        )

        await self.send_prompt(
            session_id=session_id,
            prompt=target.content,
            model_id=target.model,
            project_id=target.project_id,
            attach_screenshot_path=target.attach_screenshot_path,
            inject_live=True,
        )
        return {"ok": True, "dispatched_id": target.id, "queue": self.get_queue(session_id),
                "sync_seq": self.get_sync_seq(session_id)}

    def _maybe_schedule_queue_flush(self, session_id: str) -> None:
        if self._is_session_paused(session_id):
            return
        if session_id in self._flushing_sessions:
            return
        if not self._queues.get(session_id):
            return
        self._flushing_sessions.add(session_id)
        try:
            asyncio.create_task(self._flush_next_queued(session_id))
        except RuntimeError:
            self._flushing_sessions.discard(session_id)

    async def _flush_next_queued(self, session_id: str) -> None:
        try:
            await asyncio.sleep(0.15)
            if self._is_session_paused(session_id) or session_id in self._active_sessions:
                return
            q = self._queues.get(session_id, [])
            if not q:
                return
            nxt = q.pop(0)
            if not q:
                self._queues.pop(session_id, None)
            seq = self._next_seq(session_id)
            await approval_manager.broadcast(
                {
                    "type": "queue_updated",
                    "session_id": session_id,
                    "queue": self.get_queue(session_id),
                    "sync_seq": seq,
                }
            )
            await self.send_prompt(
                session_id=session_id,
                prompt=nxt.content,
                model_id=nxt.model,
                project_id=nxt.project_id,
                attach_screenshot_path=nxt.attach_screenshot_path,
                inject_live=False,
            )
        finally:
            self._flushing_sessions.discard(session_id)

    # ------------------------------------------------------------------
    # Hook Event Handlers (PreToolUse / PreInvocation / PostToolUse / Stop)
    # ------------------------------------------------------------------

    async def handle_pre_invocation_hook(self, payload: dict[str, Any]) -> dict[str, Any]:
        conv_id = str(payload.get("conversationId") or "").strip()
        raw_inv = payload.get("invocationNum")
        invocation_num = int(raw_inv) if isinstance(raw_inv, int) else None
        last_user_input = str(payload.get("lastUserInput") or "")

        if conv_id and self.should_pause_conversation(
            conv_id,
            invocation_num=invocation_num,
            last_user_input=last_user_input,
        ):
            latch = self._pause_by_conv.get(conv_id)
            if latch is not None:
                latch.terminated = True
                latch.expires_at = min(latch.expires_at, time.time() + 10.0)
            suppress_running_status(conv_id, duration=10.0)
            return {
                "ok": True,
                "terminationBehavior": "terminate",
                "injectSteps": [
                    {
                        "errorMessage": {
                            "userMessage": "已由 AgyPocket 手机端暂停当前任务。"
                        }
                    }
                ],
            }

        await self.handle_hook_event("PreInvocation", payload)
        return {"ok": True}

    async def handle_hook_event(self, event_type: str, payload: dict[str, Any]) -> None:
        conv_id = str(payload.get("conversationId") or "").strip()
        model_name = str(payload.get("modelName") or "").strip()

        if conv_id and model_name:
            self._live_models[conv_id] = model_name
            sess = session_store.find_by_agy_conversation_id(conv_id)
            if sess:
                session_store.update_session(sess.id, active_model=model_name)
            await approval_manager.broadcast(
                {
                    "type": "active_model",
                    "conversation_id": conv_id,
                    "session_id": sess.id if sess else "",
                    "model_name": model_name,
                }
            )

        await approval_manager.broadcast(
            {
                "type": "hook_event",
                "event": event_type,
                "conversation_id": conv_id,
                "model_name": model_name,
            }
        )

        if not conv_id:
            return

        sess = session_store.find_by_agy_conversation_id(conv_id)
        if event_type == "Stop":
            fully_idle = bool(payload.get("fullyIdle", True))
            was_manually_paused = self._is_conv_paused(conv_id) or (
                bool(sess) and self._is_session_paused(sess.id)
            )
            if was_manually_paused and fully_idle:
                latch = self._pause_by_conv.get(conv_id)
                if latch is not None:
                    latch.terminated = True
                    latch.expires_at = min(latch.expires_at, time.time() + PAUSE_SETTLE_SECONDS)
                suppress_running_status(conv_id, duration=PAUSE_SETTLE_SECONDS)
                if sess:
                    await self._sync_once(sess.id, conv_id, force_idle=True, force_parse=True)
                    self._active_sessions.discard(sess.id)
                self._wake(conv_id)
                return

            if sess:
                await self._sync_once(sess.id, conv_id, force_idle=fully_idle, force_parse=True)
                if fully_idle:
                    self._active_sessions.discard(sess.id)
                    pending_list = self._pending_user_msgs.get(sess.id, [])
                    kept = [p for p in pending_list if (time.time() - p.sent_at) <= 15.0]
                    if kept:
                        self._pending_user_msgs[sess.id] = kept
                    else:
                        self._pending_user_msgs.pop(sess.id, None)
                    self._maybe_schedule_queue_flush(sess.id)
            self._wake(conv_id)
            return

        # Ignore wind-down PreToolUse/PostToolUse/PreInvocation hooks while paused so UI never bounces back.
        if self._is_conv_paused(conv_id) or (sess and self._is_session_paused(sess.id)):
            return

        if sess:
            self.ensure_watching(sess.id, conv_id)
        self._wake(conv_id)

    # ------------------------------------------------------------------
    # Prompt Dispatch (Idle Start + Live Mid-Turn Injection)
    # ------------------------------------------------------------------

    async def send_prompt(
        self,
        session_id: str,
        prompt: str,
        model_id: str = "",
        project_id: str = "",
        attach_screenshot_path: str | None = None,
        inject_live: bool = False,
    ) -> None:
        settings = load_settings()
        sess = session_store.get_session(session_id)
        if not sess:
            sess = session_store.create_session(model=model_id or settings.model, project_id=project_id)
            session_id = sess.id

        conv_id = (sess.agy_conversation_id or "").strip()
        was_already_running = (
            bool(conv_id)
            and not self._is_session_paused(session_id)
            and (inject_live or session_id in self._active_sessions or sess.app_status == "running")
        )

        # Explicitly starting or injecting a user message clears any prior pause latch.
        self._clear_pause_latch(session_id=session_id, conversation_id=conv_id)
        self._done_broadcast.discard(session_id)
        self._last_sync_sig.pop(session_id, None)

        effective_prompt = prompt.strip()
        if attach_screenshot_path:
            effective_prompt = (
                f"{effective_prompt}\n\n[附带远程电脑当前屏幕截图路径: {attach_screenshot_path}]"
            )

        display_user_content = rewrite_markdown_media(prompt.strip()) or prompt.strip()
        user_msg = ChatMessage(id="phone-" + uuid.uuid4().hex, role="user", content=display_user_content, status="done")
        session_store.append_message(session_id, user_msg)

        assistant_msg: ChatMessage | None = None
        if not was_already_running:
            assistant_msg = ChatMessage(role="assistant", content="", thought="", cards=[], status="streaming")
            session_store.append_message(session_id, assistant_msg)

        pending_entry = PendingUserMessage(
            id=user_msg.id, raw_prompt=prompt.strip(), user_msg=user_msg, sent_at=user_msg.timestamp,
            assistant_placeholder=assistant_msg,
            seen_ids={m.id for m in sess.messages if m.role == "user" and m.timestamp >= user_msg.timestamp - 5},
        )
        self._pending_user_msgs.setdefault(session_id, []).append(pending_entry)
        chosen_model = (model_id or sess.model or settings.model).strip()
        seq = self._next_seq(session_id)

        if assistant_msg is not None:
            await approval_manager.broadcast(
                {
                    "type": "run_start",
                    "session_id": session_id,
                    "message_id": assistant_msg.id,
                    "user_message": user_msg.model_dump(),
                    "queued_messages": self.get_queue(session_id),
                    "permission_mode": sess.permission_mode or settings.default_permission_mode,
                    "model": chosen_model or "default",
                    "sync_seq": seq,
                }
            )
        else:
            fresh_sess = session_store.get_session(session_id)
            if fresh_sess:
                await approval_manager.broadcast(
                    {
                        "type": "session_synced",
                        "session_id": fresh_sess.id,
                        "agy_conversation_id": conv_id,
                        "session": fresh_sess.model_dump(),
                        "app_status": "running",
                        "running": True,
                        "sync_seq": seq,
                        "queued_messages": self.get_queue(session_id),
                    }
                )

        status = await bridge_client.get_status()
        if not status.get("sidecar_running"):
            self._fail_pending(session_id, pending_entry)
            install_script = PROJECT_ROOT / "install-bridge-plugin.ps1"
            guide_card = {
                "cardType": "core.auth-guide",
                "id": f"bridge-{uuid.uuid4().hex[:6]}",
                "data": {
                    "title": "请先重启桌面版 Antigravity 以启用联动插件",
                    "message": status.get("detail")
                    or "agy-pocket-bridge Sidecar 尚未在线，请确认已运行 install-bridge-plugin.ps1 并重启桌面版 Antigravity。",
                    "command": f'powershell -ExecutionPolicy Bypass -File "{install_script}"',
                },
            }
            target_mid = assistant_msg.id if assistant_msg is not None else f"err-{uuid.uuid4().hex[:8]}"
            if assistant_msg is not None:
                session_store.update_last_assistant_message(
                    session_id,
                    assistant_msg.id,
                    "桌面版联动 Sidecar 尚未连接。",
                    "",
                    [guide_card],
                    "error",
                )
            await approval_manager.broadcast(
                {
                    "type": "card_emit",
                    "session_id": session_id,
                    "message_id": target_mid,
                    "card": guide_card,
                }
            )
            await approval_manager.broadcast(
                {
                    "type": "run_done",
                    "session_id": session_id,
                    "message_id": target_mid,
                    "failed_user_id": user_msg.id,
                    "status": "error",
                    "sync_seq": self._next_seq(session_id),
                    "timestamp": time.time(),
                }
            )
            return

        self._active_sessions.add(session_id)
        session_store.update_session(session_id, app_status="running")

        try:
            raw_pid = (project_id or sess.project_id or str(status.get("bound_project_id") or "")).strip()
            target_project_id = "" if raw_pid.lower() == "outside-of-project" else raw_pid
            if not conv_id:
                before_ids = {item.conversation_id for item in scan_local_antigravity_index()}
                title_hint = sess.title if sess.title not in {"新对话", "主工作台"} else ""
                new_model_slug = model_catalog_service.resolve_model_slug(chosen_model)
                resp = await bridge_client.new_conversation(
                    prompt=effective_prompt,
                    model=new_model_slug,
                    title=title_hint,
                    project_id=target_project_id,
                )
                conv_id = str(resp.get("conversation_id") or "").strip()
                if not conv_id:
                    await asyncio.sleep(0.5)
                    for item in scan_local_antigravity_index():
                        if item.conversation_id not in before_ids:
                            conv_id = item.conversation_id
                            break
                if not conv_id:
                    raise RuntimeError("agentapi new-conversation 未返回 conversation_id")

                session_store.update_session(
                    session_id,
                    agy_conversation_id=conv_id,
                    model="",
                    active_model=new_model_slug or chosen_model or sess.active_model,
                    project_id=target_project_id,
                    source="antigravity_local",
                    app_status="running",
                )
            else:
                supports_as_user = bool(status.get("supports_as_user", False))
                supports_send_model = bool(status.get("supports_send_model", False))
                requested_slug = model_catalog_service.resolve_model_slug(model_id or sess.model)
                current_slug = model_catalog_service.resolve_model_slug(sess.active_model)
                switch_model_slug = (
                    requested_slug
                    if (supports_send_model and requested_slug and (requested_slug != current_slug or bool(sess.model)))
                    else ""
                )

                dispatched = False
                dispatched_as_user = False

                # Preferred in Antigravity v2.39+: native Sidecar `--as-user [--model=...]`
                # Supports live mid-turn user message delivery without interrupting running tasks!
                if supports_as_user:
                    send_resp = await bridge_client.send_message(
                        conversation_id=conv_id,
                        prompt=effective_prompt,
                        project_id=target_project_id,
                        model=switch_model_slug,
                        as_user=True,
                    )
                    dispatched = True
                    dispatched_as_user = bool(send_resp.get("dispatched_as_user", False))

                # Legacy fallback when Sidecar does not support `--as-user` yet
                if not dispatched and settings.message_dispatch_mode == "native_first":
                    base_idx, base_msgs = await asyncio.to_thread(get_single_conversation_snapshot, conv_id)
                    before_size = base_idx.transcript_size if base_idx else 0
                    before_steps = base_idx.step_count if base_idx else 0
                    before_count = len(base_msgs) if base_msgs is not None else 0
                    ui_ok, _ = await asyncio.to_thread(
                        try_send_via_desktop_ui,
                        effective_prompt,
                        sess.title,
                        conv_id,
                    )
                    if ui_ok:
                        for _ in range(8):
                            await asyncio.sleep(0.25)
                            cur_idx, cur_msgs = await asyncio.to_thread(get_single_conversation_snapshot, conv_id)
                            if cur_idx and (
                                cur_idx.transcript_size > before_size
                                or cur_idx.step_count > before_steps
                                or cur_idx.app_status == "running"
                            ):
                                dispatched = True
                                break
                            if cur_msgs is not None and len(cur_msgs) > before_count:
                                dispatched = True
                                break

                if not dispatched:
                    await bridge_client.send_message(
                        conversation_id=conv_id,
                        prompt=effective_prompt,
                        project_id=target_project_id,
                        as_user=False,
                    )

                upd_kwargs: dict[str, Any] = {"app_status": "running"}
                if dispatched_as_user and switch_model_slug:
                    upd_kwargs["active_model"] = switch_model_slug
                    upd_kwargs["model"] = ""
                    self._live_models[conv_id] = switch_model_slug
                session_store.update_session(session_id, **upd_kwargs)

            self.ensure_watching(session_id, conv_id)
            await self._sync_once(session_id, conv_id, force_parse=True)
        except Exception as exc:
            # Remove only this failed pending entry
            self._fail_pending(session_id, pending_entry)

            if not was_already_running:
                self._active_sessions.discard(session_id)
                session_store.update_session(session_id, app_status="error")
            target_mid = assistant_msg.id if assistant_msg is not None else f"err-{uuid.uuid4().hex[:8]}"
            if assistant_msg is not None:
                session_store.update_last_assistant_message(
                    session_id,
                    assistant_msg.id,
                    f"发送到 Antigravity 桌面版失败：{exc}",
                    "",
                    [],
                    "error",
                )
            await approval_manager.broadcast(
                {
                    "type": "run_error",
                    "session_id": session_id,
                    "message_id": target_mid,
                    "failed_user_id": user_msg.id,
                    "message": str(exc),
                    "sync_seq": self._next_seq(session_id),
                }
            )
            if not was_already_running:
                await approval_manager.broadcast(
                    {
                        "type": "run_done",
                        "session_id": session_id,
                        "message_id": target_mid,
                        "status": "error",
                        "sync_seq": self._next_seq(session_id),
                        "timestamp": time.time(),
                    }
                )

    async def fork_with_model(
        self,
        session_id: str,
        new_model_id: str,
        user_prompt: str = "",
    ) -> ChatSession:
        src = session_store.get_session(session_id)
        if not src:
            raise ValueError("源会话不存在")
        target_model = (new_model_id or "").strip()
        if not target_model:
            raise ValueError("请先选择目标模型与思考强度")

        status = await bridge_client.get_status()
        if not status.get("sidecar_running"):
            raise RuntimeError(status.get("detail") or "Antigravity Sidecar 未运行")

        snippets: list[str] = []
        for m in src.messages[-4:]:
            role_label = "用户" if m.role == "user" else "助手"
            body = (m.content or "").strip()
            if body:
                snippets.append(f"[{role_label}]: {body[:500]}")
        context_block = "\n".join(snippets)[-2200:]

        if user_prompt.strip():
            handoff = (
                f"这是从桌面会话「{src.title}」切换模型后的同项目续聊。\n"
                f"工作区: {src.workspace_dir or '默认项目'}\n\n"
                f"近期上下文摘要：\n{context_block}\n\n"
                f"请基于上述上下文继续执行用户最新需求：\n{user_prompt.strip()}"
            )
        else:
            handoff = (
                f"这是从桌面会话「{src.title}」切换模型后的同项目续聊。\n"
                f"工作区: {src.workspace_dir or '默认项目'}\n\n"
                f"近期上下文摘要：\n{context_block}\n\n"
                "请简短确认已承接以上上下文，并等待我下一条指令。"
            )

        new_title = f"{src.title[:24]} (续)"
        target_project_id = (src.project_id or str(status.get("bound_project_id") or "")).strip()
        before_ids = {item.conversation_id for item in scan_local_antigravity_index()}
        resp = await bridge_client.new_conversation(
            prompt=handoff,
            model=target_model,
            title=new_title,
            project_id=target_project_id,
        )
        conv_id = str(resp.get("conversation_id") or "").strip()
        if not conv_id:
            await asyncio.sleep(0.5)
            for item in scan_local_antigravity_index():
                if item.conversation_id not in before_ids:
                    conv_id = item.conversation_id
                    break
        if not conv_id:
            raise RuntimeError("新开续聊成功但未捕获到新的 conversation_id")

        created = session_store.upsert_synced_session(
            agy_conv_id=conv_id,
            title=new_title,
            workspace_dir=src.workspace_dir,
            messages=[
                ChatMessage(role="user", content=user_prompt.strip() or f"[切换模型为 {target_model} 续聊]", status="done"),
                ChatMessage(role="assistant", content="", thought="", cards=[], status="streaming"),
            ],
            sync_fingerprint="",
            step_count=0,
            updated_at=time.time(),
            project_id=src.project_id or str(status.get("bound_project_id") or ""),
            active_model=target_model,
            app_status="running",
        )
        self._active_sessions.add(created.id)
        self._done_broadcast.discard(created.id)
        self.ensure_watching(created.id, conv_id)
        await approval_manager.broadcast(
            {
                "type": "session_synced",
                "session_id": created.id,
                "agy_conversation_id": conv_id,
                "session": created.model_dump(),
                "app_status": "running",
                "running": True,
                "sync_seq": self._next_seq(created.id),
                "queued_messages": self.get_queue(created.id),
            }
        )
        return created

    # ------------------------------------------------------------------
    # Incremental Transcript Sync & Watch Loop
    # ------------------------------------------------------------------

    def _fail_pending(self, session_id, entry):
        remaining = [p for p in self._pending_user_msgs.get(session_id, []) if p.id != entry.id]
        if remaining:
            self._pending_user_msgs[session_id] = remaining
        else:
            self._pending_user_msgs.pop(session_id, None)
        current = session_store.get_session(session_id)
        if current and (failed := next((m for m in current.messages if m.id == entry.id), None)):
            failed.status = "error"
            session_store.update_session(session_id, messages=current.messages)

    @staticmethod
    def _unmatched(pending: list[PendingUserMessage], transcript: list[ChatMessage]):
        # Match each native step at most once, across polls too. In particular
        # "yes" must not eat "yes, and ..." or a second deliberate "yes".
        if not pending:
            return []
        cutoff = min(p.sent_at for p in pending) - 5
        users = [(m, " ".join(m.content.split())) for m in transcript
                 if m.role == "user" and m.timestamp >= cutoff]
        claimed = set()
        remaining = []
        for p in pending:
            variants = {" ".join(s.split()) for s in (p.raw_prompt, p.user_msg.content) if s}
            for msg, clean in users:
                if msg.id in claimed or msg.id in p.seen_ids or msg.timestamp < p.sent_at - 5:
                    continue
                if clean in variants or clean.partition(" [附带远程电脑当前屏幕截图路径:")[0] in variants:
                    claimed.add(msg.id)
                    break
            else:
                remaining.append(p)
        for p in remaining:
            p.seen_ids.update(claimed)
        return remaining

    @staticmethod
    def _merge_pending(transcript, pending):
        # Never sort native history: its step order is authoritative. Insert
        # only unconfirmed local bubbles before later desktop responses.
        merged = list(transcript)
        for p in pending:
            at = next((i for i, msg in enumerate(merged) if msg.timestamp > p.sent_at), len(merged))
            merged.insert(at, p.user_msg)
            if (at == len(merged) - 1 and p is pending[-1] and not p.settling
                    and p.assistant_placeholder is not None):
                merged.append(p.assistant_placeholder)
        return merged

    async def _sync_once(
        self,
        session_id: str,
        conversation_id: str,
        force_idle: bool = False,
        force_parse: bool = False,
    ) -> str:
        async with self._get_lock(session_id):
            sess = session_store.get_session(session_id)
            if not sess:
                return "idle"

            idx_item = await asyncio.to_thread(get_single_conversation_index, conversation_id)

            was_running = (
                session_id in self._active_sessions
                or sess.app_status == "running"
                or any(m.status in {"running", "streaming"} for m in sess.messages)
            )
            manually_paused = self._is_session_paused(session_id) or self._is_conv_paused(conversation_id)
            if manually_paused:
                force_idle = True

            now = time.time()
            raw_pending = list(self._pending_user_msgs.get(session_id, []))
            pending_entries: list[PendingUserMessage] = []
            for p in raw_pending:
                if force_idle:
                    p.settling = True
                if manually_paused or (now - p.sent_at) > (15 if p.settling else SILENCE_SECONDS):
                    continue
                pending_entries.append(p)
            if pending_entries:
                self._pending_user_msgs[session_id] = pending_entries
            else:
                self._pending_user_msgs.pop(session_id, None)
                if raw_pending and not idx_item:
                    force_idle = True

            if force_idle and idx_item is not None:
                mark_stopped(idx_item)

            app_status = "idle" if force_idle else (idx_item.app_status if idx_item else sess.app_status)
            if not idx_item and not pending_entries:
                if now - sess.last_synced_at > SILENCE_SECONDS and sess.last_synced_at:
                    app_status = "idle"
            if any(not p.settling for p in pending_entries) and not force_idle:
                app_status = "running"

            live_model = self._live_models.get(conversation_id, "")
            prelim_model = live_model or (idx_item.active_model if idx_item else "") or sess.active_model or sess.model
            prelim_title = (idx_item.title if idx_item and idx_item.title else sess.title)
            queue_payload = self.get_queue(session_id)

            sync_sig = (
                idx_item.fingerprint if idx_item else "",
                app_status,
                prelim_model,
                prelim_title,
                tuple(p.id for p in pending_entries),
                tuple(q["id"] for q in queue_payload),
            )
            if not force_parse and not force_idle and self._last_sync_sig.get(session_id) == sync_sig:
                # Nothing changed on disk or in status; skip full transcript parse, disk write & redundant WS spam.
                return app_status

            telemetry = await asyncio.to_thread(read_conversation_telemetry, conversation_id)
            tel_model = str(telemetry.get("model_name") or "") if telemetry else ""
            final_model = (
                live_model
                or tel_model
                or (idx_item.active_model if idx_item else "")
                or sess.active_model
                or sess.model
            )

            parsed_msgs: list[ChatMessage] | None = None
            if idx_item is not None:
                parsed_msgs = await asyncio.to_thread(
                    parse_transcript_messages,
                    idx_item.transcript_path,
                    idx_item.full_path,
                )
                sync_message_status(parsed_msgs, app_status)

            messages_to_store = sess.messages
            if parsed_msgs is not None:
                # Sidecar dispatch can start while transcript I/O is off-loop.
                # A stale parser must not overwrite a newer pending message.
                if self._pending_user_msgs.get(session_id, []) != pending_entries:
                    self._last_sync_sig.pop(session_id, None)
                    return app_status
                remaining_pending = self._unmatched(pending_entries, parsed_msgs)
                if remaining_pending:
                    self._pending_user_msgs[session_id] = remaining_pending
                else:
                    self._pending_user_msgs.pop(session_id, None)

                if remaining_pending:
                    messages_to_store = self._merge_pending(parsed_msgs, remaining_pending)
                elif parsed_msgs:
                    messages_to_store = list(parsed_msgs)

                if app_status == "running" and messages_to_store and messages_to_store[-1].role == "user":
                    messages_to_store = [
                        *messages_to_store,
                        ChatMessage(role="assistant", content="", thought="", cards=[], status="streaming"),
                    ]

            if any(not p.settling for p in self._pending_user_msgs.get(session_id, [])) and not force_idle:
                app_status = "running"
            if app_status == "running":
                self._active_sessions.add(session_id)
                self._done_broadcast.discard(session_id)
            else:
                self._active_sessions.discard(session_id)

            # Queue changes have their own sequence. Don't attach an old queue
            # to a newer session_synced event after awaiting disk reads.
            queue_payload = self.get_queue(session_id)
            final_sig = (
                idx_item.fingerprint if idx_item else "",
                app_status,
                final_model,
                prelim_title,
                tuple(p.id for p in self._pending_user_msgs.get(session_id, [])),
                tuple(q["id"] for q in queue_payload),
            )
            self._last_sync_sig[session_id] = final_sig

            updated = session_store.update_session(
                session_id,
                title=prelim_title,
                project_id=(idx_item.project_id if idx_item and idx_item.project_id else sess.project_id),
                workspace_dir=(idx_item.workspace_dir if idx_item and idx_item.workspace_dir else sess.workspace_dir),
                active_model=final_model,
                app_status=app_status,
                sync_fingerprint=(idx_item.fingerprint if idx_item else sess.sync_fingerprint),
                step_count=(idx_item.step_count if idx_item else sess.step_count),
                last_synced_at=time.time() if idx_item else (sess.last_synced_at or sess.updated_at),
                messages=messages_to_store,
            )

            if updated:
                seq = self._next_seq(session_id)
                await approval_manager.broadcast(
                    {
                        "type": "session_synced",
                        "session_id": updated.id,
                        "agy_conversation_id": conversation_id,
                        "session": updated.model_dump(),
                        "app_status": app_status,
                        "running": app_status == "running",
                        "paused": manually_paused,
                        "sync_seq": seq,
                        "queued_messages": queue_payload,
                        "telemetry": telemetry,
                    }
                )
                if app_status != "running" and (was_running or force_idle) and session_id not in self._done_broadcast:
                    self._done_broadcast.add(session_id)
                    done_status = "error" if app_status == "error" else ("aborted" if manually_paused else "done")
                    await approval_manager.broadcast(
                        {
                            "type": "run_done",
                            "session_id": updated.id,
                            "status": done_status,
                            "app_status": app_status,
                            "paused": manually_paused,
                            "sync_seq": seq,
                            "message_id": updated.messages[-1].id if updated.messages else "",
                            "agy_conversation_id": conversation_id,
                            "timestamp": time.time(),
                        }
                    )
                    if app_status == "idle" and not manually_paused:
                        self._maybe_schedule_queue_flush(session_id)
            return app_status

    async def _watch_loop(self, session_id: str, conversation_id: str) -> None:
        quiet_ticks = 0
        try:
            while True:
                if self._is_conv_paused(conversation_id) or self._is_session_paused(session_id):
                    break
                app_status = await self._sync_once(session_id, conversation_id)
                if app_status != "running" and not self._pending_user_msgs.get(session_id):
                    quiet_ticks += 1
                    if quiet_ticks >= 3:
                        break
                else:
                    quiet_ticks = 0

                entry = self._wake_events.get(conversation_id)
                wake = entry[1] if entry is not None else None
                if wake is not None:
                    wake.clear()
                    try:
                        await asyncio.wait_for(wake.wait(), timeout=1.2)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(1.2)
        except asyncio.CancelledError:
            pass
        finally:
            cur_task = asyncio.current_task()
            if self._watchers.get(conversation_id) is cur_task:
                self._watchers.pop(conversation_id, None)
                self._wake_events.pop(conversation_id, None)
            self._active_sessions.discard(session_id)


live_coordinator = DesktopLiveCoordinator()
