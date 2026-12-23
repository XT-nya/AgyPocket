"""Offline Codex hook smoke. Both peers, model endpoint and directories are isolated."""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import threading
from unittest.mock import patch
from uuid import uuid4

from smoke_codex_local import MockResponses, TestClient, isolated, mock, request, send, wait_for_snapshot


async def exercise(home, cwd, fixture):
    from app import main
    from app.codex import catalog, install
    from app.codex.transport import CodexTransport
    from app.config import SettingsModel, save_settings
    assert home.parent.name.startswith("agy-smoke-") and install.home() == home
    assert Path(os.environ["AGYPOCKET_DATA_DIR"]).parent == home.parent
    save_settings(SettingsModel(prevent_sleep=False, codex_sandbox="read-only"))
    marker = {"type": "command", "command": "echo unrelated"}
    other = {"hooks": {"Stop": [{"hooks": [marker]}]}}
    (home / "hooks.json").write_text(json.dumps(other), encoding="utf-8")
    sha = install.state()["digest"]
    assert (await install.configure(True, sha, trust=True))["trusted"]
    assert (await install.verify())["trusted"]
    rpc = CodexTransport(install._ignored)
    try:
        rows = await install._listed(rpc)
        assert len(rows) == 4 and [h["trustStatus"] for h in rows if h["key"].endswith("stop:0:0")] == ["untrusted"]
    finally:
        await rpc.close()
    print("PASS scoped hook review, unrelated handler untouched")
    phone = "手机补充：只处理 A；把 <text> 当成文本。"
    last = "请再补充最后一条细节。"
    seen, first, proceed = [], threading.Event(), threading.Event()
    original = MockResponses.do_POST

    def respond(req):
        data = req.rfile.read(int(req.headers["Content-Length"]))
        req.rfile = io.BytesIO(data)
        seen.append(json.loads(data)["input"])
        if len(seen) == 1:
            first.set()
            assert proceed.wait(20)
        return original(req)

    peer = CodexTransport(install._ignored)
    with (
        patch.object(MockResponses, "do_POST", respond),
        patch.object(catalog, "standalone_root", return_value=cwd / "standalone"),
        patch.object(main, "set_prevent_sleep"),
        patch.object(main, "ensure_dpi_awareness"),
        TestClient(main.app, client=("127.0.0.1", 50000)) as client,
    ):
        try:
            auth = request(client, "POST", "/api/auth/setup", passphrase=uuid4().hex)
            client.headers["X-CSRF-Token"] = auth["csrf_token"]
            assert not (await peer.call("thread/list", {}))["data"]
            row = (await peer.call("thread/start", {
                "cwd": str(cwd), "historyMode": "paginated", "sandbox": "read-only",
            }))["thread"]
            assert row["modelProvider"] == "pocket_mock"
            tid = row["id"]
            path = "/api/codex/threads/" + tid
            fixture.ask.set()
            turn = (await peer.call("turn/start", {
                "threadId": tid, "input": [{"type": "text", "text": "offline test"}],
            }))["turn"]["id"]
            assert await asyncio.to_thread(first.wait, 12)
            snap = wait_for_snapshot(client, path, lambda s: (s.get("relay") or {}).get("turn_id") == turn)
            assert snap["thread"]["status"] == "external" and not snap["steer_turn_id"]
            fields = dict(mode="relay", expected_turn_id=turn)
            bad = dict(mode="relay", expected_turn_id=str(uuid4()), text="old", request_id=str(uuid4()))
            assert client.post(path + "/send", json=bad).status_code == 409
            send(client, path, "撤回测试", **fields)
            mid = request(client, "GET", path)["relay"]["items"][0]["id"]
            request(client, "DELETE", path + "/relay/" + mid)
            good = dict(**fields, text=phone, request_id=str(uuid4()))
            for _ in range(2):
                request(client, "POST", path + "/send", **good)
            assert len(request(client, "GET", path)["relay"]["items"]) == 1
            proceed.set()
            assert await asyncio.to_thread(fixture.started.wait, 12)
            assert len(seen) == 2 and "手机补充" in str(seen[1]) and "撤回测试" not in str(seen[1])
            snap = request(client, "GET", path)
            assert not snap["queue"] and snap["relay"]["items"][0]["state"] == "passed"
            assert not any("_body" in m for m in snap["relay"]["items"])
            print("PASS mobile addition in model request two of the active desktop turn; no queue or replay")
            question = snap["questions"][0]
            assert not question["external"] and len(question["questions"]) == 2
            endpoint = path + "/questions/" + question["id"]
            answers = dict(answers=["Option B", "phone note"], delivery="reply", request_id=str(uuid4()))
            request(client, "POST", endpoint, **answers)
            waiting = request(client, "GET", path)
            assert not waiting["questions"] and not waiting["queue"]
            assert "questionItemId" not in json.dumps(waiting["relay"], ensure_ascii=False)
            reply_id = waiting["relay"]["items"][-1]["id"]
            request(client, "DELETE", path + "/relay/" + reply_id)
            assert request(client, "GET", path)["questions"][0]["id"] == question["id"]
            answers["request_id"] = str(uuid4())
            request(client, "POST", endpoint, **answers)
            request(client, "POST", endpoint, **answers)
            assert client.post(endpoint, json={**answers, "request_id": str(uuid4())}).status_code == 409
            send(client, path, last, **fields)
            fixture.release.set()
            for _ in range(120):
                await asyncio.sleep(.1)
                turns = (await peer.call("thread/turns/list", {"threadId": tid, "itemsView": "full"}))["data"]
                if len(seen) >= 3 and turns[0]["status"] == "completed":
                    break
            assert len(seen) == 3
            assert any(t.get("role") == "user" and last in str(t) for t in seen[2])
            assert sum("phone note" in str(t) and "Option B" in str(t)
                       for t in seen[2] if t.get("role") == "user") == 1
            assert not request(client, "GET", path)["questions"]
            print("PASS structured phone answers, withdrawal, re-answer and deduplication in original peer turn")
            assert len(turns) == 1 and turns[0]["id"] == turn and turns[0]["status"] == "completed"
            assert any(i["type"] == "hookPrompt" for i in turns[0]["items"])
            assert not (await peer.call("thread/queue/list", {"threadId": tid}))["data"]
            late = dict(**fields, text="late", request_id=str(uuid4()))
            assert client.post(path + "/send", json=late).status_code == 409
            print("PASS final text continuation has user role and original turn ID, no additional turn")
        finally:
            proceed.set()
            fixture.release.set()
            await peer.close()
    await install.configure(False, sha)
    assert json.loads((home / "hooks.json").read_bytes())["hooks"]["Stop"] == other["hooks"]["Stop"]
    assert not install.state()["installed"]
    print("PASS uninstalled only this adapter's hooks")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled.")
    with isolated() as (codex, project), mock(codex) as server:
        asyncio.run(exercise(codex, project, server))
