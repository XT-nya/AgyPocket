"""Exercise the approval bridge without a running app-server or a live phone."""

import asyncio

import pytest

from app.codex.approvals import Approvals

COMMAND = "item/commandExecution/requestApproval"
FILE = "item/fileChange/requestApproval"
PERMISSIONS = "item/permissions/requestApproval"
BASE = {"threadId": "a", "turnId": "t", "itemId": "i", "startedAtMs": 1}
CMD = {**BASE, "command": "echo hello", "cwd": "/project"}
PERMS = {"network": {"enabled": True}, "fileSystem": {
    "entries": [{"access": "read", "path": {"path": "/data", "type": "path"}}],
}}
PATCH = [{"path": "hello.txt", "kind": {"type": "update", "move_path": "greeting.txt"},
          "diff": "-hi\n+hello"}]


@pytest.fixture()
def channel():
    events = []

    async def notify(event):
        events.append(event)

    return Approvals(notify), events


@pytest.mark.parametrize(("method", "params", "expected", "shown"), [
    (COMMAND, {**CMD, "kind": "humanCommand", "availableDecisions": ["accept", "decline"]},
     {"decision": "accept"}, "echo hello"),
    (COMMAND, {**CMD, "additionalPermissions": PERMS, "proposedExecpolicyAmendment": ["echo"]},
     {"decision": "accept"}, "/data"),
    (COMMAND, {**BASE, "networkApprovalContext": {"protocol": "https", "host": "example.org"}},
     {"decision": "accept"}, "example.org"),
    (FILE, BASE, {"decision": "accept"}, "hello.txt → greeting.txt"),
    (PERMISSIONS, {**BASE, "cwd": "/project", "permissions": PERMS},
     {"scope": "turn", "permissions": PERMS}, "/data"),
    ("execCommandApproval", {"conversationId": "a", "command": ["echo", "hello"]},
     {"decision": "approved"}, "hello"),
    ("applyPatchApproval", {"conversationId": "a", "fileChanges": {
        "hello.txt": {"type": "add", "content": "hi"},
    }}, {"decision": "approved"}, "hello.txt"),
])
def test_approval_only_once(channel, method, params, expected, shown):
    approvals, events = channel

    async def run():
        approvals.observe("item/started", {**BASE, "item": {
            "id": "i", "type": "fileChange", "changes": PATCH,
        }})
        task = asyncio.create_task(approvals.request(method, params, 0, policy="remote_smart", timeout=5))
        await asyncio.sleep(0)
        [item] = approvals.list()
        assert events[-1] == {"type": "approvals", "data": [item]}
        assert set(item) == {"id", "thread_id", "kind", "summary", "detail", "expires_at"}
        assert item["thread_id"] == "a" and shown in item["detail"]
        assert await approvals.decide(item["id"], True)
        assert not await approvals.decide(item["id"], True)
        assert await task == expected
        assert events[-1] == {"type": "approvals", "data": []}

    asyncio.run(run())


@pytest.mark.parametrize(("method", "params", "expected"), [
    (COMMAND, {**CMD, "availableDecisions": ["acceptForSession", "cancel"]}, {"decision": "cancel"}),
    (COMMAND, {**CMD, "kind": "writeStdin"}, {"decision": "decline"}),
    (COMMAND, {**CMD, "command": "echo " + "a" * 8200}, {"decision": "decline"}),
    (COMMAND, {**CMD, "command": "echo 'Authorization: Bearer fake'"}, {"decision": "decline"}),
    (COMMAND, {**CMD, "reason": "secret=example"}, {"decision": "decline"}),
    ("execCommandApproval", {"conversationId": "a", "command": ["example", "--token", "fake"]},
     {"decision": {"denied": {"rejection": "未获授权"}}}),
    ("applyPatchApproval", {"conversationId": "a", "fileChanges": {
        "config/.env.local": {"type": "add", "content": "fake"},
    }}, {"decision": {"denied": {"rejection": "未获授权"}}}),
    (COMMAND, {**CMD, "command": "echo hi\u202eworld"}, {"decision": "decline"}),
    (COMMAND, {**CMD, "additionalPermissions": {"other": True}}, {"decision": "decline"}),
    (COMMAND, BASE, {"decision": "decline"}),
    (FILE, {**BASE, "grantRoot": "/project"}, {"decision": "decline"}),
    (FILE, BASE, {"decision": "decline"}),
    (PERMISSIONS, {**BASE, "permissions": {"sudo": True}}, {"scope": "turn", "permissions": {}}),
    ("mcpServer/elicitation/request", BASE, {"action": "decline"}),
    ("other", BASE, None),
])
def test_incomplete_or_unsafe_requests_never_forwarded(channel, method, params, expected):
    approvals, events = channel
    response = asyncio.run(approvals.request(method, params, 1, policy="remote_all", timeout=0.1))
    assert response == expected
    assert not events and not approvals.list()


def test_desktop_only_and_timeout_are_not_grants(channel):
    approvals, events = channel

    async def run():
        assert await approvals.request(COMMAND, CMD, 1, policy="desktop_only", timeout=1) == {
            "decision": "decline",
        }
        assert not events
        assert await approvals.request(PERMISSIONS, {**BASE, "permissions": PERMS}, 2,
                                       policy="remote_all", timeout=0.01) == {
            "permissions": {}, "scope": "turn",
        }
        assert not await approvals.decide(events[0]["data"][0]["id"], True)
        assert not events[-1]["data"]

    asyncio.run(run())


def test_disconnect_and_resolved_close_only_matching_prompts(channel):
    approvals, events = channel

    async def run():
        tasks = [asyncio.create_task(approvals.request(
            COMMAND, {**CMD, "threadId": thread}, rpc_id, policy="remote_all", timeout=5,
        )) for thread, rpc_id in (("a", 1), ("b", "1"), ("b", 2))]
        await asyncio.sleep(0)
        ids = [item["id"] for item in approvals.list()]
        assert len(set(ids)) == 3
        await approvals.clear("a")
        assert [p["id"] for p in approvals.list()] == ids[1:]
        await approvals.resolved("1")
        assert [p["id"] for p in approvals.list()] == ids[2:]
        await approvals.clear()
        assert await asyncio.gather(*tasks) == [{"decision": "decline"}] * 3
        assert not events[-1]["data"]

    asyncio.run(run())


def test_changed_patch_invalidates_old_decision(channel):
    approvals, _ = channel

    async def run():
        approvals.observe("item/fileChange/patchUpdated", {**BASE, "changes": PATCH})
        task = asyncio.create_task(approvals.request(FILE, BASE, 0, policy="remote_all", timeout=5))
        await asyncio.sleep(0)
        [item] = approvals.list()
        approvals.observe("item/fileChange/patchUpdated", {**BASE, "changes": [
            {**PATCH[0], "diff": "-hi\n+bye"},
        ]})
        assert not await approvals.decide(item["id"], True)
        assert await task == {"decision": "decline"}
        approvals.observe("item/completed", {**BASE, "item": {"id": "i", "type": "fileChange"}})
        assert await approvals.request(FILE, BASE, 1, policy="remote_all", timeout=0.1) == {
            "decision": "decline",
        }

    asyncio.run(run())


def test_notify_failure_declines_without_leaking_state():
    async def notify(_):
        raise ConnectionError

    approvals = Approvals(notify)
    assert asyncio.run(approvals.request(COMMAND, CMD, 1, policy="remote_all", timeout=1)) == {
        "decision": "decline",
    }
    assert not approvals.list()


def test_explicit_deny_and_cancellation_close_prompt(channel):
    approvals, events = channel

    async def run():
        task = asyncio.create_task(approvals.request(COMMAND, CMD, 1, policy="remote_all", timeout=5))
        await asyncio.sleep(0)
        [prompt] = approvals.list()
        assert await approvals.decide(prompt["id"], False)
        assert await task == {"decision": "decline"}
        task = asyncio.create_task(approvals.request(COMMAND, CMD, 2, policy="remote_all", timeout=5))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not approvals.list() and not events[-1]["data"]

    asyncio.run(run())
