"""Phone commands and shared history. Only phone-owned turns can be interrupted."""
from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import HTTPException

from app.config import SettingsModel, load_settings
from app.codex import catalog, outputs, phone_files, phone_images, pictures, relay
from app.codex.activity import Activity, inspect_activity, turn_activity
from app.codex.approvals import Approvals
from app.codex.media import MediaRegistry
from app.codex.projection import input_text, project_turns, project_usage, with_deliveries
from app.codex.questions import REQUEST, InputRequests, async_prompts, display_reply
from app.codex.transport import CodexTransport, TransportError


# Retry only a refused acquisition, never turn/start or a submitted message.
_HANDOFF_DELAYS = (1, 2, 4, 8, 15, 15, 15, 15, 15, 15, 15)


@dataclass
class State:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    seq: int = 0
    owned: bool = False
    active: str = ""
    paused: str = ""
    failed: bool = False
    fresh: bool = False
    external: bool = False
    unverified: bool = False
    blocked: bool = False
    usage: dict | None = None
    live: dict[str, str] = field(default_factory=dict)
    completed: str = ""
    writer_until: float = 0
    shared_turn: str = ""
    draft_since: float = field(default_factory=time.monotonic)
    starting: asyncio.Event | None = None
    fingerprint: tuple | None = None

    def status(self, raw: dict) -> str:
        if self.paused and not self.external and (not self.active or self.active == self.paused):
            return "paused"
        if self.active:
            return "running"
        if self.external or (raw.get("status") or {}).get("type") == "active":
            return "external"
        if self.failed or (raw.get("status") or {}).get("type") == "systemError":
            return "error"
        return "idle"

    @property
    def held(self):
        # A writer can stay attached after completing a turn. This is only
        # a hint for showing the explicit desktop options, never a send lock.
        return not self.active and not self.external and self.writer_until > time.monotonic()

    def begin(self, turn_id: str):
        if turn_id == self.completed or turn_id == self.paused:
            return
        self.active = turn_id
        self.shared_turn = ""
        self.writer_until = 0
        self.paused = ""
        self.fresh = self.external = self.unverified = self.failed = False


def using_rpc(method):
    """Keep idle recycling out of the middle of a request without serializing RPCs."""
    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        async with self.lifecycle:
            self.users += 1
        try:
            return await method(self, *args, **kwargs)
        finally:
            self.users -= 1
            self.last_used = time.monotonic()
            if not self.idle_job and not self.closed:
                self.idle_job = asyncio.create_task(self._idle())
    return wrapped


class Service:
    def __init__(self, settings: SettingsModel):
        self.mode = settings.codex_transport
        self.follow_desktop = self.mode == "direct" and settings.codex_follow_desktop
        self.shared = self.mode in ("proxy", "direct")
        self.rpc = CodexTransport(self.event, executable=settings.codex_path, mode=self.mode)
        self.catalog = catalog.Catalog(self.rpc)
        self.media = MediaRegistry()
        self.downloads = outputs.Downloads()
        self.upload_slots = asyncio.Semaphore(2)
        self.image_slots = asyncio.Semaphore(2)
        self.approvals = Approvals(self.publish)
        self.questions = InputRequests(self.publish)
        self.answered = OrderedDict()
        self.states: dict[str, State] = {}
        self.peers = set()
        self.sent = OrderedDict()
        self.jobs = set()
        self.queue_supported = True
        self.lifecycle = asyncio.Lock()
        self.users = 0
        self.last_used = time.monotonic()
        self.idle_job = None
        self.closed = False

    async def _idle(self):
        try:
            while self.rpc.running:
                await asyncio.sleep(30)
                async with self.lifecycle:
                    if (not self.users and time.monotonic() - self.last_used >= 60
                            and not any(s.owned for s in self.states.values())):
                        await self.rpc.close()
                        self.catalog.invalidate()
                        break
        finally:
            self.idle_job = None

    async def close(self):
        self.closed = True
        if self.idle_job:
            self.jobs.add(self.idle_job)
        for job in list(self.jobs):
            job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        await self.approvals.clear()
        await self.questions.clear()
        await self.rpc.close()

    async def publish(self, message: dict):
        for peer in list(self.peers):
            peer.push(message)

    def changed(self, tid, *, listing=False):
        state = self.states[tid]
        state.seq += 1
        if listing:
            self.catalog.invalidate()
        for peer in list(self.peers):
            if peer.tid == tid:
                peer.dirty.set()
            if listing:
                peer.push({"type": "changed", "thread_id": tid})

    async def event(self, method: str, params: dict, request_id=None):
        tid = params.get("threadId") or params.get("conversationId")
        state = self.states.get(tid)
        if self.shared and state and state.starting:
            # A daemon can deliver notifications before its start reply. Bind
            # only the returned turn ID, never another client's in-flight turn.
            await state.starting.wait()
        if method == "transport/disconnected":
            await self.approvals.clear()
            await self.questions.clear()
            self.catalog.invalidate()
            self.catalog.drafts.clear()
            self.catalog.threads.clear()
            for key, old in self.states.items():
                old.shared_turn = ""
                if old.owned:
                    old.owned = False
                    old.active = ""
                    old.live.clear()
                    self.changed(key, listing=True)
            await self.publish({"type": "error", "message": "Codex 已断开，请核对会话状态，消息不会自动重发。"})
            return
        if method == "serverRequest/resolved":
            if type(params.get("requestId")) in (int, str):
                await self.approvals.resolved(params["requestId"])
                await self.questions.clear(rpc_id=params["requestId"])
            return
        if request_id is not None:
            settings = load_settings()
            permitted = state and state.owned and self.peers and not state.paused
            if self.shared and not (state and state.active and params.get("turnId") == state.active):
                return None
            if method == REQUEST:
                # This response is a user answer, never an action grant. Allow
                # reconnection while waiting but only bind our own active turn.
                if (not state or not state.owned or not state.active or state.paused
                        or params.get("turnId") != state.active or not settings.codex_enabled):
                    return {"answers": {}}
                return await self.questions.request(params, request_id)
            return await self.approvals.request(
                method, params, request_id,
                policy=settings.approval_policy if permitted else "desktop_only",
                timeout=settings.approval_timeout_seconds,
            )
        if state and self.mode == "direct" and not state.active and method in (
                "thread/status/changed", "turn/started", "turn/completed", "item/started",
                "item/completed", "thread/queue/changed"):
            # Wake the watched phone without claiming a Desktop turn or approval.
            self.changed(tid, listing=method in ("turn/started", "turn/completed"))
            return
        if not state or not state.owned:
            return
        self.approvals.observe(method, params)
        turn = params.get("turn") or {}
        turn_id = turn.get("id") or params.get("turnId")
        if self.shared and turn_id and turn_id != state.active:
            # A daemon can be shared. Do not treat every observed turn as ours.
            if method in {"turn/started", "turn/completed"}:
                state.external = method == "turn/started"
                state.shared_turn = ""
                self.changed(tid, listing=True)
            return
        if method == "turn/started" and turn_id:
            if turn_id in (state.paused, state.completed):
                return
            state.begin(turn_id)
        elif method == "turn/completed" and turn_id:
            if state.active and turn_id != state.active:
                return
            state.active = ""
            state.completed = turn_id
            state.failed = turn.get("status") == "failed"
            state.live.clear()
            await self.approvals.clear(tid)
            await self.questions.clear(tid)
            self._schedule_release(tid, state, turn_id)
        elif method == "thread/tokenUsage/updated":
            state.usage = project_usage(params.get("tokenUsage"))
        elif method == "item/agentMessage/delta":
            if state.paused or not state.active or turn_id != state.active:
                return
            key, delta = params["itemId"], params["delta"]
            state.live[key] = state.live.get(key, "") + delta
            state.seq += 1
            for peer in list(self.peers):
                if peer.tid == tid:
                    peer.push({"type": "delta", "thread_id": tid, "item_id": key,
                               "text": delta, "sync_seq": state.seq})
            return
        elif method == "item/completed":
            state.live.pop((params.get("item") or {}).get("id"), None)
        elif method not in {"thread/queue/changed", "thread/status/changed", "item/started",
                           "thread/name/updated", "thread/settings/updated", "thread/project/updated"}:
            return
        self.changed(tid, listing=method in {"turn/started", "turn/completed", "thread/name/updated",
                                            "thread/project/updated"})

    def _schedule_release(self, tid, state, turn_id, delay=None):
        job = asyncio.create_task(self._release(tid, state, turn_id, delay))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def _release(self, tid, state, turn_id, delay=None):
        # Unsubscribing alone can retain Codex's native writer lock. Once every
        # local turn has settled, close only our own stdio child. Never stop a daemon.
        await asyncio.sleep(delay if delay is not None else (2 if turn_id else 120))
        while state.owned and not state.active and state.completed == turn_id and self.rpc.running:
            async with self.lifecycle:
                if not self.users and not self.approvals.list() and not self.questions.list():
                    if self.shared:
                        try:
                            await self.rpc.call("thread/unsubscribe", {"threadId": tid})
                        except TransportError:
                            return
                        state.owned = False
                        self.changed(tid)
                        return
                    if any(s.active or (s.owned and s.fresh and time.monotonic() - s.draft_since < 120)
                           for s in self.states.values()):
                        return
                    await self.rpc.close()
                    for draft in self.catalog.drafts:
                        self.catalog.threads.pop(draft, None)
                    self.catalog.drafts.clear()
                    self.catalog.invalidate()
                    for key, current in self.states.items():
                        if current.owned:
                            current.owned = False
                            self.changed(key)
                    return
            await asyncio.sleep(.4)

    @using_rpc
    async def info(self):
        await self.catalog.refresh(models=True)
        return {"source": self.rpc.source, "version": self.rpc.version, "mode": self.mode,
                "follow_desktop": self.follow_desktop,
                "queue_supported": self.rpc.experimental and self.queue_supported,
                "projects": list(self.catalog.projects.values()), "models": self.catalog.models,
                "visible_threads": list(self.catalog.threads), "image_input": True,
                "file_input": phone_files.LIMITS}

    @using_rpc
    async def check_file_target(self, tid: str):
        await self.catalog.raw_thread(tid)

    @using_rpc
    async def picture(self, tid, handle, *, preview=True):
        # Never take filesystem paths or native image coordinates from the client.
        async with self.image_slots:
            try:
                value = await asyncio.to_thread(self.media.read, tid, handle)
                await self.catalog.refresh()
                if tid not in self.catalog.threads:
                    raise PermissionError()
                mime = ""
                if not isinstance(value, bytes):
                    ref = value
                    reply = await self.rpc.call("thread/images/read", {
                        "threadId": tid, "itemId": ref.item_id, "turnId": ref.turn_id,
                        "index": ref.index, "sourceKey": ref.source_key,
                    }, timeout=18)
                    value, mime = await asyncio.to_thread(
                        pictures.unpack, reply.get("result" if ref.generated else "url"), raw=ref.generated)
                return await asyncio.to_thread(pictures.inspect, value, mime, preview=preview)
            except (TransportError, OSError, ValueError, KeyError, RuntimeError) as exc:
                raise HTTPException(404, "原图已失效或暂不可用，请刷新会话。") from exc

    @using_rpc
    async def prepare_output(self, tid: str, turn_id: str, handle: str, device: str, *, android: bool):
        # A cached card can outlive the gateway. Reconstruct its original turn
        # using the signed-in desktop catalog, never accept a path from a phone.
        self.catalog.invalidate()
        thread = await self.catalog.raw_thread(tid)
        turn = {"id": turn_id}
        try:
            await self._hydrate(tid, turn)
        except TransportError as exc:
            if exc.code not in (-32602, -32601, -32600):
                raise
            recent = await self.rpc.call("thread/turns/list", {
                "threadId": tid, "limit": 6, "itemsView": "full", "sortDirection": "desc",
            })
            turn = next((t for t in recent["data"] if t.get("id") == turn_id), {})
        cards = await asyncio.to_thread(outputs.project, thread, [turn], project_turns([turn]))
        if handle not in cards:
            raise HTTPException(404, outputs.MISSING)
        return self.downloads.issue(device, cards[handle], android=android)

    @using_rpc
    async def download_output(self, tid: str, ticket: str, device: str):
        try:
            output, headers_only = self.downloads.take(ticket, tid, device)
            if not headers_only:
                self.catalog.invalidate()
            thread = await self.catalog.raw_thread(tid)
            stream = None if headers_only else await asyncio.to_thread(output.open, thread)
            return output, stream
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(404, outputs.MISSING) from exc

    @using_rpc
    async def open(self, tid: str):
        await self.catalog.raw_thread(tid)
        await asyncio.to_thread(open_desktop, tid)

    @using_rpc
    async def listing(self, q="", project_id="", cursor=""):
        await self.catalog.refresh()
        keyword = q.strip().casefold()
        rows = []
        for raw in self.catalog.threads.values():
            state = self.states.get(raw["id"]) or State()
            row = self.catalog.summary(raw, state.status(raw), state.seq)
            if project_id and (row["project_id"] or "-") != project_id:
                continue
            if keyword and keyword not in (row["title"] + " " + row["project_name"]).casefold():
                continue
            rows.append(row)
        start = 0
        if cursor:
            start = next((i + 1 for i, r in enumerate(rows) if r["id"] == cursor), 0)
        page = rows[start:start + 50]
        return {"data": page, "next_cursor": page[-1]["id"] if start + len(page) < len(rows) else None}

    async def _persisted_activity(self, tid: str) -> Activity:
        # This independent check uses the catalog-verified ID only. Codex may
        # compress an old rollout to .jsonl.zst or rotate it between reads.
        params = {"threadId": tid, "limit": 1, "sortDirection": "desc"}
        for view in ("notLoaded", "summary"):
            try:
                page = await self.rpc.call("thread/turns/list", {**params, "itemsView": view})
                return turn_activity(page)
            except TransportError as exc:
                if exc.code != -32602:
                    raise
        return Activity()

    def _relay_turn(self, bridge, turn, state):
        # Existing hook receipts remain visible, but a direct client must never
        # deliver a failed native send a second time through a plugin.
        return "" if self.mode == "direct" else relay.available(bridge, turn, state)

    async def _shared_turn(self, tid, raw):
        # Only a shared app-server can address a turn owned by a different
        # client. Never infer steerability from another process's history.
        status = raw.get("status") or {}
        if (not self.shared or status.get("type") != "active"
                or raw.get("canAcceptDirectInput") is not True or status.get("activeFlags")):
            return ""
        try:
            page = await self.rpc.call("thread/turns/list", {
                "threadId": tid, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
            })
        except TransportError as exc:
            if exc.code in (-32601, -32602, -32600):
                return ""
            raise
        last = (page.get("data") or [{}])[0]
        turn_id = last.get("id")
        if (last.get("status") == "inProgress" and last.get("completedAt") is None
                and isinstance(turn_id, str) and 0 < len(turn_id) <= 128):
            return turn_id
        return ""

    async def _read(self, tid):
        raw = await self.catalog.raw_thread(tid)
        state = self.states.setdefault(tid, State())
        activity = await asyncio.to_thread(inspect_activity, raw)
        if not state.owned or (self.shared and not state.active):
            status = (raw.get("status") or {}).get("type")
            if status == "notLoaded" and (not activity.stamp or activity.inferred):
                tip = await self._persisted_activity(tid)
                # Keep a local change stamp for live updates. Recent file mtime
                # alone must not turn an ended session into a six-hour queue.
                activity = Activity(tip.busy, f"{activity.stamp}/{tip.stamp}" if tip.stamp else "",
                                    activity.usage)
            shared = await self._shared_turn(tid, raw)
            if not state.active:
                state.unverified = status == "notLoaded" and not activity.stamp
                state.external = state.unverified or status == "active" or (
                    activity.busy and not (self.mode == "direct" and status == "idle"))
                state.shared_turn = shared
                if state.external:
                    state.writer_until = 0
            if activity.usage:
                state.usage = project_usage(activity.usage)
        return raw, state, activity

    async def queue(self, tid):
        if not self.queue_supported or not self.rpc.experimental:
            return []
        try:
            return await self.catalog._pages("thread/queue/list", threadId=tid)
        except TransportError as exc:
            if exc.code not in (-32601, -32602):
                raise
            self.queue_supported = False
            return []

    @using_rpc
    async def snapshot(self, tid: str, cursor: str = "", previous=None, *, questions_only=False):
        raw, state, activity = await self._read(tid)
        # Desktop queue changes don't update thread timestamps or the rollout.
        queue = [] if state.fresh else await self.queue(tid)
        bridge = None if cursor or state.fresh else await asyncio.to_thread(relay.snapshot, tid)
        queued = tuple((q["id"], hashlib.sha256(input_text(q["input"]).encode()).digest()) for q in queue)
        fingerprint = (raw.get("updatedAt"), activity.stamp, state.status(raw), state.unverified,
                       state.held, state.active, state.shared_turn, relay.stamp(bridge),
                       raw.get("name"), queued)
        if not cursor and state.fingerprint != fingerprint:
            state.fingerprint = fingerprint
            state.seq += 1
        mark = (state.seq, fingerprint)
        if mark == previous:
            return None, mark
        if state.fresh:
            history = {}
        else:
            # A single active thread may have thousands of tool events. Only hydrate
            # the latest page, and only when its activity or metadata changed.
            history = await self._history({
                "threadId": tid, "limit": 1 if questions_only else 6, "itemsView": "full",
                "sortDirection": "desc", "cursor": cursor or None,
            })
        turns = list(reversed(history.get("data", [])))
        if cursor and turns:
            bridge = await asyncio.to_thread(relay.snapshot, tid, [t["id"] for t in turns])
        relay_turn = self._relay_turn(bridge, turns[-1] if turns else None, state)
        prompts = [] if cursor or not turns else self._prompts(tid, turns[-1], queue, state, bridge)
        questions = [p.public for p in prompts]
        if questions_only:
            return {"thread_id": tid, "questions": questions}, mark
        if not cursor and not state.owned and turns and (state.failed or state.paused):
            last = turns[-1]
            if last["id"] not in (state.completed, state.paused) and last.get("status") == "completed":
                # A desktop turn can start and finish between two polls.
                state.failed = False
                state.paused = ""
                self.changed(tid, listing=True)
                mark = (state.seq, fingerprint)
        items = project_turns(turns)
        if not cursor:
            current = {item["id"]: item for item in items}
            for key, text in state.live.items():
                if key not in current:
                    items.append(dict(id=key, text=text, label="Codex", role="assistant", status="inProgress"))
                elif current[key]["role"] == "assistant" and len(current[key]["text"]) < len(text):
                    current[key].update(text=text, status="inProgress")
        items = await asyncio.to_thread(self.media.present, raw, turns, items)
        await asyncio.to_thread(outputs.project, raw, turns, items)
        receipts = relay.public(bridge, relay_turn)
        if receipts and receipts["items"]:
            receipts = await asyncio.to_thread(phone_images.present, tid, receipts, self.media)
            for receipt in receipts["items"]:
                phone_files.present(tid, receipt)
        for item in items:
            if item.get("role") == "user":
                phone_files.present(tid, item)
        items = with_deliveries(turns, items, receipts)
        # A queue read can race its consumption while history is hydrating.
        # Match by native client ID, never by text (two identical sends are valid).
        clients = {r["id"]: r["clientId"] for t in turns for r in t.get("items", [])
                   if r.get("type") == "userMessage" and r.get("clientId")}
        accepted = set(clients.values())
        for item in items:
            mid = clients.get(item["id"])
            result = self.sent.get((tid, mid, "")) if mid else None
            if result and result[0] in ("queue", "handoff"):
                item["delivery"] = "queue"
                item["sent_at"] = result[1]
        pending = []
        for q in queue:
            mid = q.get("clientUserMessageId")
            if mid and mid in accepted:
                continue
            entry = {"id": q["id"], "text": display_reply(input_text(q["input"]))}
            result = self.sent.get((tid, mid, ""))
            if result:
                entry["sent_at"] = result[1]
                if result[0] == "handoff":
                    entry["handoff"] = True
                    entry["request_id"] = mid
            if any(x.get("type") in ("image", "localImage") for x in q["input"]):
                entry["has_images"] = True
                entry["text"] = "［图片］" + entry["text"]
            pending.append(entry)
        for entry in pending:
            phone_files.present(tid, entry)
        result = {
            "thread": self.catalog.summary(raw, state.status(raw), mark[0]), "items": items,
            "next_cursor": history.get("nextCursor"), "telemetry": state.usage,
            "unverified": state.unverified,
            "writer_held": state.held,
            "last_turn_id": turns[-1]["id"] if turns else None,
            "steer_turn_id": state.active or state.shared_turn or None,
            "relay": receipts,
            "questions": questions,
            "queue": pending,
        }
        return result, mark

    async def _history(self, params):
        # On 0.179, turns/list with itemsView=full still embeds every image
        # even with deferImages set. Keep native page cursors and fetch each
        # turn's compact items instead. Never forward deferred tool results.
        if self.rpc.experimental:
            try:
                page = await self.rpc.call("thread/turns/list", {**params, "itemsView": "notLoaded"})
                turns = page.get("data") or []
                for i in range(0, len(turns), 2):
                    await asyncio.gather(*(self._hydrate(params["threadId"], t) for t in turns[i:i + 2]))
                return page
            except TransportError as exc:
                if exc.code not in (-32602, -32601, -32600):
                    raise
        return await self.rpc.call("thread/turns/list", params)

    async def _hydrate(self, tid, turn):
        if turn.get("items"):
            return
        items = []
        cursor = None
        seen = set()
        while True:
            data = await self.rpc.call("thread/items/list", {
                "threadId": tid, "turnId": turn["id"], "limit": 200, "cursor": cursor,
                "sortDirection": "asc", "deferImages": True,
                "deferOutput": {"commandExecution": True, "mcpToolCall": True},
            })
            for entry in data["data"]:
                if entry.get("turnId") != turn["id"]:
                    raise TransportError("无法核对会话中的消息。", -32602)
                item = entry["item"]
                for field in ("startedAtMs", "completedAtMs"):
                    if not item.get(field) and entry.get(field):
                        item[field] = entry[field]
                items.append(item)
            cursor = data.get("nextCursor")
            if not cursor:
                break
            if cursor in seen:
                raise TransportError("Codex 返回重复的消息分页标记。")
            seen.add(cursor)
        turn["items"] = items

    def _prompts(self, tid, turn, queue, state, bridge=None):
        texts = [input_text(q["input"]) for q in queue]
        if bridge:
            texts.extend(m["_body"] for m in bridge["items"] if m["turn_id"] == turn.get("id")
                         and m["state"] in ("taken", "passed", "pending", "uncertain"))
        direct = state.shared_turn or self._relay_turn(bridge, turn, state)
        needs_queue = state.held or (state.external and direct != turn.get("id"))
        prompts = async_prompts(tid, turn, texts, needs_queue)
        # Hide an acknowledged reply while a writer is persisting it. Queued
        # answers disappear by ID in the queue and can be cancelled/re-answered.
        return [p for p in prompts if self.answered.get(p.public["id"], 0) < time.monotonic()]

    @using_rpc
    async def background_questions(self, selected: str, checked: dict) -> list[dict]:
        """Watch a few recently changing main threads without sending other histories."""
        await self.catalog.refresh()
        # Restrict discovery to the existing account/project visibility filter.
        # Defer large tool output and inspect the latest turn only on a hit.
        now = time.time()
        recent = []
        for tid, row in self.catalog.threads.items():
            if tid == selected or tid in self.catalog.drafts:
                continue
            state = self.states.get(tid)
            updated = row.get("updatedAt") or 0
            if now - updated < 120 or (state and state.active) or checked.get(tid, (None, False))[1]:
                recent.append((updated, tid, state.seq if state else 0))
        results = []
        limited = sorted(recent, reverse=True)[:4]
        for old in set(checked) - {tid for _, tid, _ in limited}:
            checked.pop(old)
        for updated, tid, seq in limited:
            previous, pending = checked.get(tid, (None, False))
            stamp = (updated, seq)
            if previous == stamp and not pending:
                continue
            try:
                if not pending:
                    page = await self.rpc.call("thread/items/list", {
                        "threadId": tid, "limit": 24, "sortDirection": "desc", "deferImages": True,
                        "deferOutput": {"commandExecution": True, "mcpToolCall": True},
                    })
                    if not any((r.get("item") or {}).get("questions") for r in page.get("data", [])):
                        checked[tid] = (stamp, False)
                        continue
                snapshot, _ = await self.snapshot(tid, questions_only=True)
                prompts = snapshot["questions"]
                checked[tid] = (stamp, bool(prompts))
                row = self.catalog.threads.get(tid)
                if row and prompts:
                    summary = self.catalog.summary(row, "idle", 0)
                    label = f"{summary['project_name']} · {summary['title']}"
                    results.extend({**p, "thread_title": label} for p in prompts)
            except (HTTPException, TransportError) as exc:
                if isinstance(exc, TransportError) and exc.code in (-32601, -32602):
                    checked[tid] = (stamp, False)
        return results

    @staticmethod
    def _policy():
        return {"sandbox": load_settings().codex_sandbox, "approvalPolicy": "on-request",
                "approvalsReviewer": "user"}

    @staticmethod
    def _check_policy(reply, policy):
        allowed = {"readOnly"}
        if policy["sandbox"] == "workspace-write":
            allowed.add("workspaceWrite")
        if ((reply.get("sandbox") or {}).get("type") not in allowed
                or reply.get("approvalPolicy") not in ("on-request", "untrusted")
                or reply.get("approvalsReviewer") != "user"):
            raise HTTPException(409, "Codex 未确认所需沙箱或人工审批设置，未发送消息。请检查电脑端配置。")

    @using_rpc
    async def create(self, project_id: str, model: str):
        await self.catalog.refresh(models=True)
        self.catalog.validate(model)
        params = {} if self.follow_desktop else self._policy()
        if project_id:
            project = self.catalog.projects.get(project_id)
            if not project or not Path(project["cwd"]).is_dir():
                raise HTTPException(422, "该项目不可用，请在电脑上检查项目目录。")
            params["cwd"] = project["cwd"]
            if project_id in self.catalog.native:
                params["projectId"] = project_id
        else:
            folder = catalog.standalone_root() / ("pocket-" + uuid4().hex[:12])
            try:
                folder.mkdir(parents=True)
            except OSError:
                raise HTTPException(409, "无法创建无项目工作目录。") from None
            params["cwd"] = str(folder)
        if model:
            params["model"] = model
        if self.rpc.experimental:
            params.update(historyMode="paginated", allowProviderModelFallback=False)
        result = await self.rpc.call("thread/start", params)
        raw = result["thread"]
        tid = raw["id"]
        state = self.states[tid] = State(owned=True)
        try:
            if not self.follow_desktop:
                self._check_policy(result, params)
        except HTTPException:
            state.blocked = True
            self._schedule_release(tid, state, "", delay=1)
            raise
        state.fresh = True
        self.catalog.remember(raw)
        self.catalog.drafts[tid] = self.catalog.threads[tid]
        self._schedule_release(tid, state, "")
        self.changed(tid, listing=True)
        return self.catalog.summary(raw, state.status(raw), state.seq)

    async def _resume(self, tid, state):
        if state.owned:
            self._guard(state)
            return
        state.blocked = False
        await self._read(tid)
        self._guard(state)
        policy = {} if self.follow_desktop else self._policy()
        try:
            resumed = await self.rpc.call("thread/resume", {
                "threadId": tid, "excludeTurns": True, **policy,
            })
        except TransportError as exc:
            if exc.code == "active_writer":
                state.writer_until = time.monotonic() + 15
                self.changed(tid, listing=True)
            raise
        thread = resumed["thread"]
        if thread["id"] == tid:
            state.owned = True
            # Recover even if the following turn/start is rejected before it
            # can generate a completion notification.
            self._schedule_release(tid, state, state.completed, delay=5)
            try:
                if not self.follow_desktop:
                    self._check_policy(resumed, policy)
            except HTTPException:
                state.blocked = True
                raise
        if (thread["id"] != tid or thread.get("canAcceptDirectInput") is False
                or (thread.get("status") or {}).get("type") == "active"):
            state.external = True
            raise HTTPException(409, "该会话当前不能接收输入，请在桌面端查看。")
        state.writer_until = 0

    @staticmethod
    def _guard(state):
        if state.blocked:
            raise HTTPException(409, "本机权限与网关要求不一致，已阻止发送。")
        if state.unverified:
            raise HTTPException(409, "尚未取得回合结束记录，草稿已保留。可刷新或手动排队。")
        if state.external:
            raise HTTPException(409, "桌面端可能正在运行，请等结束后再接续，或使用电脑遥控。")

    async def _start(self, state, method, params):
        state.starting = asyncio.Event()
        try:
            response = await self.rpc.call(method, params)
            state.begin(response["turn"]["id"])
        finally:
            state.starting.set()
            state.starting = None

    async def _verify_question(self, tid, state, uid, answers, mode):
        await self._read(tid)
        if mode == "queue" and not (state.external or state.held):
            raise HTTPException(409, "电脑端状态已变化，请刷新问题后再回复。")
        queue = await self.queue(tid)
        history = await self._history({
            "threadId": tid, "limit": 1, "itemsView": "full", "sortDirection": "desc",
        })
        turns = history.get("data") or []
        bridge = await asyncio.to_thread(relay.snapshot, tid)
        bound = self._relay_turn(bridge, turns[0] if turns else None, state)
        if mode != "queue" and not (state.shared_turn or bound):
            self._guard(state)
        prompts = self._prompts(tid, turns[0], queue, state, bridge) if turns else []
        prompt = next((p for p in prompts if p.public["id"] == uid), None)
        running = state.active or state.shared_turn
        if not prompt or state.paused or (running and running != prompt.turn):
            raise HTTPException(409, "这个问题已处理或会话已更新，请查看最新消息。")
        return prompt.reply_text(answers), bound

    @using_rpc
    async def answer(self, tid, uid, *, answers, delivery, request_id):
        if uid.startswith("t-"):
            state = self.states.get(tid)
            if not state or not state.owned or state.paused or not state.active or delivery != "reply":
                raise HTTPException(409, "这个问题已过期或已处理。")
            await self.questions.respond(tid, uid, state.active, answers)
            return
        await self._submit(tid, text="", mode=delivery, model="", effort="", request_id=request_id,
                           question_id=uid, answers=answers)

    @using_rpc
    async def send(self, tid, *, text, mode, model, effort, request_id, expected_turn_id="", images=None,
                   uploads: list[phone_files.Upload] | None = None):
        if not text.strip() and not images and not uploads:
            raise HTTPException(422, "请输入消息。")
        if uploads:
            self.catalog.invalidate()
            if not self.follow_desktop and mode in ("auto", "relay", "steer") and not expected_turn_id:
                raise HTTPException(409, "无法核对附件接收回合，请刷新会话后重试。")
        photos = []
        if images:
            if mode not in ("auto", "send", "steer", "relay"):
                raise HTTPException(422, "带图消息仅支持直接发送和本轮追加。")
            try:
                async with self.image_slots:
                    photos = await asyncio.to_thread(pictures.uploads, images)
            except ValueError:
                raise HTTPException(422, "仅支持最多 4 张 PNG、JPEG 或 WebP 图片，总计不超过 8 MB。") from None
        return await self._submit(tid, text=text, mode=mode, model=model, effort=effort, request_id=request_id,
                                  expected_turn_id=expected_turn_id, photos=photos, uploads=uploads)

    async def _submit(self, tid, *, text, mode, model, effort, request_id, question_id="", answers=None,
                      expected_turn_id="", photos=None, uploads=None):
        await self.catalog.refresh(models=True)
        if tid not in self.catalog.threads:
            raise HTTPException(404, "找不到该会话，请刷新。")
        state = self.states.setdefault(tid, State())
        async with state.lock:
            key = (tid, request_id, question_id)
            if key in self.sent:
                return self.sent[key][0]
            if state.owned and state.blocked:
                raise HTTPException(409, "该会话尚未通过权限核验。")
            if question_id:
                text, bound = await self._verify_question(tid, state, question_id, answers, mode)
                if mode == "reply":
                    expected_turn_id = state.active or state.shared_turn or bound
                    mode = "steer" if state.active or state.shared_turn else "relay" if bound else "send"
            if uploads:
                text = await asyncio.to_thread(phone_files.stage, tid, request_id, text, uploads)
            submitted = int(time.time())
            try:
                if self.follow_desktop and not question_id and mode in ("auto", "send", "steer", "relay"):
                    delivery = await self._desktop_message(tid, state, text, model, effort, request_id, photos)
                else:
                    delivery = await self._deliver(tid, state, text, mode, model, effort, request_id, expected_turn_id, photos)
            except (HTTPException, TransportError) as exc:
                # A disconnected app-server may already have delivered the
                # reference. Keep uncertain uploads until normal expiration.
                if uploads and (isinstance(exc, HTTPException) or isinstance(exc.code, int)
                                or exc.code == "active_writer"):
                    await asyncio.to_thread(phone_files.remove, tid, request_id)
                raise
            self.sent[key] = (delivery, submitted)
            if question_id and mode not in ("queue", "relay"):
                self.answered[question_id] = time.monotonic() + 60
                if len(self.answered) > 512:
                    self.answered.popitem(last=False)
            if len(self.sent) > 512:
                self.sent.popitem(last=False)
            self.changed(tid, listing=True)
            return delivery

    async def _desktop_message(self, tid, state, text, model, effort, request_id, photos):
        """Address the thread, not the turn shown by a potentially stale phone.

        On the shared server turn/start submits one native user input. The
        server atomically joins the running turn or opens the next one. Never
        retry an ambiguous write or route it through the independent queue.
        """
        inputs = []
        if photos:
            inputs = await asyncio.to_thread(lambda: [{"type": "image", "url": p.url()} for p in photos])
        if text.strip():
            inputs.append({"type": "text", "text": text})
        params = {"threadId": tid, "input": inputs, "clientUserMessageId": request_id}
        raw = await self.catalog.raw_thread(tid)
        active = (raw.get("status") or {}).get("type") == "active"
        if not active and not state.owned:
            # Subscribe to events for an idle conversation. Omit every policy
            # override: existing sessions keep their settings, unloaded sessions
            # are restored by Desktop with its own defaults.
            result = await self.rpc.call("thread/resume", {"threadId": tid, "excludeTurns": True})
            raw = result["thread"]
            if raw.get("id") != tid:
                raise HTTPException(409, "桌面返回了另一段会话，消息未发出。")
            state.owned = True
            self._schedule_release(tid, state, state.completed, delay=5)
            active = (raw.get("status") or {}).get("type") == "active"
        if active:
            # An external turn remains Desktop's. Don't take over its approvals
            # or enable interruption just because a phone added a message.
            await self.rpc.call("turn/start", params)
            return "steer"
        self.catalog.validate(model, effort)
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort
        await self._start(state, "turn/start", params)
        state.fresh = False
        return "send"

    async def _latest(self, tid, expected):
        page = await self.rpc.call("thread/turns/list", {
            "threadId": tid, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
        })
        last = (page.get("data") or [{}])[0]
        if not expected or last.get("id") != expected or not turn_activity(page).stamp:
            raise HTTPException(409, "会话已更新，消息未发出。请核对最新一轮后再发。")
        return last

    async def _auto_mode(self, tid, state, expected):
        # A phone snapshot may lag the owner by a poll. Re-evaluate under the
        # per-thread send lock, but never retarget an old draft to a new turn.
        await self._read(tid)
        if state.blocked or state.unverified or (state.active and state.paused):
            raise HTTPException(409, "还无法确认本轮能接收消息，草稿已保留。请刷新后再试。")
        if state.active or state.shared_turn:
            if expected != (state.active or state.shared_turn):
                raise HTTPException(409, "当前回合已变化，未发送。")
            return "steer"
        last = await self._latest(tid, expected)
        if not state.external and last.get("completedAt"):
            return "send"
        if not state.external or last.get("completedAt"):
            raise HTTPException(409, "本轮状态刚发生变化，请核对后重试。")
        if self.mode == "direct":
            raise HTTPException(409, "当前桌面回合暂时不能追加，草稿已保留，未排队。")
        bridge = await asyncio.to_thread(relay.snapshot, tid)
        if self._relay_turn(bridge, last, state):
            return "relay"
        return "handoff"

    async def _handoff(self, tid, params, expected):
        if not self.rpc.experimental or not self.queue_supported:
            raise HTTPException(409, "当前桌面版不支持接收待发消息，草稿已保留。")
        # The native queue is shared with the Desktop process. It can consume
        # the request without giving up its writer, including when idle.
        receipt = await self.rpc.call("thread/queue/add", params)
        qid = (receipt.get("queuedSubmission") or {}).get("id")
        if qid:
            job = asyncio.create_task(self._follow_handoff(tid, qid, params["clientUserMessageId"], expected))
            self.jobs.add(job)
            job.add_done_callback(self.jobs.discard)
        return "handoff"

    async def _follow_handoff(self, tid, qid, mid, expected):
        # Cover a desktop window closing before its next queue poll. Only
        # start the original, still-pending head by ID. Never resubmit text.
        for delay in _HANDOFF_DELAYS:
            await asyncio.sleep(delay)
            if self.closed or not load_settings().codex_enabled:
                return
            try:
                if await self._collect_handoff(tid, qid, mid, expected):
                    return
            except (HTTPException, TransportError, OSError):
                # Never retry an uncertain write, even if queue/start failed.
                return

    @using_rpc
    async def _collect_handoff(self, tid, qid, mid, expected):
        state = self.states[tid]
        async with state.lock:
            await self._read(tid)
            if state.blocked or state.unverified or state.active or state.paused:
                return True
            queue = await self.queue(tid)
            slot = next((i for i, q in enumerate(queue)
                         if q.get("id") == qid and q.get("clientUserMessageId") == mid), None)
            if slot is None:
                self.changed(tid)
                return True
            if slot:
                # An earlier entry can be withdrawn. Never jump ahead of it.
                return False
            last = await self._latest(tid, expected)
            if state.external or not last.get("completedAt"):
                # A newly started desktop turn can register the hook a little
                # after its first history event. Promote only this auto send.
                if state.external and not last.get("completedAt") and all(
                        part["type"] == "text" for part in queue[0]["input"]):
                    bound = self._relay_turn(await asyncio.to_thread(relay.snapshot, tid), last, state)
                    if bound:
                        await self._promote(tid, queue[0], bound, via_hook=True)
                        self.changed(tid)
                        return True
                return False
            try:
                await self._resume(tid, state)
            except TransportError as error:
                if error.code == "active_writer":
                    return False
                raise
            await self._latest(tid, expected)
            queue = await self.queue(tid)
            if not queue or (queue[0].get("id"), queue[0].get("clientUserMessageId")) != (qid, mid):
                return True
            await self._start(state, "thread/queue/start", {"threadId": tid, "queuedSubmissionId": qid})
            self.changed(tid, listing=True)
            return True

    async def _deliver(self, tid, state, text, mode, model, effort, request_id, expected_turn_id, photos):
        automatic = mode == "auto"
        if automatic:
            if model or effort:
                raise HTTPException(422, "自动接续仅使用当前会话设置。")
            mode = await self._auto_mode(tid, state, expected_turn_id)
        inputs = []
        if photos and mode != "relay":
            inputs = await asyncio.to_thread(lambda: [{"type": "image", "url": p.url()} for p in photos])
        if text.strip():
            inputs.append({"type": "text", "text": text})
        params = {"threadId": tid, "input": inputs, "clientUserMessageId": request_id}
        if mode == "handoff":
            return await self._handoff(tid, params, expected_turn_id)
        if mode == "relay":
            # Check the actual peer's latest turn again just before delivery.
            # Never silently carry over to another turn or create a queue entry.
            await self._read(tid)
            page = await self.rpc.call("thread/turns/list", {
                "threadId": tid, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
            })
            bridge = await asyncio.to_thread(relay.snapshot, tid)
            bound = self._relay_turn(bridge, (page.get("data") or [None])[0], state)
            if not bound or expected_turn_id != bound:
                raise HTTPException(409, "本轮已变化或插件已离线，未发送。请核对后重试。")
            if photos:
                await asyncio.to_thread(phone_images.send, tid, bound, request_id, text, photos)
            else:
                await asyncio.to_thread(relay.send, tid, bound, request_id, text)
        elif mode == "send":
            if state.active:
                raise HTTPException(409, "会话正在运行，可追加或排队。")
            self.catalog.validate(model, effort)
            try:
                await self._resume(tid, state)
            except TransportError as error:
                # Only a definite rejection *before* turn/start is safe for
                # handoff. A timeout or ambiguous write must never be replayed.
                if self.mode == "direct" or not automatic or error.code != "active_writer":
                    raise
                last = await self._latest(tid, expected_turn_id)
                if not last.get("completedAt"):
                    raise HTTPException(409, "任务状态已变化，请核对后重试。") from None
                # A just-finished desktop turn often releases its lock a moment
                # later. Recheck the target before acquiring, then before writing.
                if self.mode == "stdio":
                    await asyncio.sleep(.35)
                    await self._latest(tid, expected_turn_id)
                    try:
                        await self._resume(tid, state)
                    except TransportError as retry:
                        if retry.code != "active_writer":
                            raise
                        last = await self._latest(tid, expected_turn_id)
                        if not last.get("completedAt"):
                            raise HTTPException(409, "桌面任务已变化，请核对后重试。") from None
                        return await self._handoff(tid, params, expected_turn_id)
                else:
                    return await self._handoff(tid, params, expected_turn_id)
            if automatic:
                await self._latest(tid, expected_turn_id)
            if model:
                params["model"] = model
            if effort:
                params["effort"] = effort
            await self._start(state, "turn/start", params)
            # thread/list can lag turn/start by several requests. Only the
            # catalog removes this entry after observing its persisted row.
            state.fresh = False
        else:
            if mode == "queue" and (not state.owned or state.external):
                # This is a durable cross-process handoff. Do not resume or
                # interrupt a Desktop-owned writer to submit a queued message.
                await self._read(tid)
                if not (state.external or state.held):
                    raise HTTPException(409, "桌面任务已结束，请刷新会话后发送。")
            elif mode == "steer" and not state.active and self.shared and expected_turn_id:
                await self._read(tid)
                if (state.paused or state.blocked or not state.shared_turn
                        or state.shared_turn != expected_turn_id):
                    raise HTTPException(409, "电脑端回合已变化，未追加。请核对后重新发送。")
            elif not state.owned or not state.active or state.paused:
                raise HTTPException(409, "当前没有可追加的手机任务。")
            if mode == "steer":
                active = state.active or state.shared_turn
                if not active or (expected_turn_id and active != expected_turn_id):
                    raise HTTPException(409, "原回合已结束，未追加。请核对后重新发送。")
                await self.rpc.call("turn/steer", {**params, "expectedTurnId": active})
            else:
                if not (self.rpc.experimental and self.queue_supported):
                    raise HTTPException(409, "当前 Codex 版本不支持原生队列。")
                await self.rpc.call("thread/queue/add", params)
        return mode

    @using_rpc
    async def cancel_relay(self, tid, mid):
        await self.catalog.raw_thread(tid)
        state = self.states.setdefault(tid, State())
        async with state.lock:
            await asyncio.to_thread(relay.cancel, tid, mid)
            await asyncio.to_thread(phone_images.remove, tid, mid)
            await asyncio.to_thread(phone_files.remove, tid, mid)
            self.changed(tid)

    @using_rpc
    async def interrupt(self, tid):
        state = self.states.get(tid)
        if not state:
            raise HTTPException(409, "当前没有手机发起的回合。")
        async with state.lock:
            if not state.owned or not state.active:
                raise HTTPException(409, "只能中断手机发起的运行中回合。")
            active = state.active
            state.paused = active
            try:
                await self.rpc.call("turn/interrupt", {"threadId": tid, "turnId": active})
            except TransportError:
                state.paused = ""
                raise
            await self.approvals.clear(tid)
            await self.questions.clear(tid)
            self.changed(tid, listing=True)

    async def _promote(self, tid, item, active, *, via_hook):
        if not active or any(x["type"] != "text" for x in item["input"]):
            raise HTTPException(409, "这条消息需由桌面按原顺序接收。")
        mid = item.get("clientUserMessageId")
        text = input_text(item["input"])
        if via_hook:
            if not mid or not text.strip() or len(text.encode("utf8")) > relay.MAX_BATCH:
                raise HTTPException(409, "这条消息无法由插件追加，仍在原队列。")
            try:
                if str(UUID(mid)) != mid:
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                raise HTTPException(409, "无法核对消息编号，仍在原队列。") from None
        deleted = await self.rpc.call("thread/queue/delete", {"threadId": tid, "queuedSubmissionId": item["id"]})
        if not deleted.get("deleted"):
            raise HTTPException(409, "桌面已接手或队列已更新，请查看最新消息。")
        payload = {"input": item["input"], "clientUserMessageId": mid, "threadId": tid}
        try:
            if via_hook:
                await asyncio.to_thread(relay.send, tid, active, mid, text)
                return "relay"
            await self.rpc.call("turn/steer", {**payload, "expectedTurnId": active})
            return "steer"
        except (TransportError, HTTPException) as exc:
            self.changed(tid)
            if isinstance(exc, HTTPException) or isinstance(exc.code, int):
                if item.get("responsesapiClientMetadata"):
                    payload["responsesapiClientMetadata"] = item["responsesapiClientMetadata"]
                await self.rpc.call("thread/queue/add", payload)
                raise HTTPException(409, "当前回合不能追加，已放回队列。") from None
            raise HTTPException(503, "追加结果未知，请在历史和队列中确认，避免重复发送。") from None

    @using_rpc
    async def queued(self, tid, qid, *, start, expected_turn_id=""):
        state = self.states.setdefault(tid, State())
        async with state.lock:
            await self._read(tid)
            item = next((q for q in await self.queue(tid) if q["id"] == qid), None)
            if not item:
                raise HTTPException(404, "该待发消息已不存在。")
            params = {"threadId": tid, "queuedSubmissionId": qid}
            delivery = None
            if not start:
                deleted = await self.rpc.call("thread/queue/delete", params)
                if not deleted.get("deleted"):
                    raise HTTPException(409, "排队状态已变化，请刷新。")
                if item.get("clientUserMessageId"):
                    await asyncio.to_thread(phone_files.remove_queued, tid, item["clientUserMessageId"],
                                            input_text(item["input"]))
            elif state.active or state.external:
                if state.blocked or state.paused or state.unverified:
                    raise HTTPException(409, "当前不能安全追加，消息仍在队列。")
                active = state.active or state.shared_turn
                via_hook = not active
                if via_hook:
                    last = await self._latest(tid, expected_turn_id)
                    active = self._relay_turn(await asyncio.to_thread(relay.snapshot, tid), last, state)
                if (not active or (not state.active and not expected_turn_id)
                        or (expected_turn_id and expected_turn_id != active)):
                    raise HTTPException(409, "原回合已变化，消息仍在队列。")
                delivery = await self._promote(tid, item, active, via_hook=via_hook)
            else:
                if expected_turn_id:
                    raise HTTPException(409, "本轮已结束，请核对最新消息。")
                self._guard(state)
                try:
                    await self._resume(tid, state)
                except TransportError as exc:
                    if exc.code != "active_writer" or self.mode == "direct":
                        raise
                    return "handoff"
                await self._start(state, "thread/queue/start", params)
            self.changed(tid, listing=True)
            return delivery


def open_desktop(tid: str):
    url = "codex://threads/" + str(UUID(tid))
    try:
        if os.name == "nt":
            os.startfile(url)
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.run([opener, url], check=True, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(409, "无法唤起桌面版，请确认已安装并注册 Codex 链接。") from None
