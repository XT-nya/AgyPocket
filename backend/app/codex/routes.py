"""Authenticated AgyPocket surface. Clients cannot forward arbitrary Codex RPCs."""
from __future__ import annotations

import asyncio
import time
from collections import deque
from contextlib import suppress
from typing import Annotated, BinaryIO, Literal
from urllib.parse import quote
from uuid import UUID

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.codex import phone_files
from app.codex.service import Service
from app.codex.transport import TransportError
from app.config import load_settings
from app.security.auth import require_authenticated_request, verify_ws_authenticated


def _take(window, limit):
    now = time.monotonic()
    while window and now - window[0] > 10:
        window.popleft()
    if len(window) >= limit:
        return False
    window.append(now)
    return True


async def _auth(request: Request, _store=Depends(require_authenticated_request)):
    if not load_settings().codex_enabled:
        raise HTTPException(403, "本机已关闭 Codex。")
    # One bucket per signed device and verb class. Never trust a supplied proxy IP.
    key = (request.state.auth_token.split(".")[0], request.method == "GET")
    windows = request.app.state.codex_limits
    if not _take(windows.setdefault(key, deque()), 120 if key[1] else 35):
        raise HTTPException(429, "操作过于频繁，请稍后再试。")


api = APIRouter(prefix="/api/codex", dependencies=[Depends(_auth)])
ws = APIRouter()


def _detail(exc):
    if exc.code == "active_writer":
        return "桌面仍在占用会话，消息未发送。可在电脑 AgyPocket 设置中切换到「桌面直连」。"
    if exc.code == -32600:
        return "Codex 拒绝了此操作。请检查桌面端会话状态和当前模型提供商。"
    return str(exc)


async def transport_error(_request: Request, exc: TransportError):
    status = 409 if exc.code in ("active_writer", -32600) else 503
    return JSONResponse({"detail": _detail(exc)}, status_code=status, headers={"Cache-Control": "no-store"})


class Create(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(default="", max_length=512)
    model: str = Field(default="", max_length=256)


class Send(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=100_000)
    images: list[str] = Field(default_factory=list, max_length=4)
    mode: Literal["auto", "send", "steer", "queue", "relay"] = "send"
    model: str = Field(default="", max_length=256)
    effort: str = Field(default="", max_length=64)
    request_id: UUID
    expected_turn_id: str = Field(default="", max_length=128)


class FileInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255)
    size: StrictInt = Field(gt=0, le=phone_files.MAX_BYTES)


class FileSend(Send):
    files: list[FileInfo] = Field(min_length=1, max_length=phone_files.MAX_FILES)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow: StrictBool


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: list[Annotated[str, Field(min_length=1, max_length=4000)]] = Field(min_length=1, max_length=16)
    delivery: Literal["reply", "queue"]
    request_id: UUID


class FileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    android: StrictBool = False


@api.get("/catalog")
async def get_catalog(request: Request):
    return await request.app.state.codex.info()


@api.get("/threads")
async def get_threads(request: Request, q: str = Query("", max_length=200),
                      project_id: str = Query("", max_length=512), cursor: str = Query("", max_length=100)):
    return await request.app.state.codex.listing(q, project_id, cursor)


@api.post("/threads")
async def create_thread(request: Request, body: Create):
    return await request.app.state.codex.create(body.project_id, body.model)


@api.get("/threads/{tid}")
async def get_thread(request: Request, tid: UUID, cursor: str = Query("", max_length=4096)):
    snapshot, _ = await request.app.state.codex.snapshot(str(tid), cursor)
    return snapshot


@api.get("/threads/{tid}/images/{handle}")
async def get_picture(request: Request, tid: UUID, handle: str, original: bool = False):
    if len(handle) != 44 or not handle.startswith("codex-image-"):
        raise HTTPException(404, "找不到原图。")
    pic = await request.app.state.codex.picture(str(tid), handle, preview=not original)
    return Response(pic.data, media_type=pic.mime, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="codex{pic.suffix}"',
    })


@api.post("/threads/{tid}/files/{handle}/prepare")
async def prepare_file(request: Request, tid: UUID, handle: str, body: FileRequest):
    if len(handle) != 40 or any(c not in "0123456789abcdef" for c in handle):
        raise HTTPException(404, "无效的文件卡片。")
    ticket = await request.app.state.codex.prepare_output(
        str(tid), body.turn, handle, request.state.auth_token.split(".")[0], android=body.android)
    return {"ticket": ticket}


class _Attachment(StreamingResponse):
    """A slow or cancelled phone download must not leave the desktop file open."""

    def __init__(self, stream: BinaryIO, size: int, headers: dict):
        self.stream = stream

        def chunks():
            remaining = size
            while remaining:
                data = stream.read(min(remaining, 256 * 1024))
                if not data:
                    break
                remaining -= len(data)
                yield data

        super().__init__(chunks(), media_type="application/octet-stream",
                         headers={**headers, "Content-Length": str(size)})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


@api.get("/threads/{tid}/downloads/{ticket}")
async def download_file(request: Request, tid: UUID, ticket: str):
    output, stream = await request.app.state.codex.download_output(
        str(tid), ticket, request.state.auth_token.split(".")[0])
    name = quote(output.path.name, safe="")
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox", "Referrer-Policy": "no-referrer",
    }
    if stream is None:
        return Response(media_type="application/octet-stream", headers=headers)
    return _Attachment(stream, output.identity[2], headers)


@api.post("/threads/{tid}/open")
async def open_on_desktop(request: Request, tid: UUID):
    await request.app.state.codex.open(str(tid))
    return {"ok": True}


@api.post("/threads/{tid}/send")
async def send(request: Request, tid: UUID, body: Send):
    delivery = await request.app.state.codex.send(str(tid), **body.model_dump(mode="json"))
    return {"ok": True, "delivery": delivery} if body.mode == "auto" else {"ok": True}


_MESSAGE_BYTES = 12 * 1024 * 1024  # Existing optional image data URIs and the short file manifest.
_BODY_BYTES = phone_files.MAX_BYTES + _MESSAGE_BYTES + 64 * 1024


async def _limited_body(request: Request):
    total = 0
    async for block in request.stream():
        total += len(block)
        if total > _BODY_BYTES:
            raise HTTPException(413, "附件总量过大，请分批发送。")
        yield block


@api.post("/threads/{tid}/send-files")
async def send_files(request: Request, tid: UUID):
    # Authenticate before parsing multipart data. Do not expose a stand-alone
    # upload or path-based file API. Binary parts spool to disk as needed.
    service = request.app.state.codex
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, "请使用文件选择器发送附件。")
    length = request.headers.get("content-length")
    if length and (not length.isdecimal() or len(length) > 12 or int(length) > _BODY_BYTES):
        raise HTTPException(413, "附件总量过大，请分批发送。")
    if service.upload_slots.locked():
        raise HTTPException(429, "正在接收其他附件，请稍后再试。")
    async with service.upload_slots:
        await service.check_file_target(str(tid))
        try:
            parser = MultiPartParser(request.headers, _limited_body(request),
                                     max_files=phone_files.MAX_FILES + 1, max_fields=0)
            form = await parser.parse()
        except (MultiPartException, ValueError, UnicodeError):
            raise HTTPException(422, "附件格式有误，请重新选择后发送。") from None
        try:
            messages, parts = form.getlist("message"), form.getlist("file")
            if (set(form.keys()) != {"message", "file"} or len(messages) != 1
                    or not isinstance(messages[0], UploadFile) or not 0 < (messages[0].size or 0) <= _MESSAGE_BYTES):
                raise HTTPException(422, "缺少消息或附件。")
            try:
                body = FileSend.model_validate_json(await messages[0].read())
            except ValidationError:
                raise HTTPException(422, "请检查消息、文件名、数量和大小。") from None
            if len(parts) != len(body.files):
                raise HTTPException(422, "部分文件没有传完，请重试。")
            uploads = []
            for desc, part in zip(body.files, parts):
                if (not isinstance(part, UploadFile) or part.size != desc.size
                        or not phone_files.valid_name(desc.name)):
                    raise HTTPException(422, "文件名不适用或大小已变化，请重新选择。")
                uploads.append(phone_files.Upload(desc.name, desc.size, part.file))
            if sum(f.size for f in uploads) > phone_files.MAX_BYTES:
                raise HTTPException(413, "文件合计不能超过 64 MB，请分批发送。")
            # An upload may have taken minutes. Recheck the device and switch
            # before dispatch. The service separately checks the selected turn.
            await asyncio.to_thread(require_authenticated_request, request)
            if not load_settings().codex_enabled:
                raise HTTPException(403, "本机已关闭 Codex。")
            delivery = await service.send(str(tid), **body.model_dump(mode="json", exclude={"files"}), uploads=uploads)
            return {"ok": True, "delivery": delivery} if body.mode == "auto" else {"ok": True}
        finally:
            await form.close()


@api.post("/threads/{tid}/interrupt")
async def interrupt(request: Request, tid: UUID):
    await request.app.state.codex.interrupt(str(tid))
    return {"ok": True}


@api.delete("/threads/{tid}/relay/{mid}")
async def cancel_relay(request: Request, tid: UUID, mid: UUID):
    await request.app.state.codex.cancel_relay(str(tid), str(mid))
    return {"ok": True}


@api.post("/threads/{tid}/questions/{uid}")
async def answer(request: Request, tid: UUID, uid: str, body: Answer):
    if len(uid) != 34 or uid[:2] not in ("a-", "t-"):
        raise HTTPException(404, "找不到这个问题。")
    await request.app.state.codex.answer(str(tid), uid, **body.model_dump(mode="json"))
    return {"ok": True}


@api.post("/threads/{tid}/queue/{qid}/start")
async def start_queued(request: Request, tid: UUID, qid: UUID,
                       expected_turn_id: str = Query("", max_length=128)):
    delivery = await request.app.state.codex.queued(str(tid), str(qid), start=True,
                                                  expected_turn_id=expected_turn_id)
    return {"ok": True, "delivery": delivery} if delivery else {"ok": True}


@api.delete("/threads/{tid}/queue/{qid}")
async def cancel_queued(request: Request, tid: UUID, qid: UUID):
    await request.app.state.codex.queued(str(tid), str(qid), start=False)
    return {"ok": True}


@api.post("/approvals/{approval_id}")
async def decide(request: Request, approval_id: str, body: Decision):
    approvals = request.app.state.codex.approvals
    if load_settings().approval_policy == "desktop_only":
        await approvals.clear()
        raise HTTPException(403, "仅电脑端审批已开启。")
    if not await approvals.decide(approval_id, body.allow):
        raise HTTPException(404, "审批已过期或已处理。")
    return {"ok": True}


class Peer:
    """A single writer per phone. Slow clients reconnect and request a fresh snapshot."""
    def __init__(self, socket: WebSocket, service: Service):
        self.socket = socket
        self.service = service
        self.tid = ""
        self.out = asyncio.Queue(maxsize=256)
        self.dirty = asyncio.Event()
        self.watch = None
        self.observe_questions = False
        self.overflow = asyncio.Event()

    def push(self, message):
        try:
            self.out.put_nowait(message)
        except asyncio.QueueFull:
            self.overflow.set()

    async def write(self):
        while True:
            message = await self.out.get()
            async with asyncio.timeout(12):
                await self.socket.send_json(message)

    async def monitor(self, tid, questions_only=False):
        mark = None
        reported = False
        retried_missing = False
        previous_questions = None
        waiting = False
        while self.tid == tid:
            self.dirty.clear()
            try:
                snapshot, mark = await self.service.snapshot(tid, previous=mark, questions_only=questions_only)
                if self.tid != tid:
                    return
                if snapshot and questions_only:
                    if previous_questions != snapshot["questions"]:
                        self.push({"type": "thread_questions", "data": snapshot})
                        previous_questions = snapshot["questions"]
                elif snapshot:
                    waiting = bool(snapshot["queue"]) or any(
                        m["state"] in ("pending", "taken") for m in (snapshot.get("relay") or {}).get("items", [])
                    )
                    self.push({"type": "snapshot", "data": snapshot})
                reported = False
            except (HTTPException, TransportError) as exc:
                mark = None
                # A newly created desktop row can trail a cached thread/list.
                # Wait out one catalog TTL without retrying any write.
                if isinstance(exc, HTTPException) and exc.status_code == 404 and not retried_missing:
                    retried_missing = True
                    await asyncio.sleep(4.1)
                    continue
                if not reported and questions_only:
                    self.push({"type": "thread_questions", "data": {"thread_id": tid, "questions": []}})
                    previous_questions = None
                    reported = True
                elif not reported:
                    text = exc.detail if isinstance(exc, HTTPException) else _detail(exc)
                    self.push({"type": "error", "message": text})
                    reported = True
                if isinstance(exc, HTTPException) and exc.status_code == 404:
                    return
            # No repeated history hydration while idle. Events from our stdio
            # transport wake this task; other writers are detected from the rollout.
            try:
                await asyncio.wait_for(self.dirty.wait(), 5 if reported or questions_only else .65 if waiting else 1.8)
                await asyncio.sleep(.18)
            except TimeoutError:
                pass

    async def inbox(self):
        checked, last = {}, None
        while True:
            await asyncio.sleep(5)
            if not self.observe_questions:
                checked.clear()
                if last:
                    last = []
                    self.push({"type": "background_questions", "data": []})
                continue
            # A phone turn can release the stdio process while the library is
            # still open. Reconnect an already used catalog, never an unused one.
            if not self.service.rpc.running and not self.service.catalog.threads:
                continue
            try:
                items = await self.service.background_questions(self.tid, checked)
            except (HTTPException, TransportError):
                continue
            if last != items:
                self.push({"type": "background_questions", "data": items})
                last = items

    async def read(self):
        window = deque()
        while True:
            frame = await self.socket.receive_json()
            if not isinstance(frame, dict) or not _take(window, 60):
                return
            kind = frame.get("type")
            if kind == "watch":
                value = frame.get("thread_id") or ""
                self.tid = str(UUID(str(value))) if value else ""
                self.observe_questions = frame.get("observe_questions") is True
                if self.watch:
                    self.watch.cancel()
                    await asyncio.gather(self.watch, return_exceptions=True)
                if self.tid:
                    self.watch = asyncio.create_task(self.monitor(self.tid, frame.get("questions_only") is True))
            elif kind == "ping":
                self.push({"type": "pong"})
            elif kind == "hello":
                self.push({"type": "approvals", "data": self.service.approvals.list()})
                self.push({"type": "questions", "data": self.service.questions.list()})
                self.dirty.set()

    async def verify(self):
        while True:
            await asyncio.sleep(10)
            if not verify_ws_authenticated(self.socket) or not load_settings().codex_enabled:
                return


@ws.websocket("/ws/codex")
async def socket_endpoint(websocket: WebSocket):
    if not verify_ws_authenticated(websocket) or not load_settings().codex_enabled:
        await websocket.close(code=4401)
        return
    service: Service = websocket.app.state.codex
    if len(service.peers) >= 20:
        await websocket.close(code=4429)
        return
    await websocket.accept()
    peer = Peer(websocket, service)
    service.peers.add(peer)
    peer.push({"type": "approvals", "data": service.approvals.list()})
    jobs = [asyncio.create_task(coro) for coro in (
        peer.write(), peer.read(), peer.verify(), peer.overflow.wait(), peer.inbox(),
    )]
    try:
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    finally:
        service.peers.discard(peer)
        if peer.watch:
            jobs.append(peer.watch)
        for task in jobs:
            task.cancel()
        with CancelScope(shield=True):
            await asyncio.gather(*jobs, return_exceptions=True)
            if not service.peers:
                await service.approvals.clear()
            with suppress(RuntimeError, WebSocketDisconnect):
                await websocket.close(code=4401 if jobs[2].done() and not jobs[2].cancelled() else 1001)
