"""State-machine regressions that don't require the local Codex executable."""
import asyncio
import json
import os
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.codex.activity import Activity
from app.codex.service import Service, State
from app.codex.transport import TransportError
from app.config import SettingsModel, clear_backend_runtime, get_backend_runtime_path, publish_backend_runtime


def test_cannot_replace_or_remove_another_gateway_runtime(isolated_env, monkeypatch):
    monkeypatch.setenv("AGYPOCKET_RUNTIME_DIR", str(isolated_env / "private-runtime"))
    path = get_backend_runtime_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    try:
        path.write_text(json.dumps({"pid": os.getppid()}), encoding="utf-8")
        with pytest.raises(RuntimeError):
            publish_backend_runtime(12345)
        clear_backend_runtime()
        assert json.loads(path.read_text())["pid"] == os.getppid()
    finally:
        path.unlink(missing_ok=True)


@pytest.mark.parametrize("change", [
    {"sandbox": {"type": "dangerFullAccess"}},
    {"sandbox": {"type": "workspaceWrite"}},
    {"approvalsReviewer": "auto_review"},
    {"approvalPolicy": "never"},
    {"sandbox": {}},
])
def test_requires_confirmed_restricted_sandbox_and_manual_approval(change):
    policy = {"sandbox": "read-only"}
    reply = {"sandbox": {"type": "readOnly"}, "approvalPolicy": "on-request", "approvalsReviewer": "user"}
    Service._check_policy(reply, policy)
    with pytest.raises(HTTPException, match="沙箱"):
        Service._check_policy({**reply, **change}, policy)


def test_proxy_reply_owns_only_its_turn_even_with_early_notifications():
    async def scenario():
        svc = Service(SettingsModel(codex_transport="proxy"))
        state = svc.states["t"] = State(owned=True)
        events = []

        async def simulate(method, params):
            payload = {"threadId": "t", "turn": {"id": "phone", "status": "completed"}}
            for event in ("turn/started", "turn/completed"):
                events.append(asyncio.create_task(svc.event(event, payload)))
            await asyncio.sleep(0)
            return {"turn": {"id": "phone"}}

        svc.rpc.call = simulate
        try:
            await svc._start(state, "turn/start", {})
            await asyncio.gather(*events)
            assert not state.active and state.completed == "phone"
            await svc.event("turn/started", {"threadId": "t", "turn": {"id": "desktop"}})
            assert state.external and not state.active
            assert await svc.event("item/permissions/requestApproval",
                                   {"threadId": "t", "turnId": "desktop"}, 7) is None
            with pytest.raises(HTTPException):
                await svc.interrupt("t")
        finally:
            await svc.close()

    asyncio.run(scenario())


def test_double_tap_pause_latch_and_disconnected_writer():
    async def scenario():
        svc = Service(SettingsModel())
        state = svc.states["t"] = State(owned=True)
        svc.catalog.refresh = AsyncMock()
        svc.catalog.threads["t"] = {"id": "t"}
        svc.rpc.call = AsyncMock(return_value={"turn": {"id": "first"}})
        request = dict(text="test", model="", effort="", request_id="one", mode="send")
        try:
            await asyncio.gather(svc.send("t", **request), svc.send("t", **request))
            assert svc.rpc.call.await_count == 1
            await svc.interrupt("t")
            seq = state.seq
            await svc.event("turn/started", {"threadId": "t", "turn": {"id": "first"}})
            await svc.event("item/agentMessage/delta", {"threadId": "t", "turnId": "first",
                                                       "itemId": "msg", "delta": "late"})
            assert state.status({}) == "paused" and state.seq == seq and not state.live
            await svc.event("turn/completed", {"threadId": "t", "turn": {"id": "first"}})
            await svc.event("turn/started", {"threadId": "t", "turn": {"id": "next"}})
            assert state.active == "next" and not state.paused
            await svc.event("transport/disconnected", {})
            assert not state.owned and not state.active and not svc.catalog.threads
        finally:
            await svc.close()

    asyncio.run(scenario())


def test_active_writer_is_not_retried_or_silently_queued():
    async def scenario():
        svc = Service(SettingsModel())
        state = svc.states["t"] = State()
        svc._read = AsyncMock(return_value=({"status": {"type": "idle"}}, state, Activity()))
        svc.rpc.call = AsyncMock(side_effect=TransportError("busy", "active_writer"))
        try:
            with pytest.raises(TransportError):
                await svc._resume("t", state)
            assert state.status({}) == "idle" and state.held
            svc.rpc.call.assert_awaited_once()
            assert svc.rpc.call.await_args.args[0] == "thread/resume"
        finally:
            await svc.close()

    asyncio.run(scenario())


def test_automatic_delivery_only_hands_off_a_confirmed_pre_start_writer_conflict(isolated_env):
    async def scenario():
        svc = Service(SettingsModel())
        state = svc.states["t"] = State()
        svc.catalog.refresh = AsyncMock()
        svc.catalog.threads["t"] = {"id": "t"}
        svc.rpc._experimental = True
        svc._read = AsyncMock(return_value=({}, state, Activity()))
        msg = dict(mode="auto", text="go", model="", effort="", request_id="one", expected_turn_id="last")
        writes = []
        async def call(method, params):
            if method == "thread/turns/list":
                return {"data": [{"id": "last", "status": "completed", "completedAt": 123}]}
            if method == "thread/resume":
                raise TransportError("held", "active_writer")
            writes.append(method)
            return {}
        svc.rpc.call = call
        try:
            assert await svc.send("t", **msg) == "handoff"
            assert await svc.send("t", **msg) == "handoff"
            with pytest.raises(HTTPException):
                await svc.send("t", **dict(msg, request_id="stale", expected_turn_id="wrong"))
            svc._resume = AsyncMock(side_effect=TransportError("timeout", "timeout"))
            with pytest.raises(TransportError):
                await svc.send("t", **dict(msg, request_id="two"))
            assert writes == ["thread/queue/add"]
        finally:
            await svc.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("last,expected", [
    ({"id": "t1", "status": "completed", "completedAt": 1700000000}, "send"),
    ({"id": "t1", "status": "interrupted", "completedAt": None}, "queue"),
    (None, "queue"),
])
def test_missing_rollout_verifies_metadata_before_resuming_or_explicit_queue(last, expected):
    async def scenario():
        svc = Service(SettingsModel())
        svc.rpc._experimental = True
        svc.catalog.refresh = AsyncMock()
        row = {"id": "t", "path": "unavailable.jsonl", "status": {"type": "notLoaded"}}
        svc.catalog.threads["t"] = row
        svc.catalog.raw_thread = AsyncMock(return_value=row)
        calls = []

        async def mock_rpc(method, params):
            calls.append(method)
            assert params["threadId"] == "t"
            if method == "thread/turns/list":
                assert params["itemsView"] == "notLoaded" and params["limit"] == 1
                return {"data": [last] if last else []}
            if method == "thread/resume":
                return {"thread": dict(id="t", status={"type": "idle"}, canAcceptDirectInput=True),
                        "approvalPolicy": "on-request", "approvalsReviewer": "user", "sandbox": {"type": "readOnly"}}
            if method == "turn/start":
                return {"turn": {"id": "t2"}}
            assert method == "thread/queue/add"
            return {}

        svc.rpc.call = mock_rpc
        req = dict(text="hello", model="", effort="", request_id="request")
        try:
            if expected == "send":
                await svc.send("t", mode="send", **req)
                assert calls == ["thread/turns/list", "thread/resume", "turn/start"]
            else:
                with pytest.raises(HTTPException) as refused:
                    await svc.send("t", mode="send", **req)
                assert refused.value.status_code == 409
                assert calls == ["thread/turns/list"]
                assert svc.states["t"].unverified == (last is None)
                await svc.send("t", mode="queue", **req)
                assert calls == ["thread/turns/list", "thread/turns/list", "thread/queue/add"]
        finally:
            await svc.close()

    asyncio.run(scenario())



@pytest.mark.parametrize("inferred,expected", [(True, "idle"), (False, "external")])
def test_fresh_mtime_is_not_a_running_turn(monkeypatch, inferred, expected):
    async def scenario():
        svc = Service(SettingsModel())
        row = {"id": "t", "status": {"type": "notLoaded"}}
        svc.catalog.raw_thread = AsyncMock(return_value=row)
        monkeypatch.setattr("app.codex.service.inspect_activity", lambda _: Activity(True, "fresh", inferred=inferred))
        svc._persisted_activity = AsyncMock(return_value=Activity(False, "closed:turn:1"))
        try:
            raw, state, activity = await svc._read("t")
            assert state.status(raw) == expected
            assert svc._persisted_activity.await_count == int(inferred)
            assert activity.stamp.startswith("fresh")
        finally:
            await svc.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("transport,direct,flags,turn,allowed", [
    ("stdio", True, [], "expected", False),
    ("proxy", False, [], "expected", False),
    ("proxy", True, ["waitingOnApproval"], "expected", False),
    ("proxy", True, [], "different", False),
    ("proxy", True, [], "expected", True),
    ("direct", True, [], "expected", True),
    ("direct", True, [], "different", False),
    ("direct", True, ["waitingOnApproval"], "expected", False),
])
def test_steering_another_client_requires_confirmed_live_shared_turn(transport, direct, flags, turn, allowed):
    async def scenario():
        svc = Service(SettingsModel(codex_transport=transport))
        row = {"id": "t", "path": "unavailable.jsonl", "canAcceptDirectInput": direct,
               "status": {"type": "active", "activeFlags": flags}}
        svc.catalog.threads["t"] = row
        svc.catalog.raw_thread = AsyncMock(return_value=row)
        svc.catalog.refresh = AsyncMock()
        writes = []

        async def mock_rpc(method, params):
            if method == "thread/turns/list":
                assert params["itemsView"] == "notLoaded"
                return {"data": [{"id": turn, "status": "inProgress"}]}
            writes.append((method, params))
            return {}

        svc.rpc.call = mock_rpc
        req = dict(text="phone", model="", effort="", mode="steer", request_id="id", expected_turn_id="expected")
        try:
            if allowed:
                await svc.send("t", **req)
                assert len(writes) == 1 and writes[0][0] == "turn/steer"
                assert writes[0][1]["expectedTurnId"] == "expected"
                assert not svc.states["t"].owned and not svc.states["t"].active
                with pytest.raises(HTTPException):
                    await svc.interrupt("t")
            else:
                with pytest.raises(HTTPException):
                    await svc.send("t", **req)
                assert not writes
        finally:
            await svc.close()

    asyncio.run(scenario())


def test_stale_phone_steer_is_never_downgraded_to_queue_or_a_new_turn():
    async def scenario():
        svc = Service(SettingsModel())
        svc.states["t"] = State(owned=True, active="new")
        svc.catalog.refresh = AsyncMock()
        svc.catalog.threads["t"] = {"id": "t"}
        svc.rpc.call = AsyncMock()
        try:
            with pytest.raises(HTTPException, match="原回合"):
                await svc.send("t", text="phone", model="", effort="", mode="steer",
                               request_id="id", expected_turn_id="old")
            svc.rpc.call.assert_not_awaited()
        finally:
            await svc.close()

    asyncio.run(scenario())

@pytest.mark.parametrize("outcome", ["released", "stale", "disconnected"])
def test_independent_retry_checks_latest_and_never_replays_writes(isolated_env, outcome):
    async def scenario():
        svc = Service(SettingsModel())
        state = svc.states["t"] = State()
        svc.catalog.refresh = AsyncMock()
        svc.catalog.threads["t"] = {"id": "t"}
        svc._read = AsyncMock(return_value=({}, state, Activity()))
        svc._auto_mode = AsyncMock(return_value="send")
        svc._latest = AsyncMock(return_value={"id": "tip", "completedAt": 3})
        attempts = []
        writes = []

        async def resume(tid, current):
            attempts.append(tid)
            if len(attempts) == 1:
                raise TransportError("busy", "active_writer")
            if outcome == "stale":
                svc._latest.side_effect = HTTPException(409, "changed")
            current.owned = True

        async def write(method, params):
            writes.append((method, params["clientUserMessageId"]))
            if outcome == "disconnected":
                raise TransportError("lost", "disconnected")
            return {"turn": {"id": "next"}}

        svc._resume = resume
        svc.rpc.call = write
        msg = dict(mode="auto", text="test", model="", effort="", request_id="mid", expected_turn_id="tip")
        try:
            if outcome == "released":
                assert await svc.send("t", **msg) == "send"
                assert await svc.send("t", **msg) == "send"
            else:
                with pytest.raises(HTTPException if outcome == "stale" else TransportError):
                    await svc.send("t", **msg)
            assert len(attempts) == 2
            assert writes == ([] if outcome == "stale" else [("turn/start", "mid")])
        finally:
            await svc.close()

    asyncio.run(scenario())


def test_delayed_handoff_only_starts_original_queue_head_after_positive_resume(isolated_env):
    async def scenario():
        svc = Service(SettingsModel())
        state = svc.states["t"] = State()
        svc._read = AsyncMock(return_value=({}, state, Activity()))
        item = {"id": "qid", "clientUserMessageId": "mid"}
        earlier = {"id": "first", "clientUserMessageId": "different"}
        svc.queue = AsyncMock(side_effect=[[earlier, item], [item], [item], [], [item], [item]])
        svc._latest = AsyncMock(return_value={"id": "tip", "completedAt": 1})
        svc._resume = AsyncMock(side_effect=[TransportError("held", "active_writer"), None, None])
        svc._start = AsyncMock()
        check = lambda: svc._collect_handoff("t", "qid", "mid", "tip")
        try:
            assert not await check()  # keep monitoring behind an earlier submission
            assert not await check()  # desktop still owns the writer
            assert await check()  # queue consumed during resume
            svc._start.assert_not_awaited()
            assert await check()
            svc._start.assert_awaited_once_with(state, "thread/queue/start",
                                                {"threadId": "t", "queuedSubmissionId": "qid"})
        finally:
            await svc.close()

    asyncio.run(scenario())


def test_background_handoff_keeps_checking_after_23_seconds_and_stops_on_timeout(isolated_env, monkeypatch):
    import app.codex.service as service

    async def scenario():
        svc = Service(SettingsModel())
        delays = []
        async def advance(seconds):
            delays.append(seconds)
        monkeypatch.setattr(service.asyncio, "sleep", advance)
        svc._collect_handoff = AsyncMock(side_effect=[False] * 5 + [TransportError("lost", "timeout")])
        try:
            await svc._follow_handoff("t", "qid", "mid", "tip")
            assert sum(delays) > 23
            assert svc._collect_handoff.await_count == 6
        finally:
            await svc.close()

    asyncio.run(scenario())
