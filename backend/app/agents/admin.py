"""Private desktop control operations. Never mount these on the network API."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import sqlite3

from app.agents import registry
from app.agents.port import PortError
from app.codex import install
from app.codex.transport import TransportError


async def run(data):
    op = data.get("op")
    ident = data.get("id")
    extra = {}
    if op == "agents_save":
        ident = await asyncio.to_thread(registry.save, ident, data.get("name"), data.get("allowed"))
        extra["agent_prompt"] = await asyncio.to_thread(registry.prompt, ident)
        extra["agent_id"] = ident
    elif op == "agents_prompt":
        extra["agent_prompt"] = await asyncio.to_thread(registry.prompt, ident)
        extra["agent_id"] = ident
    elif op == "agents_enable":
        if type(data.get("enabled")) is not bool:
            raise PortError("missing toggle")
        await asyncio.to_thread(registry.link(ident).enable, data["enabled"])
        extra["agent_id"] = ident
    elif op == "agents_codex":
        if type(data.get("enable")) is not bool or data.get("reviewed") is not True:
            raise PortError("review required")
        if not data.get("digest") or data["digest"] != install.state()["digest"]:
            raise PortError("review required")
        extra["hook"] = await install.configure(data["enable"], data["digest"], trust=data["enable"])
    elif op == "agents_verify":
        extra["hook"] = await install.verify()
    elif op != "agents_list":
        raise PortError("unknown desktop operation")
    if "hook" not in extra:
        with suppress(OSError, ValueError):
            extra["hook"] = await asyncio.to_thread(install.state)
    extra["agents"] = await asyncio.to_thread(registry.listing, include_disabled=True)
    return extra


def reason(exc):
    if isinstance(exc, PortError):
        return {
            "reserved or duplicate display name": "名称已被占用，请换一个名称。",
            "invalid display name": "请输入 1 至 48 个字符的名称，可使用中英文、数字、空格、横线和括号。",
            "too many adapters": "连接数量已达上限。可以更改或停用已有接入。",
            "review required": "插件版本或审核状态已变化，请刷新后重新核对。",
        }.get(str(exc), "无法处理这个 Agent，请刷新状态。")
    if isinstance(exc, TransportError):
        return "本机 Codex 暂时不能核验钩子，请检查 Codex 的设置与版本。"
    if isinstance(exc, (OSError, sqlite3.Error)):
        return "无法读取本地接入目录，请检查文件权限或占用状态。"
    return "插件配置有冲突或已变动，请在 Codex 设置中核对钩子。"
