"""One-turn cooperative reader for an already open Codex session.

An agent may explicitly run this foreground tool for its own turn. It does
not open a port or alter any Codex file, and cannot attach to another agent
or take over native hooks. Use --seconds to bound the lifetime.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from uuid import UUID

from app.agents.port import Port, now
from app.codex import relay
from app.codex.service import Service
from app.config import load_settings


def touch(port, tid, turn):
    """Return only authenticated phone submissions for this exact turn."""
    with port.db(write=True) as db:
        stamp = now()
        row = db.execute("SELECT kind FROM live WHERE thread=? AND turn=?", (tid, turn)).fetchone()
        if row and row["kind"] != "session":
            return None
        db.execute("INSERT OR REPLACE INTO live VALUES(?,?,'session',?,1)", (tid, turn, stamp))
        items = db.execute("SELECT mid,body FROM inbox WHERE thread=? AND turn=? AND state='pending' "
                           "AND deadline>? ORDER BY rowid LIMIT 6", (tid, turn, stamp)).fetchall()
        db.executemany("UPDATE inbox SET state='taken',changed=?,via='session' WHERE mid=? AND state='pending'",
                       [(stamp, r["mid"]) for r in items])
        return [(r["mid"], r["body"]) for r in items]


def detach(port, tid, turn):
    with port.db(write=True) as db:
        db.execute("UPDATE live SET open=0 WHERE thread=? AND turn=? AND kind='session'", (tid, turn))


def confirm(port, messages):
    with port.db(write=True) as db:
        db.executemany("UPDATE inbox SET state='passed',changed=? WHERE mid=? AND state='taken' AND via='session'",
                       [(now(), mid) for mid, _ in messages])


async def serve(seconds):
    tid = str(UUID(os.environ["CODEX_THREAD_ID"]))
    settings = load_settings()
    if not settings.codex_enabled or not relay.path().is_file():
        raise ValueError("inactive")
    port = Port(relay.path())
    service = Service(settings)
    bound = None
    deadline = time.monotonic() + seconds
    check = 0
    try:
        while time.monotonic() < deadline:
            if time.monotonic() >= check:
                # Do not reuse a listener across turns even if the same window
                # and thread remain open.
                await service.catalog.raw_thread(tid)
                page = await service.rpc.call("thread/turns/list", {
                    "threadId": tid, "sortDirection": "desc", "itemsView": "notLoaded", "limit": 1,
                })
                last = page["data"][0]
                if (last.get("status") not in ("inProgress", "interrupted") or last.get("completedAt") is not None
                        or bound and last["id"] != bound):
                    return
                bound = str(UUID(last["id"]))
                check = time.monotonic() + 6
            messages = touch(port, tid, bound)
            if messages is None:
                return
            if messages:
                for mid, text in messages:
                    print(json.dumps({"origin": "agypocket-user", "user_text": text}, ensure_ascii=True), flush=True)
                confirm(port, messages)
            await asyncio.sleep(1)
    finally:
        await service.close()
        if bound:
            detach(port, tid, bound)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="接收已配对手机交给当前 Codex 回合的用户补充消息。")
    parser.add_argument("--seconds", type=int, default=120)
    args = parser.parse_args()
    try:
        asyncio.run(serve(max(1, min(1800, args.seconds))))
    except (Exception, KeyboardInterrupt):
        print("本轮接入已停止，请检查当前 Codex 会话和 AgyPocket 状态。", file=sys.stderr)
        sys.exit(1)
