"""Read-only task index for the local desktop control pipe.

No HTTP routes, session creation, replies, approvals, or raw tool data here.
The desktop selects a source and session independently of the phone.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import suppress
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from app.agents import registry
from app.agents.port import Port, PortError
from app.agy.approvals import approval_manager
from app.agy.bridge_client import bridge_client
from app.agy.live_watcher import live_coordinator
from app.agy.projects import list_antigravity_projects
from app.agy.sessions import SILENCE_SECONDS
from app.codex import relay
from app.codex.activity import turn_activity
from app.codex.catalog import local_path
from app.codex.projection import project_item
from app.codex.service import using_rpc
from app.codex.transport import TransportError
from app.config import get_data_dir


def _label(value, limit=120):
    return " ".join(str(value or "").split())[:limit]


def _stamp(value):
    return int(value) if type(value) in (int, float) and 0 < value < 253402300799 else 0


def _source(key, name, state, note):
    return dict(key=key, name=name, state=state, note=note)


def _row(key, tid, title, project, updated, status, *, model="", folder="", **extra):
    return dict(source=key, id=tid, title=_label(title) or "新会话", project=_label(project) or "无项目",
                updated=_stamp(updated), status=status, model=_label(model, 80),
                folder=local_path(folder) if isinstance(folder, str) else "", **extra)


def _last(messages):
    for m in reversed(messages):
        if not isinstance(m, dict) or m.get("role") not in ("assistant", "user"):
            continue
        text = _label(m.get("content"), 460)
        if text:
            return dict(who="上次回复" if m["role"] == "assistant" else "用户消息", preview=text)
    return {}


def _agy_read(path):
    # Use the atomically published file. The regular history loader can
    # normalize stale sessions on read, which a desktop overview must not do.
    projects = {p["id"]: p for p in list_antigravity_projects()["projects"]}
    sessions = json.loads(path.read_bytes())
    if not isinstance(sessions, list):
        raise ValueError("invalid index")
    result = []
    for item in sessions:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            continue
        project = projects.get(item.get("project_id")) or {}
        folder = project.get("primary_folder") or item.get("workspace_dir") or ""
        title = project.get("name") or (Path(folder).name if isinstance(folder, str) else "")
        row = _row("agy", item["id"], item.get("title"), title, item.get("updated_at"), item.get("app_status"),
                   model=item.get("active_model") or item.get("model"), folder=folder,
                   steps=_stamp(item.get("step_count")), project_id=_label(item.get("project_id"), 256))
        # Only send the selected preview across the private pipe.
        result.append((row, item.get("agy_conversation_id") or "", _last(item.get("messages") or [])))
    return result


def _custom(selected):
    sources, rows = [], []
    for info in registry.listing():
        key, online = info["id"], info["online"]
        status, note = ("ok", "适配器在线") if online else ("offline", "等待本机适配器重新连接")
        try:
            with registry.link(key).db() as db:
                pending = dict(db.execute("SELECT thread,count(*) FROM inbox WHERE state IN ('pending','taken') "
                                          "AND deadline>? GROUP BY thread", (int(time.time()),)))
                records = db.execute("SELECT * FROM sessions ORDER BY updated DESC LIMIT 500")
                for s in records:
                    tid = s["thread"]
                    st = s["status"] if online and s["updated"] else "offline"
                    row = _row(key, tid, s["title"], s["project"], s["updated"], st, pending=pending.get(tid, 0))
                    if selected == (key, tid):
                        item = db.execute("SELECT role,body content FROM messages WHERE thread=? AND stamp>? "
                                          "AND role IN ('assistant','user') ORDER BY rowid DESC LIMIT 1",
                                          (tid, time.time() - 86400)).fetchone()
                        if item:
                            row.update(_last([dict(item)]))
                    rows.append(row)
        except (OSError, sqlite3.Error, PortError, TypeError, ValueError):
            status, note = "error", "接入状态有变化，请重新检查"
        sources.append(_source(key, info["name"], status, note))
    return sources, rows


def _deliveries():
    """A hook heartbeat is a hint. Compare its turn with the native turn."""
    live, pending, passed = {}, {}, {}
    if relay.path().is_file():
        with suppress(OSError, PortError, sqlite3.Error):
            with Port(relay.path()).db() as db:
                clock = int(time.time())
                for r in db.execute("SELECT * FROM live WHERE open=1 ORDER BY seen,rowid"):
                    if relay._online(r, clock):
                        live[r["thread"]] = r["turn"]
                pending = dict(db.execute("SELECT thread,count(*) FROM inbox WHERE state='pending' AND deadline>? "
                                          "GROUP BY thread", (clock,)))
                passed = dict(db.execute("SELECT thread,max(changed) FROM inbox WHERE state='passed' AND changed>? "
                                         "GROUP BY thread", (clock - 86400,)))
    return live, pending, passed


@using_rpc
async def _inspect_codex(service, board, selected):
    await service.catalog.refresh()
    current = list(service.catalog.threads.values())
    live, pending, passed = await asyncio.to_thread(_deliveries)
    clock = time.time()
    approvals = Counter(a["thread_id"] for a in service.approvals.list())
    questions = Counter(q["thread_id"] for q in service.questions.list())
    # The normal phone path already verifies async choices against the latest
    # turn and suppresses answered ones. Only count them here, never auto-answer.
    with suppress(TimeoutError, TransportError, ValueError, KeyError):
        async with asyncio.timeout(1.8):
            for q in await service.background_questions("", board.checked):
                if q.get("kind") == "async":
                    questions[q["thread_id"]] += 1

    rows = []
    candidates = []
    keep = set()
    for raw in current:
        tid = raw["id"]
        keep.add(tid)
        state = service.states.get(tid)
        status = state.status(raw) if state else ("external" if (raw.get("status") or {}).get("type") == "active" else "idle")
        meta = service.catalog.summary(raw, status, 0)
        row = _row("codex", tid, meta["title"], meta["project_name"], meta["updated_at"], status,
                   model=meta["model"], folder=meta["cwd"], approvals=approvals[tid], questions=questions[tid],
                   pending=pending.get(tid, 0), delivered=_stamp(passed.get(tid)), project_id=meta["project_id"])
        rows.append(row)
        cached = board.tips.get(tid)
        if status in ("idle", "external") and cached and cached[0] == row["updated"]:
            row.update(cached[1])
            if row.get("hooked") and tid not in live:
                row["hooked"] = False
        chosen = selected == ("codex", tid)
        if (chosen or status != "idle" or pending.get(tid) or approvals[tid] or questions[tid]
                or tid in live or clock - row["updated"] < 21600):
            if (chosen or not cached or cached[0] != row["updated"] or time.monotonic() >= cached[2]
                    or status == "running" or (tid in live and not cached[1].get("hooked") and row["status"] == "external")):
                candidates.append((not chosen, row, state))
        if state and state.active:
            row["status"] = "running"
    board.tips = {k: v for k, v in board.tips.items() if k in keep}

    async def probe(row, state):
        tid = row["id"]
        try:
            page = await service.rpc.call("thread/turns/list", {
                "threadId": tid, "itemsView": "notLoaded", "limit": 1, "sortDirection": "desc",
            }, timeout=2)
            turn = (page.get("data") or [{}])[0]
            activity = turn_activity(page)
            active = state and state.active
            status = "running" if active else "external" if activity.busy else (
                "paused" if state and state.paused and state.paused == turn.get("id") else
                "error" if turn.get("status") == "failed" else "idle" if activity.stamp or not turn else "unknown")
            hooked = bool(activity.busy and live.get(tid) and live[tid] == turn.get("id"))
            details = dict(status=status, hooked=hooked, started=_stamp(turn.get("startedAt")) if activity.busy else 0)
            if status in ("running", "external", "paused") or selected == ("codex", tid):
                with suppress(TransportError):
                    details["queued"] = len(await service.queue(tid))
            row.update(details)
            board.tips[tid] = (row["updated"], details, time.monotonic() + (4 if activity.busy else 28))
        except (TransportError, ValueError, TypeError, KeyError):
            if not (state and state.active):
                row.update(status="unknown", hooked=False)

    # A small window keeps phone writes responsive even with a large history.
    candidates.sort(key=lambda x: (x[0], -x[1]["updated"]))
    with suppress(TimeoutError):
        async with asyncio.timeout(2.3):
            for start in range(0, min(len(candidates), 24), 3):
                await asyncio.gather(*(probe(row, state) for _, row, state in candidates[start:start + 3]))
    if selected[0] == "codex" and selected[1] in keep:
        target = next(row for row in rows if row["id"] == selected[1])
        with suppress(TransportError, ValueError, KeyError, TypeError):
            page = await service.rpc.call("thread/items/list", {
                "threadId": selected[1], "sortDirection": "desc", "limit": 18,
                "deferImages": True, "deferOutput": {"commandExecution": True, "mcpToolCall": True},
            }, timeout=1.8)
            for entry in page.get("data", []):
                item = entry.get("item") or {}
                if item.get("type") not in ("userMessage", "agentMessage"):
                    continue
                public = project_item(item)
                if public and public.get("text"):
                    target.update(who="用户消息" if public["role"] == "user" else "上次回复",
                                  preview=_label(public["text"], 460))
                    break
    return [_source("codex", "Codex", "ok", "本机项目与无项目会话")], rows


class Board:
    def __init__(self):
        self.agy_stamp = None
        self.agy_index = []
        self.healthy_until = 0.0
        self.bridge = {}
        self.tips: dict[str, tuple] = {}
        self.checked = {}

    async def _agy(self, selected):
        path = get_data_dir() / "sessions.json"
        info = path.stat()
        key = (path, info.st_mtime_ns, info.st_size, info.st_ino, int(time.monotonic() / 90))
        if key != self.agy_stamp:
            self.agy_index = await asyncio.to_thread(_agy_read, path)
            self.agy_stamp = key
        if time.monotonic() >= self.healthy_until:
            self.bridge = {}
            with suppress(OSError, TimeoutError, ValueError, RuntimeError):
                async with asyncio.timeout(2.5):
                    self.bridge = await bridge_client.get_status()
            self.healthy_until = time.monotonic() + 15
        if self.bridge.get("sidecar_running") and self.bridge.get("agentapi_available"):
            status, note = "ok", "桌面桥接在线"
        elif self.bridge.get("sidecar_running"):
            status, note = "warning", "桥接已启动，等待 Antigravity 的会话接口"
        elif self.bridge.get("plugin_installed") is False:
            status, note = "offline", "未找到桌面桥接插件，以下为本机缓存"
        else:
            status, note = "offline", "桌面桥接未连接，以下为本机缓存"
        approvals = Counter(a["conversation_id"] for a in approval_manager.list_pending() if a.get("conversation_id"))
        rows = []
        for raw, conversation, preview in self.agy_index:
            row = dict(raw)
            tid = row["id"]
            if live_coordinator.is_paused(tid):
                row["status"] = "paused"
            elif row["status"] == "running" and time.time() - row["updated"] >= SILENCE_SECONDS:
                row["status"] = "unknown"
            elif row["status"] not in ("running", "paused", "idle", "error"):
                row["status"] = "idle"
            row.update(queued=len(live_coordinator.get_queue(tid)), approvals=approvals[conversation])
            if selected == ("agy", tid):
                row.update(preview)
            rows.append(row)
        return [_source("agy", "Antigravity", status, note)], rows

    async def read(self, data: dict[str, Any], service, enabled: bool):
        selected = data.get("source", ""), data.get("id", "")
        if any(not isinstance(v, str) or len(v) > 128 for v in selected):
            raise ValueError("invalid selection")
        if data.get("refresh") is True:
            self.healthy_until = 0
            self.checked.clear()
            self.tips.clear()
            self.agy_stamp = None
            if enabled:
                service.catalog.invalidate()

        async def codex():
            if not enabled:
                return [_source("codex", "Codex", "disabled", "已在网关设置中停用")], []
            return await _inspect_codex(service, self, selected)

        async def safe(key, name, work):
            try:
                async with asyncio.timeout(7):
                    return await work
            except Exception:
                # One offline provider must not hide tasks from the others.
                return [_source(key, name, "error", "暂时无法读取，请检查本机连接后刷新")], []

        results = await asyncio.gather(
            safe("agy", "Antigravity", self._agy(selected)),
            safe("codex", "Codex", codex()),
            safe("custom", "自定义 Agent", asyncio.to_thread(_custom, selected)),
        )
        sources = [s for group, _ in results for s in group]
        rows = [r for _, batch in results for r in batch]
        rows.sort(key=lambda r: (-r["updated"], r["source"], r["id"]))
        return {"sources": sources, "rows": rows, "stamp": int(time.time())}
