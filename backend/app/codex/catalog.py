"""Read-only catalog. The client can select a known project, never supply a path."""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
from pathlib import Path

from fastapi import HTTPException

from app.codex.projection import project_models
from app.codex import phone_files
from app.codex.transport import CodexTransport, TransportError


def local_path(value: str) -> str:
    # Codex on Windows may report \\?\C:\... for only one side of a match.
    value = (value or "").removeprefix("\\\\?\\")
    if not value or value.startswith(("UNC\\", "\\\\", "//")) or not os.path.isabs(value):
        return ""
    return os.path.normpath(value)


def _key(path: str) -> str:
    return os.path.normcase(local_path(path))


def visible(raw: dict) -> bool:
    if raw.get("parentThreadId") or raw.get("attachedToThreadId") or raw.get("ephemeral"):
        return False
    source = raw.get("source")
    origin = (raw.get("originator") or "").casefold()
    return source in ("vscode", "appServer") and origin in ("", "codex desktop", "agypocket")


def standalone_root() -> Path:
    return Path.home() / "Documents" / "Codex"


class Catalog:
    def __init__(self, rpc: CodexTransport):
        self.rpc = rpc
        self.projects: dict[str, dict] = {}
        self.roots: dict[str, set[str]] = {}
        self.models: list[dict] = []
        self.native: set[str] = set()
        self._lock = asyncio.Lock()
        self._expires = self._models_expire = 0.0
        self.threads: dict[str, dict] = {}
        self.drafts: dict[str, dict] = {}

    def invalidate(self):
        self._expires = 0

    async def _pages(self, method: str, **options) -> list[dict]:
        seen = set()
        cursor = None
        result = []
        while True:
            page = await self.rpc.call(method, {**options, "cursor": cursor, "limit": 100})
            result.extend(page["data"])
            cursor = page.get("nextCursor")
            if not cursor:
                return result
            if cursor in seen:
                raise TransportError("Codex 返回了重复分页标记，请更新桌面版。")
            seen.add(cursor)

    async def refresh(self, *, models=False):
        async with self._lock:
            await self.rpc.start()
            now = time.monotonic()
            if models and now >= self._models_expire:
                self.models = project_models(await self._pages("model/list"))
                self._models_expire = now + 60
            if now < self._expires:
                return
            projects = []
            if self.rpc.experimental:
                try:
                    projects = await self._pages("project/list")
                except TransportError as error:
                    if error.code not in (-32601, -32602):
                        raise
            rows = await self._pages(
                "thread/list", archived=False, modelProviders=[], currentAccountOnly=True,
                useStateDbOnly=True, sortKey="updated_at",
            )
            self.projects.clear()
            self.roots.clear()
            self.native.clear()
            for project in projects:
                roots = [local_path(r.get("path")) for r in project.get("roots", [])]
                roots = [r for r in roots if r]
                if not roots:
                    continue
                pid = project["id"]
                self.native.add(pid)
                self.projects[pid] = {"id": pid, "name": project["name"], "cwd": roots[0]}
                for root in roots:
                    self.roots.setdefault(_key(root), set()).add(pid)
            self.threads = self.drafts.copy()
            for row in rows:
                if visible(row):
                    self.drafts.pop(row["id"], None)
                    self.remember(row)
            self._expires = now + (1 if self.drafts else 4)

    def remember(self, raw: dict) -> None:
        # Never retain full histories, paths to rollouts or raw App Server metadata here.
        entry = {k: raw.get(k) for k in (
            "id", "cwd", "projectId", "model", "reasoningEffort", "updatedAt", "status",
        )}
        entry["name"] = phone_files.title(raw.get("name") or raw.get("preview") or "").strip()[:120]
        self.threads[raw["id"]] = entry
        self.project(raw)

    def project(self, raw: dict) -> tuple[str, str]:
        cwd = local_path(raw.get("cwd"))
        pid = raw.get("projectId")
        if not pid:
            matches = self.roots.get(_key(cwd), set())
            if len(matches) == 1:
                pid = next(iter(matches))
            elif (not cwd or Path(cwd).is_relative_to(standalone_root())
                  or Path(cwd) == Path.home() or len(matches) > 1):
                return "", "无项目"
            else:
                pid = "cwd-" + hashlib.sha256(_key(cwd).encode()).hexdigest()[:24]
        if pid not in self.projects and cwd:
            self.projects[pid] = {"id": pid, "name": Path(cwd).name or cwd, "cwd": cwd}
        return pid, self.projects.get(pid, {}).get("name") or "未命名项目"

    def summary(self, raw: dict, status: str, seq: int) -> dict:
        pid, name = self.project(raw)
        title = phone_files.title(raw.get("name") or raw.get("preview") or "新对话")
        return {
            "id": raw["id"], "title": " ".join(title.split())[:120] or "新对话",
            "project_id": pid, "project_name": name, "cwd": local_path(raw.get("cwd")),
            "model": raw.get("model") or "", "effort": raw.get("reasoningEffort") or "",
            "status": status, "updated_at": raw.get("updatedAt") or 0, "sync_seq": seq,
        }

    def validate(self, model: str, effort: str = ""):
        if not model and not effort:
            return
        selected = next((m for m in self.models if m["id"] == model), None)
        if selected is None:
            raise HTTPException(422, "本机模型列表中没有该模型，请刷新后重新选择。")
        if effort and effort not in selected["efforts"]:
            raise HTTPException(422, "该模型不支持所选思考强度，请重新选择。")

    async def raw_thread(self, tid: str) -> dict:
        if tid not in self.threads or time.monotonic() >= self._expires:
            await self.refresh()
        if tid not in self.threads:
            raise HTTPException(404, "找不到可访问的本地 Codex 会话。")
        if tid in self.drafts:
            return self.drafts[tid]
        raw = (await self.rpc.call("thread/read", {"threadId": tid}))["thread"]
        if raw.get("id") != tid or not visible(raw):
            raise HTTPException(404, "当前会话不属于本机桌面工作台。")
        return raw
