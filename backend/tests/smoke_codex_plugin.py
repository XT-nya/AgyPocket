"""Run the optional repository marketplace package in an isolated Codex home."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from uuid import uuid4

from smoke_codex_local import isolated, mock

ROOT = Path(__file__).resolve().parents[2]
NAME = "agypocket-codex"


async def exercise(home, cwd, fixture):
    from app.codex import install, relay
    from app.codex.transport import CodexTransport

    assert home.parent.name.startswith("agy-smoke-") and install.home() == home
    assert relay.path().parent.parent.parent == home.parent
    # The isolated home does not have a Microsoft Store app execution alias.
    # Select the same interpreter as the AgyPocket backend explicitly.
    os.environ["AGYPOCKET_PYTHON"] = sys.executable
    relay.setup()
    market = cwd / ".agents/plugins/marketplace.json"
    market.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / ".agents/plugins/marketplace.json", market)
    source = ROOT / "plugin/codex-pocket-bridge"
    shutil.copytree(source, cwd / "plugin/codex-pocket-bridge", ignore=shutil.ignore_patterns("__pycache__"))
    params = dict(marketplacePath=str(market), pluginName=NAME)
    rpc = CodexTransport(install._ignored)
    try:
        read = await rpc.call("plugin/read", params, timeout=12)
        assert read["plugin"]["summary"]["name"] == NAME
        result = await rpc.call("plugin/install", params, timeout=12)
        assert not result.get("appsNeedingAuth")
    finally:
        await rpc.close()

    rpc = CodexTransport(install._ignored)
    try:
        page = await rpc.call("hooks/list", {"cwds": [str(cwd)]})
        entry = page["data"][0]
        assert not entry["errors"]
        rows = entry["hooks"]
        assert len(rows) == 3
        expected = {NAME + "@agypocket-local:hooks/hooks.json:" + event + ":0:0" for event in (
            "user_prompt_submit", "post_tool_use", "stop")}
        assert {r["key"] for r in rows} == expected
        assert all(r["source"] == "plugin" and r["trustStatus"] == "untrusted" for r in rows)
        scripts = list((home / "plugins").rglob("relay.py"))
        assert len(scripts) == 1 and scripts[0].read_bytes() == install.SOURCE.read_bytes()
        assert hashlib.sha256(scripts[0].read_bytes()).hexdigest() == (
            "a4384697e24969ebba8ea0f0f732cb09d5098251f9f774ebb0314b346fcfd6ca")
        assert json.loads((scripts[0].parent / "hooks.json").read_bytes()) == json.loads(
            (source / "hooks/hooks.json").read_bytes())
        print("PASS local marketplace load, install, version check and no implicit trust")
        # Only these three handlers and only in this disposable home.
        assert install.home() == home and not (home / "hooks.json").exists()
        edits = {r["key"]: {"trusted_hash": r["currentHash"]} for r in rows}
        response = await rpc.call("config/batchWrite", {
            "edits": [{"keyPath": "hooks.state", "mergeStrategy": "upsert", "value": edits}],
            "reloadUserConfig": True,
        })
        assert response["status"] == "ok"
    finally:
        await rpc.close()

    rpc = CodexTransport(install._ignored)
    try:
        fixture.ask.clear()
        row = (await rpc.call("thread/start", {
            "cwd": str(cwd), "historyMode": "paginated", "sandbox": "read-only",
        }))["thread"]
        assert row["modelProvider"] == "pocket_mock"
        tid = row["id"]
        turn = (await rpc.call("turn/start", {"threadId": tid, "input": [
            {"type": "text", "text": "local marketplace test"}]}))["turn"]["id"]
        assert await asyncio.to_thread(fixture.started.wait, 10)
        for _ in range(90):
            if (relay.snapshot(tid) or {}).get("turn_id") == turn:
                break
            await asyncio.sleep(.1)
        assert (relay.snapshot(tid) or {}).get("turn_id") == turn
        text = "local package direct delivery"
        relay.send(tid, turn, str(uuid4()), text)
        fixture.release.set()
        for _ in range(120):
            await asyncio.sleep(.1)
            turns = (await rpc.call("thread/turns/list", {"threadId": tid, "itemsView": "full"}))["data"]
            if turns and turns[0].get("status") == "completed":
                break
        assert len(turns) == 1 and turns[0]["id"] == turn and turns[0]["status"] == "completed"
        assert any(i["type"] == "hookPrompt" and text in str(i) for i in turns[0]["items"])
        assert relay.snapshot(tid)["items"][0]["state"] == "passed"
        assert not (await rpc.call("thread/queue/list", {"threadId": tid}))["data"]
        print("PASS bundled plugin resolved its own root, registered and delivered to the original turn")
    finally:
        fixture.release.set()
        await rpc.close()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled.")
    with isolated() as (codex, project), mock(codex) as server:
        asyncio.run(exercise(codex, project, server))
