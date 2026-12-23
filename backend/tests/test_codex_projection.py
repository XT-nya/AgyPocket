from __future__ import annotations

from copy import deepcopy

import pytest

from app.codex.projection import input_text, project_item, project_models, project_turns, project_usage, with_deliveries


def test_receipts_follow_delivery_not_creation_or_end_of_history():
    turns = [{"id": "a", "items": [
        {"type": "userMessage", "id": "u", "startedAtMs": 1000},
        {"type": "commandExecution", "id": "tool", "startedAtMs": 3000},
        {"type": "agentMessage", "id": "answer", "text": "ok", "startedAtMs": 6000},
    ]}, {"id": "b", "items": [{"type": "userMessage", "id": "later", "startedAtMs": 7000}]}]
    receipt = dict(turn_id="a", text="yes", created_at=2, changed_at=5, state="passed", via="PostToolUse")
    rows = [dict(receipt, id="first"), dict(receipt, id="second"), dict(receipt, id="p", state="pending"),
            dict(receipt, id="other", turn_id="missing")]
    items = with_deliveries(turns, project_turns(turns), {"items": rows})
    assert [i["id"] for i in items] == ["u", "tool", "phone:first", "phone:second", "answer", "later"]
    assert items[2]["received_at"] == 5 and items[2]["sent_at"] == 2


def test_text_input_is_preserved_without_attachment_paths_or_data():
    content = [
        {"type": "text", "text": "a\n b", "text_elements": []},
        {"type": "localImage", "path": "private"},
        {"type": "audio", "url": "private"},
        {"type": "text", "text": "中文"},
    ]
    assert input_text(content) == "a\n b\n中文"
    assert input_text(content[1:3]) == ""
    projected = project_item({"type": "userMessage", "id": "u", "content": content[1:3]})
    assert projected["role"] == "user" and "private" not in projected["text"]


def test_turns_keep_protocol_ids_in_order_and_leave_inputs_intact():
    turns = [
        {"id": "a", "status": "completed", "items": [
            {"type": "userMessage", "id": "u", "content": [{"type": "text", "text": "hello"}]},
            {"type": "agentMessage", "id": "m", "phase": "commentary", "text": "progress"},
            {"type": "plan", "id": "p", "text": "plan"},
            {"type": "agentMessage", "id": "a", "phase": "final_answer", "text": "answer"},
        ]},
        {"id": "b", "status": "interrupted", "items": [
            {"type": "commandExecution", "id": "c", "status": "inProgress"},
        ]},
    ]
    original = deepcopy(turns)
    items = project_turns(turns)
    assert turns == original
    assert [i["id"] for i in items] == ["u", "m", "p", "a", "c"]
    assert [i["role"] for i in items] == ["user", "assistant", "assistant", "assistant", "tool"]
    assert items[1]["label"] == "进展"
    assert items[3]["text"] == "answer"
    assert items[4]["status"] == "interrupted"
    assert all(set(i) == {"id", "role", "label", "text", "status"} for i in items)
    assert project_item({"type": "agentMessage", "id": "streaming", "text": ""})["id"] == "streaming"


@pytest.mark.parametrize("kind", [
    "reasoning", "hookPrompt", "functionCallOutput", "developerMessage", "systemMessage", "unknown",
])
def test_non_public_items_are_dropped(kind):
    assert project_item({"type": kind, "id": "x", "text": "private", "summary": ["private"]}) is None


@pytest.mark.parametrize("mode", ["hide", "block"])
def test_respect_hidden_answers(mode):
    item = {"id": "m", "type": "agentMessage", "text": "private",
            "moderation": {"moderated": True, "display": {"mode": mode}}}
    assert "private" not in project_item(item)["text"]


def test_tool_and_failure_details_only_use_allowlisted_fields():
    raw_items = [
        {"type": "commandExecution", "command": "private", "aggregatedOutput": "private",
         "durationMs": 50, "status": "failed", "exitCode": 1,
         "commandActions": [{"type": "read", "name": "private", "command": "private"}]},
        {"type": "fileChange", "changes": [
            {"kind": {"type": "update"}, "path": "private", "diff": "private"},
            {"kind": {"type": "add"}, "path": "private", "diff": "private"},
        ]},
        {"type": "mcpToolCall", "arguments": {"k": "private"}, "result": "private", "status": "private"},
        {"type": "webSearch", "query": "private"},
        {"type": "imageGeneration", "result": "private", "savedPath": "private"},
        {"type": "agentMessage", "text": "ok", "memoryCitation": "private"},
    ]
    items = project_turns([{
        "id": "a", "status": "failed",
        "items": [dict(raw, id=str(i)) for i, raw in enumerate(raw_items)],
        "error": {"message": "private", "codexErrorInfo": {"httpConnectionFailed": {"other": "private"}}},
    }])
    assert len(items) == len(raw_items) + 1
    assert "private" not in repr(items)
    assert "退出码 1" in items[0]["text"] and "50 ms" in items[0]["text"]
    assert "修改 1 个" in items[1]["text"] and "新增 1 个" in items[1]["text"]
    assert items[-1]["role"] == "error" and items[-1]["status"] == "failed"


def test_usage_does_not_double_count_cache_or_confuse_totals_and_context():
    usage = {
        "total": {"inputTokens": 1200, "cachedInputTokens": 800, "outputTokens": 200, "totalTokens": 1400},
        "last": {"inputTokens": 300, "cachedInputTokens": 210, "outputTokens": 20, "totalTokens": 320},
        "modelContextWindow": 1024,
    }
    assert project_usage(usage) == {"input": 1200, "cached": 800, "output": 200, "context": 320, "limit": 1024}
    assert project_usage({**usage, "modelContextWindow": None})["limit"] == 0
    assert project_usage({}) is None


def test_model_slug_and_open_ended_efforts_are_not_aliased_or_downgraded():
    tiers = ["minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent", "future-tier"]
    model = {
        "id": "picker-entry", "model": "model-slug", "displayName": "Model",
        "isDefault": True, "defaultReasoningEffort": "future-tier",
        "supportedReasoningEfforts": [{"reasoningEffort": t} for t in tiers],
    }
    assert project_models([model, {**model, "hidden": True}]) == [{
        "id": "model-slug", "name": "Model", "efforts": tiers,
        "default_effort": "future-tier", "is_default": True,
    }]
