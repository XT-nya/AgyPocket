"""Desktop-only task index on isolated profiles, including stale and hidden data."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app import desktop_board as module
from app.agents import registry
from app.codex import relay
from app.codex.service import Service
from app.config import SettingsModel


@pytest.fixture
def source(isolated_env, monkeypatch):
    monkeypatch.setattr(module, "list_antigravity_projects", lambda: {"projects": [
        dict(id="p", name="Design", primary_folder=str(isolated_env))]})
    monkeypatch.setattr(module.bridge_client, "get_status", AsyncMock(return_value={
        "sidecar_running": True, "agentapi_available": True, "detail": "private-bridge-info"}))
    monkeypatch.setattr(module.approval_manager, "list_pending", lambda: [
        {"conversation_id": "a", "tool_args": "private-tool"}])
    path = isolated_env / "sessions.json"
    rows = [
        dict(id="test", title="任务", agy_conversation_id="a", project_id="p", updated_at=time.time(),
             active_model="fast", app_status="running",
             messages=[dict(role="assistant", content="公开文字", thought="private-thinking"),
                       dict(role="system", content="private-system")]),
        dict(id="other", title="旧任务", app_status="running", updated_at=time.time() - 3600,
             messages=[dict(role="assistant", content="hidden-preview")]),
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def test_desktop_index_private_idle_and_readonly(source, monkeypatch):
    board = module.Board()
    before = source.read_bytes()
    data = asyncio.run(board.read({"source": "agy", "id": "test"}, None, False))
    assert len(data["rows"]) == 2
    one, two = data["rows"]
    assert one["preview"] == "公开文字" and two["status"] == "unknown"
    assert one["project"] == "Design" and one["model"] == "fast" and one["approvals"] == 1
    assert one["status"] == "running" and one["project_id"] == "p"
    assert "private-" not in json.dumps(data) and "hidden-preview" not in json.dumps(data)
    assert [s["state"] for s in data["sources"]] == ["ok", "disabled"]
    assert before == source.read_bytes()
    monkeypatch.setattr(module, "_agy_read", lambda _: pytest.fail("Unchanged file was parsed again"))
    monkeypatch.setattr(module.live_coordinator, "is_paused", lambda sid: sid == "test")
    cached = asyncio.run(board.read({"source": "agy", "id": "other"}, None, False))
    assert cached["rows"][0]["status"] == "paused"
    assert not cached["rows"][0].get("preview") and cached["rows"][1]["preview"] == "hidden-preview"
    assert before == source.read_bytes()


def test_provider_failure_does_not_hide_other_agents(source):
    key = registry.save("", "Echo", [])
    sdk = registry.link(key)
    sdk.request(dict(v=1, op="hello", capabilities=[]))
    sdk.request(dict(v=1, op="session", thread="test", title="other", project="Design", status="idle"))
    sdk.request(dict(v=1, op="message", thread="test", role="assistant", id="reply", text="visible for Echo"))
    # A stale cache and invalid Codex process must not affect the custom link.
    source.write_bytes(b"broken")
    service = SimpleNamespace(lifecycle=asyncio.Lock(), users=0, idle_job=True, closed=False,
                              catalog=SimpleNamespace(refresh=AsyncMock(side_effect=OSError("confidential path"))))
    data = asyncio.run(module.Board().read(dict(source=key, id="test"), service, True))
    assert len(data["rows"]) == 1 and data["rows"][0]["preview"] == "visible for Echo"
    assert [s["state"] for s in data["sources"]] == ["error", "error", "ok"]
    assert "confidential" not in json.dumps(data) and source.read_bytes() == b"broken"
    sdk.enable(False)
    assert not asyncio.run(module.Board().read({}, None, False))["rows"]


def test_codex_uses_exact_turn_and_only_public_text(source, monkeypatch):
    async def exercise():
        service = Service(SettingsModel())
        tid, turn = str(uuid4()), str(uuid4())
        port = relay.setup()
        with port.db(write=True) as db:
            db.execute("INSERT INTO live VALUES(?,?,'hook',?,1)", (tid, turn, int(time.time())))
        relay.send(tid, turn, str(uuid4()), "private-addition")
        service.catalog.remember(dict(id=tid, name="official", updatedAt=int(time.time()), cwd=str(source.parent)))
        monkeypatch.setattr(service.catalog, "refresh", AsyncMock())
        monkeypatch.setattr(service, "background_questions", AsyncMock(return_value=[dict(thread_id=tid, kind="async")]))
        monkeypatch.setattr(service, "queue", AsyncMock(return_value=[{"input": "private-input"}]))
        monkeypatch.setattr(service.approvals, "list", lambda: [{"thread_id": tid, "detail": "private-approval"}])
        current = dict(status="interrupted", completedAt=None, startedAt=int(time.time()) - 30, id=turn)

        async def rpc(method, params, **kwargs):
            assert params["threadId"] == tid
            if method == "thread/turns/list":
                assert params["itemsView"] == "notLoaded" and params["limit"] == 1
                return {"data": [current]}
            assert method == "thread/items/list" and params["deferOutput"]["commandExecution"]
            return {"data": [
                {"item": {"type": "commandExecution", "id": "x", "text": "private-tool"}},
                {"item": {"type": "agentMessage", "id": "z", "text": "private-message", "moderation": {"moderated": True}}}
            ]}
        monkeypatch.setattr(service.rpc, "call", rpc)
        try:
            board = module.Board()
            selected = dict(source="codex", id=tid)
            data = await board.read(selected, service, True)
            found = next(row for row in data["rows"] if row["id"] == tid)
            assert found["status"] == "external" and found["hooked"]
            assert found["preview"] == "［此消息已隐藏］"
            assert found["pending"] == found["queued"] == found["approvals"] == found["questions"] == 1
            assert "private-" not in json.dumps(data)
            current.update(id=str(uuid4()))
            stale = await board.read(selected, service, True)
            assert not next(r for r in stale["rows"] if r["id"] == tid)["hooked"]
            current.update(status="completed", completedAt=int(time.time()))
            completed = await board.read(selected, service, True)
            assert next(r for r in completed["rows"] if r["id"] == tid)["status"] == "idle"
        finally:
            await service.close()
    asyncio.run(exercise())


def test_board_has_no_network_controls(client):
    auth = client.post("/api/auth/setup", json={"passphrase": uuid4().hex}).json()
    for name in ("board", "board_open", "agents_codex", "agents_save"):
        assert client.post("/api/" + name, headers={"X-CSRF-Token": auth["csrf_token"]}, json={}).status_code in (404, 405)
