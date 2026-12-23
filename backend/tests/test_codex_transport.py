"""End-to-end pipe tests with a disposable, offline JSON-RPC peer."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from app.codex import transport
from app.codex.transport import CodexTransport, TransportError


_PEER = r"""
import json, sys
legacy = sys.argv[1] == "legacy"
ready = False
deferred = None
answers = []
def send(**msg):
    print(json.dumps(msg), flush=True)

for line in sys.stdin.buffer:
    packet = json.loads(line)
    method = packet.get("method")
    key = packet.get("id")
    params = packet.get("params", {})
    if method == "initialize":
        if legacy and "capabilities" in params:
            send(id=key, error={"code": -32602, "message": "private"})
            continue
        assert legacy or params["capabilities"]["experimentalApi"]
        send(id=key, result={"userAgent":"app/1.2.3-alpha.4 (private platform)"})
        continue
    if method == "initialized":
        ready = True
        continue
    assert ready
    if method is None:
        answers.append(packet)
        send(method="confirmed", params={"id":key})
        continue
    if method == "bad":
        send(id=key, error={"code":-32601, "message":"private", "data":{"token":"private"}})
    elif method == "large":
        send(id=key, result={"text": "x" * 2000000})
    elif method == "slow":
        deferred = key
        send(method="accepted", params={})
    elif method == "exit":
        break
    elif method == "approval":
        send(method="item/started")
        send(method="item/commandExecution/requestApproval", params={}, id="ask")
        send(method="item/completed")
        if params.get("otherClient"):
            send(method="serverRequest/resolved", params={"requestId": "ask"})
        send(id=key, result={})
    elif method == "unknown":
        send(id=0, method="unsupported")
        send(id=key, result={})
    elif method == "answers":
        send(id=key, result={"answers":answers})
    elif method == "release":
        send(id=key, result={"order":"first"})
        if deferred is not None:
            send(id=deferred, result={"order":"last"})
            deferred = None
    else:
        send(id=key, result=params)
"""


@pytest.fixture()
def peers(monkeypatch):
    children = []

    def spawn(executable, mode):
        p = subprocess.Popen(
            [sys.executable, "-I", "-u", "-c", _PEER, executable],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        children.append(p)
        return p, "configured"

    monkeypatch.setattr(transport, "_open", spawn)
    yield children
    for p in children:
        if p.poll() is None:
            p.kill()
            p.wait()
            pytest.fail("a test peer survived close()")


def test_desktop_discovery_and_local_only(monkeypatch, tmp_path):
    bundle = tmp_path / "OpenAI.Codex_test" / "app" / "resources"
    bundle.mkdir(parents=True)
    exe = bundle / "codex.exe"
    exe.touch(mode=0o755)
    owner = transport.psutil.Process().username()
    process = SimpleNamespace(info={"name": "codex.exe", "exe": str(exe)}, username=lambda: owner)
    monkeypatch.setattr(transport.psutil, "process_iter", lambda _: [process])
    assert transport._executable("") == (str(exe), "desktop")
    assert transport._executable(str(exe)) == (str(exe), "configured")
    with pytest.raises(TransportError, match="绝对路径"):
        transport._executable("private.cmd")

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "parent")
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "parent")

    def stub(argv, **kwargs):
        assert not kwargs.get("shell")
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["env"]["CODEX_HOME"] == str(tmp_path)
        assert "CODEX_THREAD_ID" not in kwargs["env"]
        assert "CODEX_APP_TOOLS_PIPE_PATH" not in kwargs["env"]
        return argv

    monkeypatch.setattr(transport.subprocess, "Popen", stub)
    assert transport._open("", "stdio")[0] == [str(exe), "app-server", "--listen", "stdio://"]
    assert transport._open("", "proxy")[0] == [str(exe), "app-server", "proxy"]
    with pytest.raises(TransportError):
        CodexTransport(None, mode="ws")


def test_direct_unavailable_does_not_spawn_another_writer(monkeypatch, tmp_path):
    monkeypatch.setattr(transport, "_desktop_binary", lambda: tmp_path / "codex.exe")
    monkeypatch.setattr(transport, "attach", lambda *_: (_ for _ in ()).throw(ValueError("private")))
    calls = []
    monkeypatch.setattr(transport.subprocess, "Popen", lambda *a, **kw: calls.append(a))
    with pytest.raises(TransportError) as failure:
        transport._open("", "direct")
    assert failure.value.code == "direct_unavailable" and "private" not in str(failure.value)
    assert not calls


def test_active_writer_classification_preserves_redaction():
    thread = "00000000-0000-0000-0000-000000000000"
    message = f"thread {thread} already has an active writer"
    conflict = transport._rpc_error({"code": -32600, "message": message})
    assert conflict.code == "active_writer" and thread not in str(conflict)
    different = transport._rpc_error({"code": -32600, "message": message + ": private"})
    assert different.code == -32600 and "private" not in str(different)


def test_selector_handshake_concurrency_and_large_frames(peers):
    async def run():
        accepted = asyncio.Event()

        async def on_event(method, params, key):
            if method == "accepted":
                accepted.set()

        wire = CodexTransport(on_event)
        try:
            await asyncio.gather(wire.start(), wire.start())
            assert len(peers) == 1
            assert wire.running and wire.experimental and wire.version == "1.2.3-alpha.4"
            slow = asyncio.create_task(wire.call("slow", {}))
            await asyncio.wait_for(accepted.wait(), 3)
            assert (await wire.call("release", {}))["order"] == "first"
            assert (await slow)["order"] == "last"
            replies = await asyncio.gather(*(wire.call("echo", {"索引": i}) for i in range(40)))
            assert replies == [{"索引": i} for i in range(40)]
            assert len((await wire.call("large", {}))["text"]) == 2_000_000
        finally:
            await wire.close()
        assert not wire.running
        await wire.close()
    # uvicorn can run a SelectorEventLoop even on Windows.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(run())


def test_cancelling_watch_mid_frame_preserves_shared_pipe(peers, monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        accepted, writing = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        original = transport._write_frame
        methods = []

        def delayed(proc, packet):
            methods.append(packet["method"])
            if packet["method"] == "thread/read":
                loop.call_soon_threadsafe(writing.set)
                assert release.wait(5)
            original(proc, packet)

        async def on_event(method, params, key):
            if method == "accepted":
                accepted.set()

        monkeypatch.setattr(transport, "_write_frame", delayed)
        wire = CodexTransport(on_event)
        active = asyncio.create_task(wire.call("slow", {}))
        try:
            await asyncio.wait_for(accepted.wait(), 3)
            watch = asyncio.create_task(wire.call("thread/read", {}))
            await asyncio.wait_for(writing.wait(), 3)
            watch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(watch, 1)
            assert wire.running
            # A request still waiting for the lock should never reach the server.
            queued = asyncio.create_task(wire.call("unsent", {}))
            await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            next_rpc = asyncio.create_task(wire.call("release", {}))
            await asyncio.sleep(0.05)
            assert not next_rpc.done()
            release.set()
            assert await next_rpc == {"order": "first"}
            assert await active == {"order": "last"}
            assert methods[-2:] == ["thread/read", "release"]
            assert "unsent" not in methods and len(peers) == 1
        finally:
            release.set()
            await wire.close()
            await asyncio.gather(active, return_exceptions=True)
    asyncio.run(run())


@pytest.mark.parametrize("other_client", [False, True])
def test_approvals_are_ordered_nonblocking_and_single_use(peers, other_client):
    async def run():
        events = []
        decision = asyncio.Event()
        noticed = asyncio.Event()
        confirmed = asyncio.Queue()

        async def on_event(method, params, key):
            if method == "item/started":
                await asyncio.sleep(0.03)
            events.append(method)
            if key == "ask":
                await decision.wait()
                return {"decision": "accept"}
            if method == "serverRequest/resolved" or (not other_client and method == "item/completed"):
                noticed.set()
            if method == "confirmed":
                confirmed.put_nowait(params["id"])

        wire = CodexTransport(on_event)
        try:
            await wire.call("approval", {"otherClient": other_client})
            await asyncio.wait_for(noticed.wait(), 3)
            assert events[:3] == ["item/started", "item/commandExecution/requestApproval", "item/completed"]
            assert (await wire.call("answers", {}))["answers"] == []
            decision.set()
            if not other_client:
                assert await asyncio.wait_for(confirmed.get(), 3) == "ask"
            await wire.call("unknown", {})
            assert await asyncio.wait_for(confirmed.get(), 3) == 0
            answers = (await wire.call("answers", {}))["answers"]
            assert answers[-1]["error"]["code"] == -32601
            assert answers[:-1] == ([] if other_client else [{"id":"ask", "result":{"decision":"accept"}}])
        finally:
            await wire.close()
    asyncio.run(run())


def test_timeout_late_reply_redaction_disconnect_and_restart(peers):
    async def run():
        events = asyncio.Queue()

        async def on_event(method, params, key):
            events.put_nowait(method)

        wire = CodexTransport(on_event, executable="legacy")
        try:
            await wire.start()
            assert wire.running and not wire.experimental
            with pytest.raises(TransportError) as rejected:
                await wire.call("bad", {})
            assert rejected.value.code == -32601 and "private" not in str(rejected.value)
            with pytest.raises(TransportError) as slow:
                await wire.call("slow", {}, timeout=0.25)
            assert slow.value.code == "timeout"
            assert await asyncio.wait_for(events.get(), 3) == "accepted"
            assert (await wire.call("release", {}))["order"] == "first"
            with pytest.raises(TransportError) as lost:
                await wire.call("exit", {})
            assert lost.value.code == "disconnected"
            assert await asyncio.wait_for(events.get(), 3) == "transport/disconnected"
            assert not wire.running and len(peers) == 1
            live = asyncio.create_task(wire.call("slow", {}))
            assert await asyncio.wait_for(events.get(), 3) == "accepted"
            assert len(peers) == 2
            await wire.close()
            with pytest.raises(TransportError) as cancelled:
                await live
            assert cancelled.value.code == "closed"
        finally:
            await wire.close()
    asyncio.run(run())
