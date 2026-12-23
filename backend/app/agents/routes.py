"""Authenticated mobile surface. Enrollment and trust live in the desktop pipe only."""
from __future__ import annotations

from collections import deque
import asyncio
import sqlite3
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.agents import registry
from app.agents.port import MAX_TEXT, PortError
from app.security.auth import require_authenticated_request


async def _check(request: Request, _=Depends(require_authenticated_request)):
    key = (request.state.auth_token.split(".")[0], request.method == "GET")
    bucket = request.app.state.agent_limits.setdefault(key, deque())
    tick = time.monotonic()
    while bucket and bucket[0] < tick - 10:
        bucket.popleft()
    if len(bucket) >= (80 if key[1] else 24):
        raise HTTPException(429, "请求频繁，请稍后重试。")
    bucket.append(tick)


api = APIRouter(prefix="/api/agents", dependencies=[Depends(_check)])


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread: str = Field(min_length=1, max_length=128)
    turn: str = Field(default="", max_length=128)
    action: Literal["send", "steer", "interrupt"]
    text: str = Field(default="", max_length=MAX_TEXT)
    request_id: UUID


def _invoke(ident, method, *args):
    try:
        port = registry.link(ident)
        if not port.info()["enabled"]:
            raise PortError("disabled")
    except (PortError, sqlite3.Error, OSError, ValueError):
        raise HTTPException(404, "此 Agent 未接入或已停用。") from None
    try:
        return getattr(port, method)(*args)
    except PortError as exc:
        detail = {
            "pending delivery": "上一条消息正在等待接收，请勿重复发送。",
            "turn changed": "任务回合已变化，请核对后重新发送。",
            "agent offline": "Agent 连接已断开，草稿已保留。",
            "already claimed": "消息已取走或已过期，无法撤回。",
            "capability not granted": "此 Agent 未启用这项能力。",
        }.get(str(exc), "请求或连接状态已变化，请刷新后重试。")
        raise HTTPException(409, detail) from None
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Agent 连接暂时不可用。") from None


@api.get("")
async def agents():
    return {"version": 1, "agents": await asyncio.to_thread(registry.listing)}


@api.get("/{ident}")
async def view(ident: str, thread: str = Query("", max_length=128)):
    return await asyncio.to_thread(_invoke, ident, "view", thread)


@api.post("/{ident}/commands")
async def dispatch(ident: str, body: Command):
    mid = await asyncio.to_thread(_invoke, ident, "send", body.thread, body.turn, body.action,
                                  body.text, body.request_id)
    return {"id": mid, "ok": True}


@api.delete("/{ident}/commands/{mid}")
async def recall(ident: str, mid: UUID, thread: str = Query(..., min_length=1, max_length=128)):
    await asyncio.to_thread(_invoke, ident, "recall", thread, str(mid))
    return {"ok": True}
