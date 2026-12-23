"""Windows, offline. Use the real desktop binary with a disposable local model.

The test process takes the place of Electron on the host's stdio. Only the
grandparent identity check is replaced. No running Desktop session is modified.
"""
import asyncio
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psutil

from smoke_codex_local import isolated, mock
from app.codex import direct, transport
from app.codex.service import Service
from app.config import SettingsModel


async def exercise(binary, host, cwd, server):
    directory = direct.directory()
    directory.mkdir(parents=True)
    events = []

    async def observe(method, params, request):
        if method == "item/completed":
            events.append(params.get("item", {}))

    desktop = transport.CodexTransport(observe, executable=str(host))
    phone = Service(SettingsModel(codex_transport="direct", codex_sandbox="read-only",
                                  codex_follow_desktop=True))
    os.environ.update(AGYPOCKET_DESKTOP_BINARY=str(binary), AGYPOCKET_DIRECT_DIR=str(directory))

    # Desktop reads managed policy through a separate one-shot helper before
    # opening the persistent connection. An empty reply blocks the whole app.
    startup = ["app-server", "--print-startup-config", "--startup-client-info",
               json.dumps(dict(name="agypocket", title="AgyPocket Test", version="1.0.0"))]
    for args in (startup, [*startup, "--invalid-for-test"]):
        def run(exe):
            return subprocess.run([exe, *args], input=b"", capture_output=True, timeout=15,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        native, forwarded = run(binary), run(host)
        assert native.returncode == forwarded.returncode
        assert native.stdout == forwarded.stdout and native.stderr == forwarded.stderr
        if args == startup:
            assert not forwarded.returncode and "configRequirements" in json.loads(forwarded.stdout)
        else:
            assert forwarded.returncode != 0 and forwarded.stderr
        assert not list(directory.iterdir())
    print("PASS native startup policy, diagnostics and exit status")

    def open_host(exe, mode):
        if mode == "direct":
            return real_open(exe, mode)
        assert Path(exe) == host
        return subprocess.Popen([exe, "app-server", "--analytics-default-enabled"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE), "configured"

    def check_parent(pid, path):
        child = psutil.Process(pid)
        assert path == Path(child.exe()) == binary
        assert child.parent().pid == desktop._proc.pid
        assert child.parent().ppid() == os.getpid()
        return child

    real_open = transport._open
    try:
        with patch.object(transport, "_open", open_host), patch.object(direct, "_owner", check_parent):
            assert not (await desktop.call("thread/list", {}))["data"]
            thread = (await desktop.call("thread/start", {
                "cwd": str(cwd), "historyMode": "paginated", "sandbox": "read-only",
                "approvalPolicy": "never", "approvalsReviewer": "user",
            }))["thread"]
            assert thread["modelProvider"] == "pocket_mock"
            tid = thread["id"]
            turn = (await desktop.call("turn/start", {
                "threadId": tid, "input": [{"type": "text", "text": "desktop"}],
            }))["turn"]
            assert await asyncio.to_thread(server.started.wait, 8)
            print("PASS desktop stdio and local model", desktop.version, flush=True)
            assert (await phone.info())["mode"] == "direct"
            phone.catalog.invalidate()
            snap, _ = await phone.snapshot(tid)
            assert snap["steer_turn_id"] == turn["id"], (snap["thread"]["status"], snap["unverified"])
            mid = str(uuid4())
            params = dict(text="phone supplement", model="", effort="", mode="steer",
                          request_id=mid, expected_turn_id="stale-phone-snapshot")
            assert await phone.send(tid, **params) == "steer"
            assert await phone.send(tid, **params) == "steer"
            assert not await phone.queue(tid)
            server.release.set()

            async def settled():
                for _ in range(80):
                    page = await desktop.call("thread/turns/list", {
                        "threadId": tid, "limit": 5, "sortDirection": "desc", "itemsView": "full"})
                    if page["data"][0]["status"] == "completed":
                        return page["data"]
                    await asyncio.sleep(.1)
                raise AssertionError("timeout")

            turns = await settled()
            assert len(turns) == 1 and turns[0]["id"] == turn["id"]
            users = [item for item in turns[0]["items"] if item["type"] == "userMessage"]
            assert len(users) == 2 and users[1]["clientId"] == mid, users
            assert any(e.get("clientId") == mid for e in events), "no live user event on desktop"
            snapshot, _ = await phone.snapshot(tid)
            assert [i["text"] for i in snapshot["items"] if i["role"] == "user"] == [
                "desktop", "phone supplement"]
            print("PASS native userMessage in same desktop turn and live event, double tap -> one")
            next_mid = str(uuid4())
            await phone.send(tid, **{**params, "mode": "auto", "text": "phone next",
                                     "request_id": next_mid})
            turns = await settled()
            assert len(turns) == 2 and turns[0]["items"][0].get("clientId") == next_mid
            assert any(e.get("clientId") == next_mid for e in events), "no idle user event on desktop"
            check = await desktop.call("thread/resume", {"threadId": tid, "excludeTurns": True})
            assert check["approvalPolicy"] == "never" and check["sandbox"]["type"] == "readOnly"
            print("PASS stale phone turn, desktop policy retained")
            await phone.close()
            assert (await desktop.call("thread/read", {"threadId": tid}))["thread"]["id"] == tid
            print("PASS idle turn/start and desktop survives phone disconnect")
    finally:
        server.release.set()
        await phone.close()
        await desktop.close()
    assert not list(directory.iterdir()), "host did not remove session files"


if __name__ == "__main__":
    binary = transport._desktop_binary()
    host = Path(__file__).resolve().parents[2] / "codex-host/bin/Debug/net10.0-windows/AgyPocket.CodexHost.exe"
    assert os.name == "nt" and binary and host.is_file()
    with isolated() as (home, cwd), mock(home) as server:
        asyncio.run(exercise(binary, host, cwd, server))
