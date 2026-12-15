from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.agy import local_sync


def _make_fake_agy_root(root: Path) -> tuple[str, Path]:
    conv_id = "conv-local-111122223333"
    sub_id = "conv-sub-9999"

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
            parent_conversation_id TEXT NOT NULL DEFAULT ''
        )
        """
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
        (
            conv_id,
            "远程终端测试会话",
            4,
            "2026-11-24 07:34:06.2707703+00:00",
            '["file:///d%3A/SampleWorkspace"]',
            "",
        ),
    )
    # Subagent conversation must be filtered out
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
        (
            sub_id,
            "内部子智能体",
            2,
            "2026-11-24 07:34:06+00:00",
            '["file:///d%3A/SampleWorkspace"]',
            conv_id,
        ),
    )
    con.commit()
    con.close()

    logs_dir = root / "brain" / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    t_path = logs_dir / "transcript.jsonl"
    f_path = logs_dir / "transcript_full.jsonl"

    lines = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-11-24T07:00:00Z",
            "content": "<USER_REQUEST>\n帮我看下文件\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-24T07:00:02Z",
            "thinking": "Checking directory first.",
            "tool_calls": [{"name": "run_command", "arguments": {"cmd": "dir"}}],
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-24T07:00:04Z",
            "content": "truncated preview...",
            "truncated_fields": ["content"],
        },
    ]
    full_lines = [
        lines[0],
        lines[1],
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-24T07:00:04Z",
            "content": "完整回复内容：目录检查完成，共 3 个文件。",
        },
    ]
    t_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    f_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in full_lines) + "\n", encoding="utf-8")
    return conv_id, t_path


def test_align_pull_and_zero_reparse_caching(isolated_env: Path, tmp_path: Path, monkeypatch):
    agy_root = tmp_path / "fake_agy"
    agy_root.mkdir(parents=True, exist_ok=True)
    conv_id, t_path = _make_fake_agy_root(agy_root)

    monkeypatch.setattr(local_sync, "get_default_antigravity_roots", lambda: [agy_root])

    # 1. Align with empty client cache -> marked "new"
    a1 = local_sync.align_local_sessions({})
    assert a1["counts"] == {"total": 1, "new": 1, "needs_update": 0, "up_to_date": 0}
    item = a1["items"][0]
    assert item["conversation_id"] == conv_id
    assert item["status"] == "new"
    fp1 = item["fingerprint"]

    # 2. Pull once -> parses transcript, loads truncated content from transcript_full, persists to sessions.json
    p1 = local_sync.pull_local_sessions([conv_id], {})
    assert p1["parsed_count"] == 1
    assert p1["cache_hit_count"] == 0
    msgs = p1["synced_sessions"][0]["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "帮我看下文件"
    assert msgs[1]["role"] == "assistant"
    assert "完整回复内容" in msgs[1]["content"]
    assert "Checking directory first." in msgs[1]["thought"]
    assert msgs[1]["cards"][0]["cardType"] == "core.tool-call"

    # 3. Align with client fingerprint matching -> up_to_date & server_cached
    a2 = local_sync.align_local_sessions({conv_id: fp1})
    assert a2["counts"] == {"total": 1, "new": 0, "needs_update": 0, "up_to_date": 1}
    assert a2["items"][0]["server_cached"] is True

    # 4. Pull forced from another device when server cache already matches -> 0 parses (cache hit!)
    p2 = local_sync.pull_local_sessions([conv_id], {})
    assert p2["parsed_count"] == 0
    assert p2["cache_hit_count"] == 1

    # 5. Append a new turn to transcript.jsonl -> align detects needs_update -> incremental pull updates
    with t_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 3,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-24T07:05:00Z",
                    "content": "<USER_REQUEST>\n继续下一步\n</USER_REQUEST>",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    st = t_path.stat()
    os.utime(t_path, (st.st_atime, st.st_mtime + 5))

    a3 = local_sync.align_local_sessions({conv_id: fp1})
    assert a3["counts"]["needs_update"] == 1
    p3 = local_sync.pull_local_sessions([conv_id], {conv_id: fp1})
    assert p3["parsed_count"] == 1
    assert len(p3["synced_sessions"][0]["messages"]) == 3


def test_sync_endpoints_and_pwa_headers(client: TestClient, tmp_path: Path, monkeypatch):
    agy_root = tmp_path / "fake_agy_api"
    agy_root.mkdir(parents=True, exist_ok=True)
    conv_id, _ = _make_fake_agy_root(agy_root)
    monkeypatch.setattr(local_sync, "get_default_antigravity_roots", lambda: [agy_root])

    assert client.post("/api/auth/setup", json={"passphrase": "StrongPassword123"}).status_code == 200
    csrf = client.cookies.get("agypocket_csrf")

    r_align = client.post(
        "/api/sync/local/align",
        json={"client_fingerprints": {}},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_align.status_code == 200
    assert r_align.json()["counts"]["new"] == 1

    r_pull = client.post(
        "/api/sync/local/pull",
        json={"conversation_ids": [conv_id], "client_fingerprints": {}},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_pull.status_code == 200
    assert len(r_pull.json()["synced_sessions"]) == 1

    # Check PWA manifest & service worker headers
    r_man = client.get("/manifest.json")
    assert r_man.status_code == 200
    assert "application/manifest+json" in r_man.headers["content-type"]

    r_sw = client.get("/sw.js")
    assert r_sw.status_code == 200
    assert r_sw.headers.get("cache-control") == "no-cache"
    assert r_sw.headers.get("service-worker-allowed") == "/"


def test_media_sticker_and_file_link_rewriting(isolated_env: Path, tmp_path: Path, monkeypatch):
    from urllib.parse import quote
    from app.agy import media

    agy_root = tmp_path / "fake_agy_media"
    conv_id = "conv-media-test"
    brain_dir = agy_root / "brain" / conv_id
    logs_dir = brain_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    sticker_dir = tmp_path / "stickers"
    sticker_dir.mkdir(parents=True, exist_ok=True)
    sticker_file = sticker_dir / "10_流口水_🤤.png"
    sticker_file.write_bytes(b"pngdata")
    neko_file = sticker_dir / "all-checks-pass.webp"
    neko_file.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    jimi_file = sticker_dir / "jimi-start.webp"
    jimi_file.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")

    shot = brain_dir / "用户截图.png"
    shot.write_bytes(b"shotdata")
    artifact = brain_dir / "产物图.png"
    artifact.write_bytes(b"artifactdata")
    notes = brain_dir / "notes.md"
    notes.write_text("line1\nline2\n", encoding="utf-8")

    monkeypatch.setattr(local_sync, "get_default_antigravity_roots", lambda: [agy_root])
    monkeypatch.setattr(local_sync, "get_allowed_media_roots", lambda: [agy_root / "brain", sticker_dir])
    monkeypatch.setattr(
        local_sync,
        "load_sticker_map",
        lambda: {
            "流口水": sticker_file,
            "测试全绿通过": neko_file,
            "吉米启动！": jimi_file,
        },
    )
    monkeypatch.setattr(media, "get_allowed_media_roots", lambda: [agy_root / "brain", sticker_dir])

    t_path = logs_dir / "transcript.jsonl"
    lines = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-11-24T08:00:00Z",
            "content": "<USER_REQUEST>\n看下这张图 :流口水: [表情: 吉米启动]\n</USER_REQUEST>",
            "media": [
                {"uri": shot.as_uri(), "mime_type": "image/png"},
                {"uri": str(notes), "mime_type": "text/markdown"},
            ],
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-24T08:00:05Z",
            "content": (
                f"![生成结果]({artifact.as_uri()})\n"
                f"请查看 [notes.md]({notes.as_uri()}#L10-L20) 与 :流口水:\n"
                "[表情: 测试全绿通过]\n"
                "[表情：测试全绿通过](https://example.com/ignored.webp)\n"
                "占位符保持原样：[表情: 描述] [表情: ...]\n"
                "代码块内保留 `:流口水:` 和 `[表情: 测试全绿通过]` 不替换。\n"
                "```\n:流口水:\n[表情: 测试全绿通过]\n```"
            ),
        },
    ]
    t_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

    aligned = local_sync.align_local_sessions({})
    assert aligned["items"][0]["fingerprint"].startswith("v6:")

    pulled = local_sync.pull_local_sessions([conv_id], {})
    msgs = pulled["synced_sessions"][0]["messages"]
    assert len(msgs) == 2

    user_content = msgs[0]["content"]
    assert f"![附件图片](/api/media?path={quote(str(shot.resolve()), safe='')})" in user_content
    assert f"[notes.md](/api/media?path={quote(str(notes.resolve()), safe='')}&download=1)" in user_content
    assert f"![agy-meme · 流口水](/api/media?path={quote(str(sticker_file.resolve()), safe='')})" in user_content
    assert f"![agy-meme · 吉米启动](/api/media?path={quote(str(jimi_file.resolve()), safe='')})" in user_content

    ai_content = msgs[1]["content"]
    assert f"![生成结果](/api/media?path={quote(str(artifact.resolve()), safe='')})" in ai_content
    assert f"[notes.md#L10-L20](/api/media?path={quote(str(notes.resolve()), safe='')}&download=1)" in ai_content
    assert f"![agy-meme · 流口水](/api/media?path={quote(str(sticker_file.resolve()), safe='')})" in ai_content
    assert ai_content.count(f"![agy-meme · 测试全绿通过](/api/media?path={quote(str(neko_file.resolve()), safe='')})") == 2
    assert "[表情: 描述]" in ai_content
    assert "[表情: ...]" in ai_content
    assert "`:流口水:`" in ai_content
    assert "`[表情: 测试全绿通过]`" in ai_content
    assert "```\n:流口水:\n[表情: 测试全绿通过]\n```" in ai_content


def test_parse_agentapi_system_message_and_filter_noise(isolated_env: Path, tmp_path: Path):
    logs_dir = tmp_path / "brain" / "conv-sys" / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    t_path = logs_dir / "transcript.jsonl"
    f_path = logs_dir / "transcript_full.jsonl"

    lines = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-11-25T10:00:00Z",
            "content": "<USER_REQUEST>\n第一轮消息\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-25T10:00:02Z",
            "content": "收到第一轮",
        },
        # Internal noise 1: Reminder
        {
            "step_index": 2,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-11-25T10:00:03Z",
            "content": "<SYSTEM_MESSAGE>\nReminder: work efficiently.\n</SYSTEM_MESSAGE>",
        },
        # Internal noise 2: Subagent message (sender != system)
        {
            "step_index": 3,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-11-25T10:00:04Z",
            "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=1 sender=abc/task-6 priority=MESSAGE_PRIORITY_HIGH content=subagent done\n</SYSTEM_MESSAGE>",
        },
        # Internal noise 3: Low priority or [Notice
        {
            "step_index": 4,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-11-25T10:00:05Z",
            "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2 sender=system priority=MESSAGE_PRIORITY_LOW content=low notice\n</SYSTEM_MESSAGE>",
        },
        {
            "step_index": 5,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-11-25T10:00:06Z",
            "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=3 sender=system priority=MESSAGE_PRIORITY_HIGH content=[Notice: tool finished]\n</SYSTEM_MESSAGE>",
        },
        # Valid multi-line user follow-up via agentapi send-message (truncated in transcript.jsonl)
        {
            "step_index": 6,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-11-25T10:01:00Z",
            "content": "truncated...",
            "truncated_fields": ["content"],
        },
        {
            "step_index": 7,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-25T10:01:05Z",
            "content": "第二轮回复完成",
        },
    ]
    full_lines = [
        {
            "step_index": 6,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-11-25T10:01:00Z",
            "content": (
                "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-11-25T10:01:00Z sender=system priority=MESSAGE_PRIORITY_HIGH "
                "content=第二轮手机发来的消息\n包含第二行正文\n"
                "</SYSTEM_MESSAGE>"
            ),
        }
    ]
    t_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    f_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in full_lines) + "\n", encoding="utf-8")

    msgs = local_sync.parse_transcript_messages(t_path, f_path)
    assert len(msgs) == 4
    assert [m.role for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert msgs[0].content == "第一轮消息"
    assert msgs[1].content == "收到第一轮"
    assert msgs[2].id == "agy-su-6"
    assert msgs[2].content == "第二轮手机发来的消息\n包含第二行正文"
    assert msgs[3].content == "第二轮回复完成"


def test_subagent_and_killed_never_leak_and_o1_snapshot(isolated_env: Path, tmp_path: Path, monkeypatch):
    from app.agy.sessions import session_store

    agy_root = tmp_path / "antigravity"
    agy_root.mkdir(parents=True, exist_ok=True)
    main_id = "conv-main-aaaa"
    outside_id = "conv-outside-bbbb"
    sub_id = "conv-subagent-cccc"
    killed_id = "conv-killed-dddd"

    db_path = agy_root / "conversation_summaries.db"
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
            status TEXT NOT NULL DEFAULT '',
            not_fully_idle INTEGER NOT NULL DEFAULT 0,
            killed INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    con.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (main_id, "主任务会话", 6, "2026-12-11 10:00:00+00:00", "", "", "proj-1", "CASCADE_RUN_STATUS_IDLE", 0, 0),
            (
                outside_id,
                "独立对话",
                2,
                "2026-12-11 09:00:00+00:00",
                "",
                "",
                "outside-of-project",
                "CASCADE_RUN_STATUS_IDLE",
                0,
                0,
            ),
            (sub_id, "", 4, "2026-12-11 10:01:00+00:00", "", main_id, "proj-1", "CASCADE_RUN_STATUS_IDLE", 0, 0),
            (killed_id, "已中止会话", 1, "2026-12-11 08:00:00+00:00", "", "", "proj-1", "CASCADE_RUN_STATUS_IDLE", 0, 1),
        ],
    )
    con.commit()
    con.close()

    # Write brain transcripts for ALL four — subagent & killed must still NOT leak back!
    for cid, text in [
        (main_id, "主任务输入"),
        (outside_id, "独立输入"),
        (sub_id, "子智能体内部指令"),
        (killed_id, "已杀死会话输入"),
    ]:
        logs = agy_root / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-11T10:00:00Z",
                    "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

    # Seed a stale leaked subagent into server sessions.json
    leaked_sess = session_store.upsert_synced_session(
        agy_conv_id=sub_id,
        title="反重力会话 leaked",
        workspace_dir="",
        messages=[],
        sync_fingerprint="v3:old",
        step_count=0,
        updated_at=1.0,
    )

    monkeypatch.setattr(local_sync, "get_default_antigravity_roots", lambda: [agy_root])

    aligned = local_sync.align_local_sessions({})
    ids = {item["conversation_id"] for item in aligned["items"]}
    assert ids == {main_id, outside_id}
    assert leaked_sess.id in aligned["pruned_session_ids"]
    assert session_store.find_by_agy_conversation_id(sub_id) is None

    outside_item = next(x for x in aligned["items"] if x["conversation_id"] == outside_id)
    assert outside_item["project_id"] == ""

    # Verify get_single_conversation_snapshot is O(1) and never triggers full scan_local_antigravity_index
    def _boom(*_args, **_kwargs):
        raise AssertionError("get_single_conversation_snapshot must not call full scan")

    monkeypatch.setattr(local_sync, "scan_local_antigravity_index", _boom)
    snap_idx, snap_msgs = local_sync.get_single_conversation_snapshot(main_id)
    assert snap_idx is not None
    assert snap_idx.title == "主任务会话"
    assert snap_idx.project_id == "proj-1"
    assert snap_msgs is not None and len(snap_msgs) == 1
    assert snap_msgs[0].content == "主任务输入"


def test_maa_long_turn_and_missed_stop(isolated_env, tmp_path, monkeypatch):
    import asyncio
    import time
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from app.agy import live_watcher
    from app.agy.sessions import session_store

    root = tmp_path / "antigravity"
    root.mkdir()
    cid, path = _make_fake_agy_root(root)
    with sqlite3.connect(root / "conversation_summaries.db") as db:
        db.execute("ALTER TABLE conversation_summaries ADD COLUMN status TEXT DEFAULT 'RUNNING'")
        db.execute("ALTER TABLE conversation_summaries ADD COLUMN not_fully_idle INTEGER DEFAULT 1")
    monkeypatch.setattr(local_sync, "get_default_antigravity_roots", lambda: [root])
    monkeypatch.setattr(live_watcher, "read_conversation_telemetry", lambda _: {})
    broadcast = AsyncMock()
    monkeypatch.setattr(live_watcher.approval_manager, "broadcast", broadcast)
    start = int(time.time()) - 1500
    target = r"D:\目录\截图.png"
    calls = [{"name": "read_file", "args": {"Path": json.dumps(target)}}]
    rows = []

    def add(seconds, typ="PLANNER_RESPONSE", status="DONE", **fields):
        rows.append(dict(type=typ, step_index=len(rows), status=status,
                         created_at=datetime.fromtimestamp(start + seconds, timezone.utc).isoformat(), **fields))
        path.write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf8")

    add(0, "USER_INPUT", content="检查")
    add(2, thinking="开始", tool_calls=calls)
    add(5, "GENERIC", "RUNNING")
    add(12, content="第一段")
    add(1498, tool_calls=calls * 22)
    sess = local_sync.pull_local_sessions([cid])["synced_sessions"][0]
    assert sess["app_status"] == "running"
    assert sess["messages"][-1]["status"] == "streaming"
    watcher = live_watcher.DesktopLiveCoordinator()
    watcher._active_sessions.add(sess["id"])
    add(1500, content="完成")
    assert asyncio.run(watcher._sync_once(sess["id"], cid)) == "idle"
    saved = session_store.get_session(sess["id"])
    assert saved.app_status == "idle" and not watcher.is_running(saved.id)
    reply = saved.messages[-1]
    assert reply.status == "done" and reply.work_duration_sec == 1500
    assert reply.started_at == start and reply.finished_at == start + 1500
    assert reply.step_count == 5 and reply.tool_count == 23
    assert reply.content == "第一段\n\n完成"
    assert reply.cards[0]["data"]["args"]["Path"] == target
    assert target in reply.cards[0]["data"]["summary"]
    assert len(reply.cards) == 21
    first, progress, second, final = reply.timeline
    assert first["duration_sec"] == 12 and first["step_count"] == 2
    assert progress["is_intermediate"] and not final["is_intermediate"]
    assert len(second["cards"]) == 22 and second["duration_sec"] == 1488
    events = [call.args[0] for call in broadcast.call_args_list]
    assert [e["type"] for e in events] == ["session_synced", "run_done"]
    assert events[0]["session"]["messages"][-1]["timeline"] == reply.timeline
    assert events[-1]["app_status"] == "idle"
    add(1501, "GENERIC", "RUNNING")
    assert asyncio.run(watcher._sync_once(saved.id, cid)) == "running"
    assert asyncio.run(watcher._sync_once(saved.id, cid, force_idle=True)) == "idle"
    assert asyncio.run(watcher._sync_once(saved.id, cid)) == "idle"
    assert reply.timeline[1]["is_intermediate"] is True
    assert reply.timeline[-1]["is_intermediate"] is False
    add(1502, "GENERIC", "RUNNING")
    assert local_sync.get_single_conversation_snapshot(cid)[0].app_status == "running"
    monkeypatch.setattr(time, "time", lambda: start + 1900)
    assert local_sync.get_single_conversation_snapshot(cid)[0].app_status == "idle"

