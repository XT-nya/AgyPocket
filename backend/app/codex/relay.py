"""Short-lived, turn-bound messages to a cooperative desktop Codex hook."""
from __future__ import annotations

from contextlib import suppress
from pathlib import Path
import sqlite3
from uuid import UUID

from fastapi import HTTPException

from app.agents.port import Port, PortError, clean, now
from app.config import get_data_dir
from app.codex.questions import display_reply

MAX_BATCH = 6400
DEADLINE = 600
TEMP_LIVE = 15


def path():
    return get_data_dir() / "agents" / "codex.sqlite3"


def setup():
    target = path()
    if not target.exists():
        return Port.create(target, "codex", "Codex", ["steer"])
    return Port(target)


def _online(row, clock):
    return bool(row and row["open"] and clock - row["seen"] < (TEMP_LIVE if row["kind"] == "session" else 86400))


def snapshot(tid, turns=None):
    target = path()
    if not target.is_file():
        return None
    clock = now()
    with suppress(OSError, sqlite3.Error, PortError):
        with Port(target).db() as db:
            current = db.execute("SELECT * FROM live WHERE thread=? AND open=1 ORDER BY seen DESC,rowid DESC LIMIT 1",
                                 (tid,)).fetchone()
            active = _online(current, clock)
            # Don't lose earlier messages when several supplements are sent in
            # a single turn. Older pages only need their own delivered receipts.
            query = ("SELECT mid,turn,body,state,via,deadline,created,changed FROM inbox "
                     "WHERE thread=? AND created>? AND state<>'cancelled' ")
            args = [tid, clock - 86400]
            if turns:
                query += "AND turn IN (" + ",".join("?" for _ in turns) + ") "
                args.extend(turns)
            records = db.execute(query + "ORDER BY rowid DESC LIMIT 512", args)
            items = []
            for row in records:
                state = row["state"]
                if state == "pending" and row["deadline"] <= clock:
                    state = "expired"
                if state == "taken" and clock - row["changed"] > 10:
                    state = "uncertain"
                items.append({"id": row["mid"], "turn_id": row["turn"], "text": display_reply(row["body"]),
                              "_body": row["body"],
                              "created_at": row["created"], "changed_at": row["changed"],
                              "state": state, "via": row["via"]})
            if active or items:
                return {"turn_id": current["turn"] if active else None, "kind": current["kind"] if active else None,
                        "items": items[::-1]}
    return None


def stamp(data):
    if data:
        return data["turn_id"], data["kind"], tuple((m["id"], m["state"]) for m in data["items"])
    return ()


def available(data, latest, state):
    if not (data and latest and state.external and not state.owned and not state.blocked
            and data["turn_id"] and data["turn_id"] == latest.get("id")
            and latest.get("status") in ("inProgress", "interrupted") and latest.get("completedAt") is None):
        return ""
    return data["turn_id"]


def public(data, turn):
    if not data:
        return None
    items = []
    for raw in data["items"]:
        item = {k: v for k, v in raw.items() if k != "_body"}
        if item["state"] == "pending" and item["turn_id"] != turn:
            item["state"] = "disconnected"
        items.append(item)
    if not turn and not items:
        return None
    return {"turn_id": turn or None, "kind": data["kind"] if turn else None, "items": items}


def send(tid, turn, mid, text):
    try:
        tid, turn, mid = (str(UUID(str(v))) for v in (tid, turn, mid))
        if not text.strip() or "\x00" in text or len(text.encode("utf8")) > MAX_BATCH:
            raise HTTPException(422, "补充消息过长或为空。请分段发送，每段不超过 6400 字节。")
        with Port(path()).db(write=True) as db:
            clock = now()
            clean(db)
            row = db.execute("SELECT * FROM inbox WHERE mid=?", (mid,)).fetchone()
            if row:
                if row["thread"] == tid and row["turn"] == turn and row["body"] == text:
                    return
                raise HTTPException(409, "该消息编号已被使用。")
            live = db.execute("SELECT * FROM live WHERE thread=? AND turn=?", (tid, turn)).fetchone()
            if not _online(live, clock):
                raise HTTPException(409, "原回合已经结束或插件未连接，草稿已保留。")
            count, size = db.execute("SELECT count(*),coalesce(sum(length(CAST(body AS BLOB))),0) FROM inbox "
                                     "WHERE thread=? AND turn=? AND state='pending'", (tid, turn)).fetchone()
            if count >= 6 or size + len(text.encode("utf8")) > MAX_BATCH:
                raise HTTPException(409, "还有补充消息未被本轮读取，请稍后再试。")
            db.execute("INSERT INTO inbox VALUES(?,?,?,'steer',?,'pending',?,?,?,'')",
                       (mid, tid, turn, text, clock, clock, clock + DEADLINE))
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(409, "本轮插件暂不可用，草稿已保留。") from exc


def cancel(tid, mid):
    try:
        with Port(path()).db(write=True) as db:
            changed = db.execute("UPDATE inbox SET state='cancelled',body='',changed=? "
                                 "WHERE thread=? AND mid=? AND state='pending'", (now(), tid, mid)).rowcount
            if not changed:
                raise HTTPException(409, "插件已读取消息或该消息已失效。")
    except (PortError, OSError, sqlite3.Error) as exc:
        raise HTTPException(409, "当前无法撤回，请确认插件状态。") from exc


if __name__ == "__main__":
    # Portable marketplace installations can opt in without installing a
    # second set of user-level hooks or changing Codex's own trust settings.
    import argparse

    parser = argparse.ArgumentParser(description="启用或停用本地 Codex 插件接收库。不会改动 Codex 配置。")
    parser.add_argument("action", choices=("enable", "disable"))
    args = parser.parse_args()
    if args.action == "enable":
        setup().enable(True)
        print("已启用本机接收。请在 Codex 中查看并审核插件。")
    elif path().is_file():
        Port(path()).enable(False)
        print("已停用本机接收。")
