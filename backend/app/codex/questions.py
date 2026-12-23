"""Explicit answers to Codex questions, separate from action approvals.

Desktop's asynchronous questions are public agentMessage items. Their replies
are user messages. A native tool request instead has a connection-local RPC ID.
Never infer a question from transcript text, HTML or arbitrary tool arguments.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from uuid import uuid4

from fastapi import HTTPException

from app.codex.approvals import _text

REQUEST = "item/tool/requestUserInput"
_BEGIN = "<send_user_message_question_reply>"
_END = "</send_user_message_question_reply>"
_MAX_AGE = 24 * 60 * 60
_MAX_WAIT = 30 * 60


def _compact(data) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _reply(text: str) -> list:
    """Parse only the structured reply envelope used by Codex Desktop."""
    source = text.strip()
    if len(source) > 100_000 or not (source.startswith(_BEGIN) and source.endswith(_END)):
        return []
    try:
        rows = json.loads(source[len(_BEGIN):-len(_END)])
        if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
            return []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"questionItemId", "question", "answer"}:
                return []
            if not all(isinstance(v, str) for v in row.values()):
                return []
            ref = json.loads(row["questionItemId"])
            if (not isinstance(ref, list) or len(ref) != 3 or ref[0] != "request_user_input_async"
                    or not isinstance(ref[1], str) or type(ref[2]) is not int):
                return []
        return rows
    except (ValueError, RecursionError):
        return []


def display_reply(text: str) -> str:
    rows = _reply(text)
    return "\n\n".join(f"{row['question']}\n{row['answer']}" for row in rows) if rows else text


def _fields(raw: list, *, native=False) -> tuple[list, list]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 16:
        raise ValueError
    questions, refs = [], []
    for index, q in enumerate(raw):
        if not isinstance(q, dict) or q.get("isSecret", False) is not False:
            raise ValueError
        label = _text(q["question" if native else "title"])
        header = _text(q["header"]) if native and q.get("header") else ""
        options = q.get("options")
        if options is None:
            options = []
        if not isinstance(options, list) or len(options) > 20:
            raise ValueError
        choices = []
        for option in options:
            value = _text(option["label"] if native else option)
            description = _text(option["description"]) if native and option.get("description") else ""
            if len(value) > 4000 or any(c["label"] == value for c in choices):
                raise ValueError
            choices.append({"label": value, "description": description})
        questions.append({"title": label, "header": header, "options": choices,
                          "allow_text": not native or not choices or q.get("isOther") is True})
        refs.append(_text(q["id"]) if native else index)
    if len(set(refs)) != len(refs) or len(_compact(questions)) > 40000:
        raise ValueError
    return questions, refs


@dataclass
class Prompt:
    public: dict
    turn: str
    refs: list[str]

    def validate(self, answers: list[str]):
        fields = self.public["questions"]
        if len(answers) != len(fields):
            raise HTTPException(422, "请回答全部问题。")
        for q, text in zip(fields, answers):
            if not isinstance(text, str) or not text.strip() or len(text) > 4000 or "\0" in text:
                raise HTTPException(422, "每个回答需填写 1 至 4000 个字符。")
            if not q["allow_text"] and text not in {c["label"] for c in q["options"]}:
                raise HTTPException(422, "请从当前问题的选项中选择。")

    def reply_text(self, answers: list[str]) -> str:
        self.validate(answers)
        rows = [{"questionItemId": ref, "question": field["title"], "answer": value}
                for ref, field, value in zip(self.refs, self.public["questions"], answers)]
        # Preserve the exact Desktop reply format. Escape tag boundaries in
        # strings so typed text cannot break out of this one JSON envelope.
        body = _compact(rows).replace("<", r"\u003c").replace(">", r"\u003e")
        result = f"{_BEGIN}\n{body}\n{_END}"
        if len(result) > 100_000:
            raise HTTPException(422, "回答太长，请缩短后再提交。")
        return result


def async_prompts(tid: str, turn: dict, queued: list[str], external: bool) -> list[Prompt]:
    """Only the newest live/recent turn may offer a reply. Ignore stale history."""
    if (not turn.get("id") or turn.get("status") == "failed"
            or (turn.get("status") == "interrupted" and turn.get("completedAt"))):
        return []
    items = turn.get("items") or []
    candidates = [it for it in items if isinstance(it, dict) and it.get("type") == "agentMessage"
                  and it.get("delivery") == "async" and it.get("questions")]
    if not candidates:
        return []
    messages = list(queued)
    for item in items:
        if isinstance(item, dict) and item.get("type") == "userMessage":
            messages.extend(p["text"] for p in item.get("content") or []
                            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str))
    answered = {r["questionItemId"] for text in messages for r in _reply(text)}
    found = []
    for item in candidates[-16:]:
        try:
            moderation = item.get("moderation") or {}
            display = (moderation.get("display") or {}).get("mode")
            if display in ("hide", "block") or (moderation.get("moderated") and display != "show"):
                continue
            date = item.get("completedAtMs") or item.get("startedAtMs")
            seconds = date / 1000 if date else (turn.get("completedAt") or turn.get("startedAt"))
            if not seconds or time.time() - seconds > _MAX_AGE:
                continue
            call = _text(item["id"])
            if len(call) > 256:
                continue
            fields, indices = _fields(item["questions"])
            refs = [_compact(["request_user_input_async", call, i]) for i in indices]
            pending = [(q, ref) for q, ref in zip(fields, refs) if ref not in answered]
            if not pending:
                continue
            identity = _compact([tid, turn["id"], pending])
            uid = "a-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
            data = dict(id=uid, thread_id=tid, kind="async", external=external,
                        questions=[q for q, _ in pending], expires_at=seconds + _MAX_AGE)
            found.append(Prompt(data, turn["id"], [r for _, r in pending]))
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            continue
    return found


@dataclass
class _Waiting:
    rpc_id: str | int
    prompt: Prompt
    future: asyncio.Future


class InputRequests:
    """Outstanding item/tool/requestUserInput calls, never command approvals."""
    def __init__(self, publish):
        self._publish = publish
        self._waiting: dict[str, _Waiting] = {}

    def list(self) -> list[dict]:
        return [w.prompt.public for w in self._waiting.values()
                if not w.future.done() and w.prompt.public["expires_at"] > time.time()]

    async def _changed(self):
        await self._publish({"type": "questions", "data": self.list()})

    async def request(self, params: dict, rpc_id: str | int) -> dict:
        empty = {"answers": {}}
        if any(w.rpc_id == rpc_id for w in self._waiting.values()):
            return empty
        try:
            tid, turn = _text(params["threadId"]), _text(params["turnId"])
            _text(params["itemId"])
            fields, refs = _fields(params["questions"], native=True)
        except (KeyError, TypeError, ValueError, AttributeError):
            return empty
        uid = "t-" + uuid4().hex
        limit = params.get("autoResolutionMs")
        timeout = min(_MAX_WAIT, limit / 1000) if type(limit) is int and limit > 0 else _MAX_WAIT
        public = dict(id=uid, thread_id=tid, kind="tool", external=False,
                      questions=fields, expires_at=time.time() + timeout)
        future = asyncio.get_running_loop().create_future()
        self._waiting[uid] = _Waiting(rpc_id, Prompt(public, turn, refs), future)
        try:
            async with asyncio.timeout(timeout):
                await self._changed()
                return await future
        except TimeoutError:
            return empty
        finally:
            if self._waiting.pop(uid, None):
                await self._changed()

    async def respond(self, tid: str, uid: str, turn: str, answers: list[str]):
        waiting = self._waiting.get(uid)
        if (not waiting or waiting.future.done() or waiting.prompt.turn != turn
                or waiting.prompt.public["thread_id"] != tid
                or waiting.prompt.public["expires_at"] <= time.time()):
            raise HTTPException(409, "这个问题已过期或已处理。")
        waiting.prompt.validate(answers)
        self._waiting.pop(uid)
        waiting.future.set_result({"answers": {
            key: {"answers": [text]} for key, text in zip(waiting.prompt.refs, answers)
        }})
        await self._changed()

    async def clear(self, tid=None, *, rpc_id=None):
        removed = False
        for uid, waiting in list(self._waiting.items()):
            if tid is not None and waiting.prompt.public["thread_id"] != tid:
                continue
            if rpc_id is not None and waiting.rpc_id != rpc_id:
                continue
            self._waiting.pop(uid)
            removed = True
            if not waiting.future.done():
                waiting.future.set_result({"answers": {}})
        if removed:
            await self._changed()
