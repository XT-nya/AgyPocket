"""Offline smoke: real local Codex app-servers + AgyPocket + loopback Responses fixture.

Run directly using the backend virtual environment. No API key, real account,
desktop UI, device, bridge installation or public tunnel is used.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@contextmanager
def isolated():
    # Drop inherited model credentials, proxies, thread identifiers, and settings.
    with TemporaryDirectory(prefix="agy-smoke-") as tmp:
        root = Path(tmp)
        home, codex, cwd, data, runtime = [root / p for p in ("home", "codex", "work", "data", "runtime")]
        for path in (home, codex, cwd, data, runtime):
            path.mkdir()
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATHEXT", "COMSPEC",
            "LANG", "LANGUAGE", "LC_ALL", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
        }}
        env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                   APPDATA=str(home), CODEX_HOME=str(codex), TMP=str(root), TEMP=str(root),
                   AGYPOCKET_DATA_DIR=str(data), AGYPOCKET_RUNTIME_DIR=str(runtime),
                   NO_PROXY="127.0.0.1,localhost", HTTP_PROXY="http://127.0.0.1:1",
                   HTTPS_PROXY="http://127.0.0.1:1", ALL_PROXY="http://127.0.0.1:1")
        with patch.dict(os.environ, env, clear=True):
            old = Path.cwd()
            os.chdir(cwd)
            try:
                yield codex, cwd
            finally:
                os.chdir(old)


class MockResponses(BaseHTTPRequestHandler):
    """Send a partial response and wait for the test to queue, cancel or interrupt."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        seq = 0

        def send(kind, **fields):
            nonlocal seq
            seq += 1
            payload = {"type": f"response.{kind}", "sequence_number": seq, **fields}
            self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode())
            self.wfile.flush()

        rid = f"resp_{uuid4().hex}"
        mid = f"msg_{uuid4().hex}"
        send("created", response={"id": rid, "status": "in_progress", "output": []})
        if self.server.ask.is_set():
            self.server.ask.clear()
            call = dict(id="fc_" + uuid4().hex, type="function_call", name="request_user_input_async",
                        call_id="call_" + uuid4().hex, arguments="", status="in_progress")
            send("output_item.added", output_index=0, item=call)
            args = json.dumps({"questions": [
                {"title": "Choose one", "options": ["Option A", "Option B"]}, {"title": "Additional notes"},
            ]})
            send("function_call_arguments.delta", output_index=0, item_id=call["id"], delta=args)
            send("function_call_arguments.done", output_index=0, item_id=call["id"], arguments=args)
            call.update(status="completed", arguments=args)
            send("output_item.done", output_index=0, item=call)
            send("completed", response={"id": rid, "status": "completed", "output": [call],
                                        "usage": {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}})
            return
        msg = dict(id=mid, type="message", role="assistant", content=[], status="in_progress", phase="final_answer")
        send("output_item.added", output_index=0, item=msg)
        part = {"type": "output_text", "text": ""}
        index = dict(output_index=0, content_index=0, item_id=mid)
        send("content_part.added", **index, part=part)
        text = getattr(self.server, "reply_text", "ack-local")
        send("output_text.delta", **index, delta=text[:4])
        self.server.started.set()
        if not self.server.release.wait(30):
            return
        try:
            send("output_text.delta", **index, delta=text[4:])
            send("output_text.done", **index, text=text)
            msg.update(status="completed", content=[{"type": "output_text", "text": text}])
            send("output_item.done", output_index=0, item=msg)
            usage = {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}
            send("completed", response={"id": rid, "status": "completed", "output": [msg], "usage": usage})
        except ConnectionError:
            pass  # Expected on turn/interrupt.


@contextmanager
def mock(codex):
    with ThreadingHTTPServer(("127.0.0.1", 0), MockResponses) as server:
        server.started = threading.Event()
        server.ask = threading.Event()
        server.release = threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        (codex / "config.toml").write_text(f"""
model_provider = "pocket_mock"
approval_policy = "never"
sandbox_mode = "read-only"
check_for_update_on_startup = false
[analytics]
enabled = false
[model_providers.pocket_mock]
name = "Local Mock"
base_url = "http://127.0.0.1:{server.server_address[1]}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""", encoding="utf-8")
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join()


def request(client, method, path, **fields):
    response = client.request(method, path, json=fields or None)
    assert response.is_success, f"{method} {path} returned HTTP {response.status_code}"
    return response.json()


def send(client, path, text, mode="send", **options):
    return request(client, "POST", path + "/send", text=text, mode=mode, request_id=str(uuid4()), **options)


def wait_for_snapshot(client, path, condition):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        response = client.get(path)
        if response.is_success and condition(response.json()):
            return response.json()
        time.sleep(.18)
    raise AssertionError(f"Timed out waiting for thread state (HTTP {response.status_code})")


@contextmanager
def connected(client):
    # Bound waits for both data and the server's acknowledgement on disconnect.
    inbox = queue.Queue()
    with client.websocket_connect("/ws/codex", headers={"Origin": "http://testserver"}) as ws:
        def read():
            try:
                while True:
                    frame = ws.receive()
                    if frame["type"] == "websocket.close":
                        return
                    inbox.put(json.loads(frame["text"]))
            finally:
                inbox.put(None)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            yield ws, inbox
        finally:
            ws.close()
            reader.join(5)
            assert not reader.is_alive(), "Gateway did not finish disconnect handling"


def wait_for_event(inbox, expected):
    deadline = time.monotonic() + 12
    while True:
        event = inbox.get(timeout=max(0, deadline - time.monotonic()))
        assert event and event["type"] != "error", "Gateway reported a stream error"
        if expected(event):
            return event


async def exercise(client, server, peer, cwd):
    # Verify isolation and provider *before* issuing a turn.
    assert not (await peer.call("thread/list", {}))["data"]
    desktop = (await peer.call("thread/start", {
        "cwd": str(cwd), "historyMode": "paginated", "sandbox": "read-only",
    }))["thread"]
    assert desktop["modelProvider"] == "pocket_mock"
    print(f"PASS isolated {peer.source} app-server {peer.version}")

    auth = request(client, "POST", "/api/auth/setup", passphrase=uuid4().hex)
    client.headers["X-CSRF-Token"] = auth["csrf_token"]
    catalog = request(client, "GET", "/api/codex/catalog")
    assert catalog["models"] and catalog["queue_supported"] and catalog["mode"] == "stdio"
    threads = "/api/codex/threads"
    model = catalog["models"][0]["id"]
    thread = request(client, "POST", threads, project_id="", model=model)
    tid = thread["id"]
    path = f"{threads}/{tid}"
    assert not thread["project_id"]
    assert tid in {t["id"] for t in request(client, "GET", threads)["data"]}

    with connected(client) as (ws, inbox):
        ws.send_json({"type": "watch", "thread_id": tid})
        wait_for_event(inbox, lambda e: e["type"] == "snapshot" and e["data"]["thread"]["id"] == tid)
        send(client, path, "first")
        wait_for_event(inbox, lambda e: e["type"] == "delta" and e["thread_id"] == tid and e["text"] == "ack-")
        assert not server.release.is_set()
        print("PASS authenticated gateway, model list, empty thread and live delta")

        # Queue edits in another app-server do not touch the rollout or its
        # updatedAt. Wait for a settled snapshot, then rely on WS alone.
        wait_for_event(inbox, lambda e: e["type"] == "snapshot" and any(
            i["text"] == "ack-" for i in e["data"]["items"]))
        reverse = await peer.call("thread/queue/add", {
            "threadId": tid, "clientUserMessageId": str(uuid4()),
            "input": [{"type": "text", "text": "reverse"}],
        })
        qid = reverse["queuedSubmission"]["id"]
        added = wait_for_event(inbox, lambda e: e["type"] == "snapshot" and e["data"]["queue"])["data"]
        assert added["queue"] == [{"id": qid, "text": "reverse"}]
        await peer.call("thread/queue/delete", {"threadId": tid, "queuedSubmissionId": qid})
        removed = wait_for_event(inbox, lambda e: e["type"] == "snapshot" and not e["data"]["queue"])["data"]
        assert removed["thread"]["sync_seq"] > added["thread"]["sync_seq"]
        print("PASS WebSocket observes independent peer queue additions and removals")

        active = request(client, "GET", path)["steer_turn_id"]
        assert active
        stale = client.post(path + "/send", json={"text": "stale", "mode": "steer",
                            "expected_turn_id": str(uuid4()), "request_id": str(uuid4())})
        assert stale.status_code == 409
        send(client, path, "direct", "steer", expected_turn_id=active)
        confirmed = request(client, "GET", path)
        assert not confirmed["queue"] and confirmed["steer_turn_id"] == active
        print("PASS direct in-turn input without queuing and stale-turn rejection")

        send(client, path, "discard", "queue")
        queued = request(client, "GET", path)["queue"]
        assert len(queued) == 1 and queued[0]["text"] == "discard"
        request(client, "DELETE", f"{path}/queue/{queued[0]['id']}")
        send(client, path, "steer-now", "queue")
        steer = request(client, "GET", path)["queue"]
        request(client, "POST", f"{path}/queue/{steer[0]['id']}/start")
        assert not request(client, "GET", path)["queue"]
        send(client, path, "next", "queue")
        server.release.set()
        complete = wait_for_snapshot(client, path, lambda s:
            s["thread"]["status"] == "idle" and not s["queue"] and len(s["items"]) >= 6)
        assert [i["text"] for i in complete["items"] if i["role"] in ("user", "assistant")] == [
            "first", "direct", "steer-now", "ack-local", "next", "ack-local"]
        assert complete["telemetry"]["output"] > 0
        turns = await peer.call("thread/turns/list", {"threadId": tid, "itemsView": "full"})
        assert [t["status"] for t in turns["data"]] == ["completed", "completed"]
        print("PASS cancellation, steer-now, queue auto-dispatch, usage and peer history")

    with connected(client) as (ws, inbox):
        ws.send_json({"type": "watch", "thread_id": tid})
        restored = wait_for_event(inbox, lambda e: e["type"] == "snapshot")["data"]
        assert restored["thread"]["id"] == tid and restored["items"] == complete["items"]
        assert restored["thread"]["sync_seq"] >= complete["thread"]["sync_seq"]
        server.release.clear()
        server.started.clear()
        send(client, path, "pause")
        assert server.started.wait(10)
        request(client, "POST", path + "/interrupt")
        wait_for_snapshot(client, path, lambda s: s["thread"]["status"] == "paused")
        server.release.set()
        print("PASS WebSocket reconnection, history reconciliation, interrupt and pause state")

    # A separate client must be able to resume the *same* mobile thread, even
    # after interruption. The gateway reaps its idle writer asynchronously.
    from app.codex.transport import TransportError

    deadline = time.monotonic() + 10
    while True:
        await asyncio.sleep(.4)
        try:
            resumed = await peer.call("thread/resume", {"threadId": tid, "excludeTurns": True})
            break
        except TransportError as exc:
            if exc.code != "active_writer" or time.monotonic() > deadline:
                raise
    assert resumed["thread"]["id"] == tid
    assert resumed["thread"]["canAcceptDirectInput"]
    before = request(client, "GET", path)["thread"]
    assert before["status"] == "paused", "The interrupted turn must not bounce back to running"
    print("PASS mobile writer released automatically, peer resumed the same thread")

    # Simulate a phone sleeping for an entire turn. Wait only on the peer so
    # the gateway never sees the intermediate external/running state.
    turn = await peer.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": "fast"}]})
    deadline = time.monotonic() + 10
    while True:
        await asyncio.sleep(.15)
        latest = await peer.call("thread/turns/list", {"threadId": tid, "limit": 1})
        last = latest["data"][0]
        if last["id"] == turn["turn"]["id"] and last["status"] == "completed":
            break
        assert time.monotonic() < deadline, "Peer did not complete its turn"
    after = request(client, "GET", path)
    assert after["thread"]["status"] == "idle", "A new completed turn must clear the old pause"
    assert after["thread"]["sync_seq"] > before["sync_seq"]
    assert [i["text"] for i in after["items"][-2:]] == ["fast", "ack-local"]
    print("PASS pause survived release, then cleared for a completed peer turn between polls")

    # A second independent app-server now owns a turn. The phone must never
    # resume this busy thread, yet its queue is shared with the current writer.
    server.release.clear()
    server.started.clear()
    did = desktop["id"]
    path = f"{threads}/{did}"
    await peer.call("turn/start", {"threadId": did, "input": [{"type": "text", "text": "peer"}]})
    assert server.started.wait(10)
    busy = wait_for_snapshot(client, path, lambda s: s["thread"]["status"] == "external")
    assert not busy["steer_turn_id"] and not busy["writer_held"]
    attempt = client.post(path + "/send", json={"text": "blocked", "request_id": str(uuid4())})
    assert attempt.status_code == 409 and client.post(path + "/interrupt").status_code == 409
    send(client, path, "phone", "queue")
    assert len((await peer.call("thread/queue/list", {"threadId": did}))["data"]) == 1
    server.release.set()
    complete = wait_for_snapshot(client, path, lambda s:
        s["thread"]["status"] == "idle" and not s["queue"] and len(s["items"]) >= 4)
    assert [i["text"] for i in complete["items"] if i["role"] == "user"] == ["peer", "phone"]
    print("PASS peer-owned turn, write conflict protection, phone queue and peer auto-dispatch")

    # An open peer can hold the writer even when the turn is over. A failed
    # send must never become a queue entry or block the next explicit attempt.
    locked = client.post(path + "/send", json={"text": "locked", "request_id": str(uuid4())})
    assert locked.status_code == 409
    idle = request(client, "GET", path)
    assert idle["writer_held"] and idle["thread"]["status"] == "idle" and not idle["queue"]
    print("PASS idle desktop writer is distinct from an active turn and never auto-queues")
    await peer.close()
    from app.codex.activity import Activity
    # Move the gateway off the local rollout fast path, just like a compressed
    # or temporarily unavailable file. Verify real RPC metadata and resumption.
    with patch("app.codex.service.inspect_activity", return_value=Activity()):
        send(client, path, "resume")
    resumed = wait_for_snapshot(client, path, lambda s:
        s["thread"]["status"] == "idle" and len(s["items"]) >= 6)
    assert [i["text"] for i in resumed["items"] if i["role"] == "user"] == ["peer", "phone", "resume"]
    print("PASS gateway resumption after peer release, preserving the original thread")

    for external in (False, True):
        if external:
            thread = (await peer.call("thread/start", {
                "cwd": str(cwd), "historyMode": "paginated", "sandbox": "read-only",
            }))["thread"]
        else:
            thread = request(client, "POST", threads, project_id="", model=model)
        tid = thread["id"]
        path = f"{threads}/{tid}"
        server.release.clear()
        server.started.clear()
        server.ask.set()
        if external:
            await peer.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": "ask"}]})
        else:
            send(client, path, "ask")
        assert server.started.wait(10)
        with connected(client) as (ws, inbox):
            if external:
                # No history watch on this thread. A phone browsing the library
                # should receive its questions without the transcript.
                ws.send_json({"type": "watch", "thread_id": "", "observe_questions": True})
                event = wait_for_event(inbox, lambda e: e["type"] == "background_questions" and e["data"])
                background = next(p for p in event["data"] if p["thread_id"] == tid)
                assert "items" not in background and background["thread_title"]
                print("PASS recent other desktop thread noticed without relaying its history")
            ws.send_json({"type": "watch", "thread_id": tid, "questions_only": external})
            event = wait_for_event(inbox, lambda e:
                e["type"] == ("thread_questions" if external else "snapshot") and e["data"]["questions"])
            if external:
                assert set(event["data"]) == {"thread_id", "questions"}
            prompt = event["data"]["questions"][0]
            if external:
                assert prompt["id"] == background["id"]
            assert len(prompt["questions"]) == 2 and prompt["external"] == external
            assert prompt["questions"][0]["options"][1]["label"] == "Option B"
            answer_path = path + "/questions/" + prompt["id"]
            fields = dict(answers=["Option B", "mobile input"], delivery="queue" if external else "reply",
                          request_id=str(uuid4()))
            request(client, "POST", answer_path, **fields)
            request(client, "POST", answer_path, **fields)
            assert client.post(answer_path, json={**fields, "request_id": str(uuid4())}).status_code == 409
            if external:
                assert len((await peer.call("thread/queue/list", {"threadId": tid}))["data"]) == 1
            server.release.set()
            done = wait_for_snapshot(client, path, lambda s:
                s["thread"]["status"] == "idle" and not s["queue"] and not s["questions"]
                and any(i["role"] == "user" and "mobile input" in i["text"] for i in s["items"]))
            history = (await peer.call("thread/turns/list", {"threadId": tid, "itemsView": "full"}))["data"]
            matching = [p["text"] for t in history for i in t["items"] if i["type"] == "userMessage"
                        for p in i["content"] if "questionItemId" in p.get("text", "")]
            assert len(matching) == 1 and "Option B" in matching[0] and "mobile input" in matching[0]
            assert not any("questionItemId" in i["text"] for i in done["items"])
            print("PASS desktop question, background watch and queued reply" if external
                  else "PASS phone question, explicit multi-answer, live steer and deduplication")


async def smoke(server, cwd):
    from app import main
    from app.codex import catalog
    from app.codex.transport import CodexTransport
    from app.config import SettingsModel, save_settings

    save_settings(SettingsModel(prevent_sleep=False, codex_sandbox="read-only"))

    async def ignore(*args):
        pass

    peer = CodexTransport(ignore)
    with (
        patch.object(catalog, "standalone_root", return_value=cwd / "standalone"),
        patch.object(main, "set_prevent_sleep"),
        patch.object(main, "ensure_dpi_awareness"),
        TestClient(main.app, client=("127.0.0.1", 50000)) as client,
    ):
        try:
            await exercise(client, server, peer, cwd)
        finally:
            server.release.set()
            await peer.close()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions are required for this smoke test.")
    with isolated() as (home, project), mock(home) as fixture:
        asyncio.run(smoke(fixture, project))
