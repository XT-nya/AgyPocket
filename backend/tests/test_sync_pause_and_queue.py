from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app.agy import live_watcher, local_sync
from app.agy.sessions import session_store
from app.config import get_or_create_hook_secret


def test_pending_bubbles_use_distinct_steps_and_stay_before_later_responses():
    coord = live_watcher.DesktopLiveCoordinator()
    content = "x" * 50
    def pending(key, text):
        msg = live_watcher.ChatMessage(id=key, role="user", timestamp=20, content=text)
        return live_watcher.PendingUserMessage(key, text, msg, 20)
    first, second, third = pending("1", content), pending("2", content), pending("3", content + "!")
    native = [live_watcher.ChatMessage(id="u", role="user", timestamp=20, content=content),
              live_watcher.ChatMessage(id="r", role="assistant", timestamp=25, content="done")]
    rest = coord._unmatched([first, second, third], native)
    assert coord._unmatched(rest, native) == [second, third]
    assert [x.id for x in coord._merge_pending(native, rest)] == ["u", "2", "3", "r"]


def _seed_running_conversation(root: Path, conv_id: str = "conv-sync-test-1") -> Path:
    db_path = root / "conversation_summaries.db"
    con = sqlite3.connect(db_path)
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            step_count INTEGER NOT NULL DEFAULT 0,
            last_modified_time TEXT NOT NULL DEFAULT '',
            workspace_uris TEXT NOT NULL DEFAULT '',
            parent_conversation_id TEXT NOT NULL DEFAULT '',
            project_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'RUNNING',
            not_fully_idle INTEGER NOT NULL DEFAULT 1,
            killed INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (conv_id, "同步测试会话", 2, datetime.now(timezone.utc).isoformat(), "", "", "proj-1", "RUNNING", 1, 0),
    )
    con.commit()
    con.close()

    logs_dir = root / "brain" / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    t_path = logs_dir / "transcript.jsonl"
    now_iso = datetime.now(timezone.utc).isoformat()
    rows = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": now_iso,
            "content": "<USER_REQUEST>\n帮我跑一个长任务\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": now_iso,
            "status": "RUNNING",
            "thinking": "Working...",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo hi"}}],
        },
    ]
    t_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return t_path


def test_pause_anti_bounce_hook_termination_and_subsequent_turn(isolated_env: Path, tmp_path: Path, monkeypatch):
    root = tmp_path / "antigravity"
    root.mkdir()
    conv_id = "conv-pause-test-1"
    t_path = _seed_running_conversation(root, conv_id)

    monkeypatch.setattr(local_sync, "get_default_antigravity_roots", lambda: [root])
    monkeypatch.setattr(live_watcher, "read_conversation_telemetry", lambda _: {})
    broadcast = AsyncMock()
    monkeypatch.setattr(live_watcher.approval_manager, "broadcast", broadcast)

    pulled = local_sync.pull_local_sessions([conv_id])["synced_sessions"][0]
    sid = pulled["id"]
    assert pulled["app_status"] == "running"

    coord = live_watcher.DesktopLiveCoordinator()
    coord._active_sessions.add(sid)

    # Queue a message while running; pausing must NOT auto-send it
    q_res = asyncio.run(coord.queue_message(sid, "等会儿再发", queue_id="q-keep-1"))
    assert q_res["queued"] is True
    assert len(coord.get_queue(sid)) == 1

    # Pause the session
    p_res = asyncio.run(coord.request_pause(sid))
    assert p_res["ok"] is True
    assert p_res["paused"] is True
    assert coord.is_running(sid) is False
    assert coord.is_paused(sid) is True

    # Even if transcript gets one more winding-down line while paused, status must NOT bounce back to running
    with t_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            + "\n"
        )
    idx_after_pause = local_sync.get_single_conversation_index(conv_id)
    assert idx_after_pause is not None
    assert idx_after_pause.app_status == "idle"

    # PreToolUse hook should detect pause
    assert coord.should_pause_conversation(conv_id) is True

    # PreInvocation hook mid-turn (invocationNum=1) returns strict terminate payload
    pre_inv_resp = asyncio.run(
        coord.handle_pre_invocation_hook(
            {
                "conversationId": conv_id,
                "invocationNum": 1,
                "lastUserInput": "帮我跑一个长任务",
            }
        )
    )
    assert pre_inv_resp["terminationBehavior"] == "terminate"
    assert len(pre_inv_resp["injectSteps"]) == 1

    # Stop(fullyIdle=True) settles cleanly and preserves queued message without auto-dispatch
    asyncio.run(coord.handle_hook_event("Stop", {"conversationId": conv_id, "fullyIdle": True}))
    assert len(coord.get_queue(sid)) == 1
    assert session_store.get_session(sid).app_status == "idle"

    # A brand-new desktop turn (invocationNum=0 with new prompt) clears the pause latch
    assert (
        coord.should_pause_conversation(
            conv_id,
            invocation_num=0,
            last_user_input="全新的电脑端提问",
        )
        is False
    )
    assert coord.is_paused(sid) is False


def test_queued_send_now_injects_live_without_interrupting_and_auto_flushes_on_idle(
    isolated_env: Path, tmp_path: Path, monkeypatch
):
    root = tmp_path / "antigravity"
    root.mkdir()
    conv_id = "conv-queue-live-1"
    t_path = _seed_running_conversation(root, conv_id)

    monkeypatch.setattr(local_sync, "get_default_antigravity_roots", lambda: [root])
    monkeypatch.setattr(live_watcher, "read_conversation_telemetry", lambda _: {})
    broadcast = AsyncMock()
    monkeypatch.setattr(live_watcher.approval_manager, "broadcast", broadcast)

    sent_calls: list[dict] = []

    async def fake_status():
        return {
            "sidecar_running": True,
            "supports_as_user": True,
            "supports_send_model": True,
            "bound_project_id": "proj-1",
        }

    async def fake_send_message(**kwargs):
        sent_calls.append(kwargs)
        return {"ok": True, "dispatched_as_user": True, "model": kwargs.get("model", "")}

    monkeypatch.setattr(live_watcher.bridge_client, "get_status", fake_status)
    monkeypatch.setattr(live_watcher.bridge_client, "send_message", fake_send_message)

    pulled = local_sync.pull_local_sessions([conv_id])["synced_sessions"][0]
    sid = pulled["id"]

    async def scenario():
        coord = live_watcher.DesktopLiveCoordinator()
        coord._active_sessions.add(sid)

        # Queue two messages while running
        r1 = await coord.queue_message(sid, "插队消息：不要用蜂群", queue_id="q-live-1")
        r2 = await coord.queue_message(sid, "结束后自动发这条", queue_id="q-auto-2")
        assert r1["queued"] is True and r2["queued"] is True
        assert [q["id"] for q in coord.get_queue(sid)] == ["q-live-1", "q-auto-2"]
        assert len(sent_calls) == 0

        # Click "发送" on the first queued bar -> sends immediately via --as-user without pausing!
        send_res = await coord.send_queued_now(sid, "q-live-1")
        assert send_res["ok"] is True
        assert len(sent_calls) == 1
        assert sent_calls[0]["prompt"] == "插队消息：不要用蜂群"
        assert sent_calls[0]["as_user"] is True
        assert coord.is_paused(sid) is False
        assert [q["id"] for q in coord.get_queue(sid)] == ["q-auto-2"]

        # Natural completion (PLANNER_RESPONSE with no tool calls + Stop hook) auto-flushes q-auto-2!
        with t_path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "content": "当前任务已完成。",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        await coord.handle_hook_event("Stop", {"conversationId": conv_id, "fullyIdle": True})
        await asyncio.sleep(0.3)

        assert len(sent_calls) == 2
        assert sent_calls[1]["prompt"] == "结束后自动发这条"
        assert coord.get_queue(sid) == []
        await coord.stop_all()

    asyncio.run(scenario())


def test_sync_once_delta_skips_redundant_parse_and_broadcast(isolated_env: Path, tmp_path: Path, monkeypatch):
    root = tmp_path / "antigravity"
    root.mkdir()
    conv_id = "conv-delta-skip-1"
    t_path = _seed_running_conversation(root, conv_id)

    monkeypatch.setattr(local_sync, "get_default_antigravity_roots", lambda: [root])
    monkeypatch.setattr(live_watcher, "read_conversation_telemetry", lambda _: {})
    broadcast = AsyncMock()
    monkeypatch.setattr(live_watcher.approval_manager, "broadcast", broadcast)

    pulled = local_sync.pull_local_sessions([conv_id])["synced_sessions"][0]
    sid = pulled["id"]

    parse_calls = 0
    orig_parse = local_sync.parse_transcript_messages

    def counted_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(live_watcher, "parse_transcript_messages", counted_parse)

    coord = live_watcher.DesktopLiveCoordinator()
    asyncio.run(coord._sync_once(sid, conv_id))
    assert parse_calls == 1
    first_broadcast_count = broadcast.call_count

    # Second tick with zero transcript changes must skip parse AND skip redundant WS broadcast!
    asyncio.run(coord._sync_once(sid, conv_id))
    assert parse_calls == 1
    assert broadcast.call_count == first_broadcast_count

    # Appending a new step triggers re-parse and broadcast with higher sync_seq
    with t_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "content": "增量更新到达",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    st = t_path.stat()
    os.utime(t_path, (st.st_atime, st.st_mtime + 2))

    asyncio.run(coord._sync_once(sid, conv_id))
    assert parse_calls == 2
    assert broadcast.call_count > first_broadcast_count


def test_hook_relay_pre_invocation_terminate_contract(tmp_path: Path):
    hook_script = Path(__file__).resolve().parents[2] / "plugin" / "pre_invocation.mjs"
    expected_secret = "pause-terminate-test-secret-999"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            if self.headers.get("X-AgyPocket-Hook-Secret") != expected_secret:
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            body = json.dumps(
                {
                    "ok": True,
                    "terminationBehavior": "terminate",
                    "injectSteps": [{"errorMessage": {"userMessage": "已由 AgyPocket 手机端暂停当前任务。"}}],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    try:
        rt_file = tmp_path / "agypocket_backend.json"
        rt_file.write_text(
            json.dumps({"port": srv.server_address[1], "secret": expected_secret, "pid": 1}),
            encoding="utf-8",
        )
        full_env = dict(os.environ)
        full_env["AGYPOCKET_BACKEND_RUNTIME_FILE"] = str(rt_file)
        proc = subprocess.run(
            ["node", str(hook_script), "PreInvocation"],
            input=json.dumps({"conversationId": "conv-1", "invocationNum": 2}),
            text=True,
            capture_output=True,
            env=full_env,
            timeout=5,
            check=True,
            encoding="utf-8",
        )
        out = json.loads(proc.stdout)
        # Must strictly contain only PreInvocationHookResult protojson keys (no unknown keys like "ok")
        assert set(out.keys()) == {"terminationBehavior", "injectSteps"}
        assert out["terminationBehavior"] == "terminate"
        assert out["injectSteps"][0]["errorMessage"]["userMessage"] == "已由 AgyPocket 手机端暂停当前任务。"
    finally:
        srv.shutdown()
        srv.server_close()


def test_pre_invocation_offline_and_invalid_reply_continue(tmp_path: Path):
    script = Path(__file__).resolve().parents[2] / "plugin" / "pre_invocation.mjs"
    runtime = tmp_path / "agypocket_backend.json"
    env = {**os.environ, "AGYPOCKET_BACKEND_RUNTIME_FILE": str(runtime)}

    def assert_continue():
        proc = subprocess.run(
            ["node", str(script), "PreInvocation"],
            input='{"conversationId":"conv-test"}', capture_output=True,
            env=env, timeout=5, check=True, encoding="utf-8",
        )
        assert json.loads(proc.stdout) == {}
        assert proc.stderr == ""

    assert_continue()  # no runtime
    runtime.write_text("{", encoding="utf-8")
    assert_continue()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            self.send_response(self.server.status)
            self.end_headers()
            self.wfile.write(self.server.reply)

    with HTTPServer(("127.0.0.1", 0), Handler) as srv:
        runtime.write_text(json.dumps({"port": srv.server_port, "secret": "test-only"}), encoding="utf-8")
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            cases = [(200, b'{"ok":true}'), (200, b'{'), (403, b'{"terminationBehavior":"terminate"}')]
            for srv.status, srv.reply in cases:
                assert_continue()
            assert requests == [
                ("/api/internal/hook/event", {"event": "PreInvocation", "payload": {"conversationId": "conv-test"}})
            ] * len(cases)
        finally:
            srv.shutdown()
            thread.join(timeout=2)
    assert_continue()  # stale runtime points to a closed port


def test_desktop_ws_initial_preset_and_rest_pause_queue(client: TestClient, monkeypatch):
    from app import main as main_mod
    from app.desktop.screen import FrameCapture

    assert client.post("/api/auth/setup", json={"passphrase": "StrongPassword123"}).status_code == 200
    csrf = client.cookies.get("agypocket_csrf")
    headers = {"X-CSRF-Token": csrf}

    # 1. Verify /ws/desktop?preset=fast uses "fast" on the very first frame
    seen_presets: list[str] = []

    def fake_capture(monitor_index: int = 1, preset: str = "balanced"):
        seen_presets.append(preset)
        return FrameCapture(
            jpeg_bytes=b"\xff\xd8\xff\xd9",
            width=960,
            height=540,
            monitor_left=0,
            monitor_top=0,
            monitor_width=1920,
            monitor_height=1080,
            screen_locked=False,
        )

    monkeypatch.setattr(main_mod, "capture_screen_frame", fake_capture)
    monkeypatch.setattr(main_mod, "get_system_telemetry", lambda: {"cpu_percent": 10, "ram_percent": 30})

    with client.websocket_connect("/ws/desktop?preset=fast", headers={"Origin": "http://testserver"}) as ws:
        meta = ws.receive_json()
        assert meta["type"] == "frame_meta"
        img = ws.receive_bytes()
        assert img.startswith(b"\xff\xd8")
    assert seen_presets and seen_presets[0] == "fast"

    # 2. Verify REST pause + queue + cancel + pre-tool deny while paused
    sess = session_store.create_session(title="测试队列")
    session_store.update_session(sess.id, agy_conversation_id="conv-rest-q-1", app_status="running")
    live_watcher.live_coordinator._active_sessions.add(sess.id)

    rq = client.post(
        f"/api/sessions/{sess.id}/queue",
        json={"prompt": "排队指令", "queue_id": "q-rest-1"},
        headers=headers,
    )
    assert rq.status_code == 200
    assert rq.json()["queued"] is True
    assert rq.json()["queue"][0]["id"] == "q-rest-1"

    rp = client.post(f"/api/sessions/{sess.id}/pause", headers=headers)
    assert rp.status_code == 200
    assert rp.json()["paused"] is True

    # While paused, internal PreToolUse hook returns deny immediately
    secret = get_or_create_hook_secret()
    r_hook = client.post(
        "/api/internal/hook/pre-tool",
        json={"conversationId": "conv-rest-q-1", "toolCall": {"name": "run_command", "args": {}}},
        headers={"X-AgyPocket-Hook-Secret": secret},
    )
    assert r_hook.status_code == 200
    assert r_hook.json()["decision"] == "deny"

    # Cancel queued item
    rd = client.delete(f"/api/sessions/{sess.id}/queue/q-rest-1", headers=headers)
    assert rd.status_code == 200
    assert rd.json()["queue"] == []
