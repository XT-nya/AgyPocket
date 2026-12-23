"""Per-request Codex approvals. No session grants or permission policy changes."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass

_COMMAND = "item/commandExecution/requestApproval"
_FILE = "item/fileChange/requestApproval"
_PERMISSIONS = "item/permissions/requestApproval"
_LEGACY = {"execCommandApproval", "applyPatchApproval"}
_MAX_DETAIL = 8192
# Never present a masked / shortened action as if the user could verify it.
_UNSAFE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
    r"|-----BEGIN [\w ]*PRIVATE KEY|(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{8,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|(?:bearer|basic)\s+[^\s]+|://[^/\s@]+:[^/\s@]+@"
    r"|(?:pass(?:word|wd|phrase)|token|secret|api[_-]?key|authorization|cookie)"
    r"""["']?\s*[:=]|--(?:password|token|secret|api[-_]key)\b""",
    re.IGNORECASE,
)
_PRIVATE_FILE = re.compile(
    r"(?:^|[/\\])(?:\.env(?:\..+)?|id_(?:rsa|ed25519)|.+\.(?:pem|key|pfx|p12)"
    r"|(?:auth|device_sessions|internal_hook_secret|sessions|settings)\.json)$",
    re.IGNORECASE,
)
_Key = tuple[str, str, str]


def _text(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_DETAIL:
        raise ValueError
    value = value.replace("\r\n", "\n")
    if _UNSAFE.search(value):
        raise ValueError
    return value


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _permissions(profile: dict) -> str:
    """Validate the entire proposed overlay and show exactly what would be granted."""
    if not isinstance(profile, dict) or profile.keys() - {"network", "fileSystem"}:
        raise ValueError
    network = profile.get("network")
    if network is not None and (not isinstance(network, dict) or network.keys() - {"enabled"}
                                or type(network.get("enabled")) is not bool):
        raise ValueError
    fs = profile.get("fileSystem") or {}
    if not isinstance(fs, dict) or fs.keys() - {"read", "write", "entries", "globScanMaxDepth"}:
        raise ValueError
    for field in ("read", "write", "entries"):
        values = fs.get(field) or []
        if not isinstance(values, list):
            raise ValueError
        for v in values:
            if field != "entries":
                _text(v)
                continue
            if v["access"] not in ("read", "write", "deny"):
                raise ValueError
            path = v["path"]
            if path["type"] == "special":
                if path["value"]["kind"] not in ("project_roots", "minimal", "tmpdir", "slash_tmp"):
                    raise ValueError
            elif path["type"] in ("path", "glob_pattern"):
                _text(path["path" if path["type"] == "path" else "pattern"])
            else:
                raise ValueError
    if not ((network and network["enabled"]) or fs.get("entries") or fs.get("read") or fs.get("write")):
        raise ValueError
    return _text(_json(profile))


def _patch(changes: list[dict]) -> str:
    if not isinstance(changes, list) or not changes:
        raise ValueError
    labels = {"add": "新增", "delete": "删除", "update": "修改"}
    lines = []
    for change in changes:
        kind = change["kind"]
        target = kind.get("move_path")
        name = _text(change["path"])
        if _PRIVATE_FILE.search(name) or (target and _PRIVATE_FILE.search(target)):
            raise ValueError
        if target:
            name += " → " + _text(target)
        lines.append(f"{labels[kind['type']]} {name}\n{_text(change['diff'])}")
    return _text("\n\n".join(lines))


def _action(method: str, params: dict, patch: str | None) -> tuple[str, str, str]:
    if method == _PERMISSIONS:
        return "permissions", "申请本回合额外权限", _permissions(params["permissions"])
    if method == _FILE:
        return "file", "修改文件", _text(patch)
    if method == "applyPatchApproval":
        return "file", "修改文件", _patch([
            {"path": path, "kind": change, "diff": change.get("unified_diff", change.get("content"))}
            for path, change in params["fileChanges"].items()
        ])
    if method == "execCommandApproval":
        argv = params["command"]
        if not isinstance(argv, list) or not argv or not all(isinstance(s, str) for s in argv):
            raise ValueError
        return "command", "执行命令", _json(argv)

    choices = params.get("availableDecisions")
    if choices is not None and (not isinstance(choices, list) or "accept" not in choices):
        raise ValueError
    if params.get("kind", "command") not in ("command", "humanCommand"):
        # A bare writeStdin payload cannot identify its receiving process safely.
        raise ValueError
    context = params.get("networkApprovalContext")
    command = params.get("command")
    lines = [_text(command)] if command else []
    if context:
        lines.append(f"网络访问  {_text(context['protocol'])}  {_text(context['host'])}")
    if not lines:
        raise ValueError
    if params.get("additionalPermissions") is not None:
        lines.append("附加权限\n" + _permissions(params["additionalPermissions"]))
    return "command", "执行命令" if command else "访问网络", "\n".join(lines)


def _response(method: str, params: dict, allow: bool) -> dict:
    if method == _PERMISSIONS:
        return {"permissions": params["permissions"] if allow else {}, "scope": "turn"}
    if method in _LEGACY:
        return {"decision": "approved" if allow else {"denied": {"rejection": "未获授权"}}}
    if allow:
        return {"decision": "accept"}
    choices = params.get("availableDecisions")
    cancel = isinstance(choices, list) and "decline" not in choices and "cancel" in choices
    return {"decision": "cancel" if cancel else "decline"}


@dataclass
class _Pending:
    request_id: int | str
    public: dict
    future: asyncio.Future[bool]
    patch_key: _Key | None


class Approvals:
    def __init__(self, notify: Callable[[dict], Awaitable[None]]):
        self._notify = notify
        self._pending: dict[str, _Pending] = {}
        self._patches: dict[_Key, str] = {}
        self._publishing = asyncio.Lock()

    def list(self) -> list[dict]:
        return [p.public.copy() for p in self._pending.values()
                if not p.future.done() and p.public["expires_at"] > time.time()]

    async def _publish(self) -> bool:
        try:
            async with asyncio.timeout(3), self._publishing:
                await self._notify({"type": "approvals", "data": self.list()})
            return True
        except Exception:
            # A failed phone channel must not leave a grant waiting in the background.
            return False

    def observe(self, method: str, params: dict) -> None:
        """Match v2 file approval callbacks to the actual diff, never just a reason."""
        if method not in ("item/started", "item/completed", "item/fileChange/patchUpdated"):
            return
        item = params.get("item") or params
        if method != "item/fileChange/patchUpdated" and item.get("type") != "fileChange":
            return
        key = (params.get("threadId"), params.get("turnId"), item.get("id") or params.get("itemId"))
        if not all(isinstance(v, str) and v for v in key):
            return
        previous = self._patches.pop(key, None)
        if method != "item/completed":
            try:
                self._patches[key] = _patch(item["changes"])
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
        if previous != self._patches.get(key):
            for pending in self._pending.values():
                if pending.patch_key == key and not pending.future.done():
                    pending.future.set_result(False)

    async def request(self, method: str, params: dict, request_id: int | str, *,
                      policy: str, timeout: int) -> dict | None:
        if method == "mcpServer/elicitation/request":
            return {"action": "decline"}
        if method not in (_COMMAND, _FILE, _PERMISSIONS) and method not in _LEGACY:
            return None
        denied = _response(method, params, False)
        if (policy not in ("remote_smart", "remote_all") or timeout <= 0
                or params.get("grantRoot") is not None
                or any(p.request_id == request_id for p in self._pending.values())):
            return denied
        try:
            params = deepcopy(params)
            thread_id = _text(params["conversationId" if method in _LEGACY else "threadId"])
            key = (thread_id, params["turnId"], params["itemId"]) if method == _FILE else None
            kind, summary, action = _action(method, params, self._patches.get(key))
            details = [f"{label}  {_text(params[field])}" for field, label in (
                ("environmentId", "环境"), ("cwd", "工作目录"),
            ) if params.get(field)]
            details.append(action)
            if params.get("reason"):
                details.append("申请说明  " + _text(params["reason"]))
            detail = _text("\n\n".join(details))
        except (KeyError, TypeError, ValueError, AttributeError):
            return denied

        uid = uuid.uuid4().hex
        public = dict(id=uid, thread_id=thread_id, kind=kind, summary=summary,
                      detail=detail, expires_at=time.time() + timeout)
        future = asyncio.get_running_loop().create_future()
        self._pending[uid] = _Pending(request_id, public, future, key)
        try:
            async with asyncio.timeout(timeout):
                if await self._publish() and await future:
                    return _response(method, params, True)
        except TimeoutError:
            pass
        finally:
            if self._pending.pop(uid, None) is not None:
                await self._publish()
        return denied

    async def decide(self, id: str, allow: bool) -> bool:
        pending = self._pending.pop(id, None)
        if pending is None:
            return False
        valid = not pending.future.done() and pending.public["expires_at"] > time.time()
        if not pending.future.done():
            pending.future.set_result(valid and allow is True)
        await self._publish()
        return valid

    async def clear(self, thread_id: str | None = None) -> None:
        self._patches = {k: v for k, v in self._patches.items()
                         if thread_id is not None and k[0] != thread_id}
        targets = [uid for uid, p in self._pending.items()
                   if thread_id is None or p.public["thread_id"] == thread_id]
        if targets:
            for uid in targets:
                pending = self._pending.pop(uid)
                if not pending.future.done():
                    pending.future.set_result(False)
            await self._publish()

    async def resolved(self, request_id: int | str) -> None:
        for uid, pending in self._pending.items():
            if pending.request_id == request_id:
                await self.decide(uid, False)
                return
