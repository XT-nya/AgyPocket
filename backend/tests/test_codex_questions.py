"""Mobile Codex answers. No action approvals or desktop process required."""
import asyncio
import json
import time
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.codex.questions import REQUEST, InputRequests, async_prompts, display_reply
from app.codex.service import Service, State
from app.config import SettingsModel


def item(**updates):
    return {**dict(type="agentMessage", id="call_test", delivery="async", completedAtMs=int(time.time() * 1000),
                   questions=[{"title": "Pick", "options": ["A", "B"]}, {"title": "Why?"}]), **updates}


def turn(*items, **updates):
    return {**dict(id="turn", status="inProgress", items=list(items)), **updates}


def native(**updates):
    return {**dict(threadId="thread", turnId="turn", itemId="call_test", isBlocking=True, questions=[
        {"id": "pick", "header": "Route", "question": "Which one?", "options": [
            {"label": "A", "description": "first"}, {"label": "B", "description": "second"},
        ]},
        {"id": "notes", "header": "Other", "question": "Why?", "options": None},
    ]), **updates}


def test_async_desktop_format_ids_matching_answers_and_queue():
    source = turn(item(), status="interrupted", completedAt=None)
    prompt, = async_prompts("thread", source, [], True)
    assert prompt.public["external"] and prompt.public["questions"][1]["allow_text"]
    assert prompt.public["id"] == async_prompts("thread", source, [], False)[0].public["id"]
    text = prompt.reply_text(["B", "Custom <text>"])
    rows = json.loads(text.splitlines()[1])
    assert rows[0] == dict(questionItemId='["request_user_input_async","call_test",0]', question="Pick", answer="B")
    assert rows[1]["answer"] == "Custom <text>" and "<text>" not in text
    assert display_reply(text) == "Pick\nB\n\nWhy?\nCustom <text>"
    assert not async_prompts("thread", source, [text], True)
    response = {"type": "userMessage", "content": [{"type": "text", "text": text}]}
    assert not async_prompts("thread", turn(item(), response), [], False)
    partial = text.replace(text.splitlines()[1], json.dumps(rows[:1]))
    remaining, = async_prompts("thread", source, [partial], False)
    assert remaining.public["id"] != prompt.public["id"]
    assert remaining.refs == ['["request_user_input_async","call_test",1]']
    assert display_reply("not a structured reply") == "not a structured reply"
    with pytest.raises(HTTPException):
        prompt.reply_text(["answer"])


@pytest.mark.parametrize("message", [
    item(type="userMessage"), item(delivery=None), item(questions=[]), item(completedAtMs=1000),
    item(moderation={"display": {"mode": "hide"}}), item(moderation={"moderated": True}),
    item(questions=[{"title": "credential", "isSecret": True}]),
    item(questions=[{"title": "token=private"}]), item(questions=[{"title": "Pick", "options": [None]}]),
    item(questions=[{"title": "Pick", "options": ["A", "A"]}]),
])
def test_async_ignores_unsafe_stale_and_unrelated_messages(message):
    assert not async_prompts("thread", turn(message), [], False)
    assert not async_prompts("thread", turn(item(), status="interrupted", completedAt=42), [], True)


def test_native_rpc_validation_single_reply_and_no_automatic_authorization():
    async def scenario():
        events = []

        async def notify(message):
            events.append(message)

        inputs = InputRequests(notify)
        request = asyncio.create_task(inputs.request(native(), 1))
        await asyncio.sleep(0)
        pending, = inputs.list()
        uid = pending["id"]
        assert pending["kind"] == "tool" and len(pending["questions"]) == 2
        assert not pending["questions"][0]["allow_text"]
        assert "pick" not in pending and "request_id" not in pending
        for thread, turn_id, values in [("other", "turn", ["A", "B"]), ("thread", "other", ["A", "B"]),
                                        ("thread", "turn", ["C", "why"]), ("thread", "turn", ["A", " "])]:
            with pytest.raises(HTTPException):
                await inputs.respond(thread, uid, turn_id, values)
            assert inputs.list() and not request.done()
        await inputs.respond("thread", uid, "turn", ["B", "because"])
        assert await request == {"answers": {"pick": {"answers": ["B"]}, "notes": {"answers": ["because"]}}}
        assert not inputs.list() and events[-1] == {"type": "questions", "data": []}
        with pytest.raises(HTTPException):
            await inputs.respond("thread", uid, "turn", ["A", "because"])
        secret = native()
        secret["questions"][0]["isSecret"] = True
        assert await inputs.request(secret, 2) == {"answers": {}}
        assert await inputs.request(native(autoResolutionMs=1), 3) == {"answers": {}}
        assert not inputs.list()

    asyncio.run(scenario())


def test_native_rpcs_are_turn_scoped_and_cleared_on_resolution_or_interrupt(isolated_env):
    async def scenario():
        service = Service(SettingsModel())
        service.rpc.call = AsyncMock(return_value={})
        state = service.states["thread"] = State(owned=True, active="turn")
        try:
            assert await service.event(REQUEST, native(turnId="foreign"), 1) == {"answers": {}}
            for i in range(2):
                task = asyncio.create_task(service.event(REQUEST, native(), i + 3))
                await asyncio.sleep(0)
                assert service.questions.list()
                if i == 0:
                    await service.event("serverRequest/resolved", {"requestId": 3})
                else:
                    await service.interrupt("thread")
                assert await task == {"answers": {}}
                assert not service.questions.list()
            state.owned = False
            assert await service.event(REQUEST, native(), 9) == {"answers": {}}
            assert not service.approvals.list()
        finally:
            await service.close()

    asyncio.run(scenario())


def test_cannot_submit_stale_or_changed_question(isolated_env):
    async def scenario():
        service = Service(SettingsModel())
        state = service.states["thread"] = State(owned=True, active="turn")
        service.catalog.threads["thread"] = {"id": "thread"}
        service.catalog.refresh = AsyncMock()
        service._read = AsyncMock()
        service.rpc.call = AsyncMock(return_value={"data": [turn(item(questions=[{"title": "Changed?"}]))]})
        prompt, = async_prompts("thread", turn(item()), [], False)
        try:
            with pytest.raises(HTTPException) as refused:
                await service.answer("thread", prompt.public["id"], delivery="reply",
                                     answers=["A", "words"], request_id=str(uuid4()))
            assert refused.value.status_code == 409
            assert [args.args[0] for args in service.rpc.call.await_args_list] == ["thread/turns/list"]
            assert state.active == "turn"
        finally:
            await service.close()

    asyncio.run(scenario())
