"""Allowlisted, side-effect-free projections of Codex app-server v2 data."""

from __future__ import annotations

from collections import Counter

from app.codex.questions import display_reply


def input_text(inputs: list) -> str:
    """Extract text only. Attachment URLs, data URIs and local paths stay local."""
    return "\n".join(
        part["text"]
        for part in inputs or []
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
    )


_TOOLS = {
    "commandExecution": "执行命令",
    "fileChange": "更改文件",
    "mcpToolCall": "调用 MCP 工具",
    "dynamicToolCall": "调用工具",
    "collabAgentToolCall": "协调子代理",
    "subAgentActivity": "子代理活动",
    "webSearch": "检索网页",
    "imageView": "查看图片",
    "imageGeneration": "生成图片",
    "sleep": "等待",
    "enteredReviewMode": "进入审查模式",
    "exitedReviewMode": "退出审查模式",
    "contextCompaction": "压缩上下文",
}
_STATUSES = ("inProgress", "completed", "failed", "declined", "interrupted")


def _tool_detail(item: dict) -> str:
    # Commands, diffs, tool names/arguments/results and error messages may contain
    # credentials. Only derive summaries from protocol enums and numeric fields.
    parts = []
    if item["type"] == "commandExecution":
        labels = {"read": "读取文件", "listFiles": "列出文件", "search": "搜索内容"}
        actions = (a.get("type") for a in item.get("commandActions") or [] if isinstance(a, dict))
        parts.extend(dict.fromkeys(labels[action] for action in actions if action in labels))
        code = item.get("exitCode")
        if isinstance(code, int) and code:
            parts.append(f"退出码 {code}")
    elif item["type"] == "fileChange":
        counts = Counter((c.get("kind") or {}).get("type") for c in item.get("changes") or [] if isinstance(c, dict))
        for key, label in (("add", "新增"), ("update", "修改"), ("delete", "删除")):
            if counts[key]:
                parts.append(f"{label} {counts[key]} 个")
    elif item["type"] == "collabAgentToolCall":
        count = len(item.get("receiverThreadIds") or [])
        if count:
            parts.append(f"{count} 个子代理")
    duration = item.get("durationMs")
    if isinstance(duration, int) and duration >= 0:
        parts.append(f"{duration} ms" if duration < 1000 else f"{duration / 1000:.1f} s")
    return " · ".join(parts)


def project_item(item: dict) -> dict | None:
    """Keep the protocol ID so stream deltas reconcile with history snapshots."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
        return None
    kind = item.get("type")
    status = item.get("status", "completed")
    if kind == "userMessage":
        role, label = "user", "你"
        text = display_reply(input_text(item.get("content"))) or "［非文本消息］"
    elif kind in ("agentMessage", "plan"):
        role, label = "assistant", "计划" if kind == "plan" else "Codex"
        if item.get("phase") == "commentary":
            label = "进展"
        moderation = item.get("moderation") or {}
        mode = (moderation.get("display") or {}).get("mode")
        if mode in ("hide", "block") or (moderation.get("moderated") and mode != "show"):
            text = "［此消息已隐藏］"
        else:
            text = item.get("text", "")
            if not isinstance(text, str):
                return None
    elif kind in _TOOLS:
        role, label, text = "tool", _TOOLS[kind], _tool_detail(item)
    else:
        # Never expose reasoning, hooks, function outputs or new protocol items by default.
        return None
    return {
        "id": item["id"], "role": role, "label": label, "text": text,
        "status": status if status in _STATUSES else "completed",
    }


_ERRORS = {
    "contextWindowExceeded": "会话上下文已满，请压缩上下文或新建会话。",
    "usageLimitExceeded": "已达到用量上限。",
    "rateLimitExceeded": "请求过于频繁，请稍后重试。",
    "modelNotFound": "所选模型不可用，请重新选择。",
    "unauthorized": "请在电脑上检查 Codex 登录状态。",
    "serverOverloaded": "服务繁忙，请稍后重试。",
    "sandboxError": "沙箱执行失败，请在电脑上检查权限。",
}


def project_turns(turns: list[dict]) -> list[dict]:
    """Flatten turns already sorted oldest first. Never pass through raw errors."""
    result = []
    for turn in turns:
        for raw in turn.get("items") or []:
            item = project_item(raw)
            if item:
                stamp = raw.get("startedAtMs") or raw.get("completedAtMs")
                if item["role"] == "user" and type(stamp) is int and stamp > 0:
                    item["received_at"] = stamp // 1000
                if item["status"] == "inProgress" and turn.get("status") in ("failed", "interrupted"):
                    item["status"] = turn["status"]
                result.append(item)
        if turn.get("status") == "failed" and turn.get("id"):
            code = (turn.get("error") or {}).get("codexErrorInfo")
            explanation = _ERRORS.get(code) if isinstance(code, str) else None
            result.append({
                "id": f"turn-error:{turn['id']}", "role": "error", "status": "failed",
                "label": "执行失败", "text": explanation or "请在电脑端 Codex 查看错误详情。",
            })
    return result


def with_deliveries(turns: list[dict], items: list[dict], receipts: dict | None) -> list[dict]:
    """Place only acknowledged hook messages in their original turn.

    Keep native order (including parallel tools). The installed hook records
    seconds, not milliseconds. Within that second prefer the preceding tool
    or the Stop continuation. Never render arbitrary hook output.
    """
    by_turn: dict[str, list[dict]] = {}
    for row in (receipts or {}).get("items", []):
        if row["state"] == "passed" and row.get("changed_at"):
            by_turn.setdefault(row["turn_id"], []).append(row)
    if not by_turn:
        return items
    positions = {item["id"]: i for i, item in enumerate(items)}
    inserts: dict[int, list[dict]] = {}
    for turn in turns:
        additions = by_turn.get(turn.get("id"))
        if not additions:
            continue
        records = [(positions[x["id"]], x) for x in turn.get("items", [])
                   if isinstance(x, dict) and x.get("id") in positions]
        if not records:
            continue
        floor = records[0][0]
        for row in additions:
            stamp = row["changed_at"] * 1000
            # A native user item with the same client ID is authoritative.
            if any(x.get("clientId") == row["id"] for _, x in records if x["type"] == "userMessage"):
                continue
            after = records[-1][0]
            for i, raw in records[1:]:
                start = raw.get("startedAtMs") or raw.get("completedAtMs")
                if not isinstance(start, int) or start <= 0:
                    if raw.get("phase") == "final_answer" and row["via"] == "PostToolUse":
                        after = i - 1
                        break
                    continue
                if start <= stamp:
                    continue
                after = i - 1
                if start < stamp + 1000 and (
                    (row["via"] == "Stop" and raw.get("phase") == "final_answer")
                    or (row["via"] == "PostToolUse" and items[i]["role"] == "tool"
                        and not any(items[j]["role"] == "tool" for j, _ in records if j < i))
                ):
                    after = i
                break
            floor = max(floor, after)
            bubble = {"id": "phone:" + row["id"], "role": "user", "label": "你",
                      "status": "completed", "text": row["text"], "delivery": "relay",
                      "received_at": row["changed_at"], "sent_at": row["created_at"]}
            for key in ("images", "attachments"):
                if row.get(key):
                    bubble[key] = row[key]
            inserts.setdefault(floor, []).append(bubble)
    result = []
    for i, item in enumerate(items):
        result.append(item)
        result.extend(inserts.get(i, []))
    return result


def project_usage(usage: dict) -> dict | None:
    """Cumulative counts include cache hits. Only the latest call occupies context."""
    if not usage or not (usage.get("last") or usage.get("total")):
        return None
    total = usage.get("total") or {}
    last = usage.get("last") or {}
    return {
        "input": total.get("inputTokens", 0),
        "cached": total.get("cachedInputTokens", 0),
        "output": total.get("outputTokens", 0),
        "context": last.get("totalTokens", 0),
        "limit": usage.get("modelContextWindow") or 0,
    }


def project_models(data: list[dict]) -> list[dict]:
    """Use the model slug accepted by turn/start, not the catalog entry ID."""
    result = []
    for model in data:
        slug = model.get("model")
        if not slug or model.get("hidden"):
            continue
        # Effort is an open string in the protocol. Preserve order and future tiers.
        efforts = [
            opt["reasoningEffort"] for opt in model.get("supportedReasoningEfforts") or []
            if isinstance(opt, dict) and opt.get("reasoningEffort")
        ]
        result.append({
            "id": slug,
            "name": model.get("displayName") or slug,
            "efforts": list(dict.fromkeys(efforts)),
            "default_effort": model.get("defaultReasoningEffort") or "",
            "is_default": bool(model.get("isDefault")),
        })
    return result
