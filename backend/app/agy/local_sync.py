"""Read-only alignment and incremental pull from local Antigravity conversation stores."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from app.agy.media import (
    get_allowed_media_roots,
    load_sticker_map,
    resolve_media_items,
    rewrite_markdown_media,
)
from app.agy.sessions import SILENCE_SECONDS, ChatMessage, ChatSession, session_store, sync_message_status
from app.agy.telemetry import read_conversation_telemetry

SYNC_SCHEMA_VERSION = "v6"
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
SYSTEM_MESSAGE_RE = re.compile(
    r"<SYSTEM_MESSAGE>\s*(\[Message\](?:(?!</SYSTEM_MESSAGE>).)*?)\s*</SYSTEM_MESSAGE>",
    re.DOTALL,
)
SYSTEM_SENDER_RE = re.compile(r"\bsender=system\b")
SYSTEM_HIGH_PRIO_RE = re.compile(r"\bpriority=MESSAGE_PRIORITY_HIGH\b")
ADDITIONAL_META_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL)
SUBFRAC_RE = re.compile(r"(\.\d{6})\d+")
_TELEMETRY_MODEL_CACHE: dict[str, tuple[tuple[int, int, int, int], str]] = {}


def get_default_antigravity_roots() -> list[Path]:
    home = Path.home()
    return [
        home / ".gemini" / "antigravity",
        home / ".gemini" / "antigravity-cli",
    ]


def _parse_iso_ts(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        cleaned = SUBFRAC_RE.sub(r"\1", str(raw).strip()).replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return 0.0


def _parse_workspace_uris(raw_json: str) -> str:
    if not raw_json:
        return ""
    try:
        arr = json.loads(raw_json)
        if not isinstance(arr, list) or not arr:
            return ""
        first = str(arr[0])
        parsed = urlparse(first)
        if parsed.scheme == "file":
            p = unquote(parsed.path)
            if os.name == "nt" and len(p) >= 3 and p[0] == "/" and p[2] == ":":
                p = p[1:].replace("/", "\\")
            return p
        return first
    except Exception:
        return ""


def _normalize_app_status(raw_status: str, not_fully_idle: Any) -> str:
    s = str(raw_status or "").upper()
    if "RUNNING" in s or bool(not_fully_idle):
        return "running"
    if "ERROR" in s or "FAIL" in s:
        return "error"
    return "idle"


@dataclass
class LocalConversationIndex:
    conversation_id: str
    title: str
    step_count: int
    updated_at: float
    workspace_dir: str
    transcript_path: Path | None
    full_path: Path | None
    fingerprint: str
    transcript_size: int = 0
    project_id: str = ""
    app_status: str = "idle"
    active_model: str = ""
    root_name: str = ""


_stopped_fingerprints: dict[str, str] = {}
_pause_suppressed_until: dict[str, float] = {}


def mark_stopped(item: LocalConversationIndex) -> None:
    """A fully idle Stop supersedes stale database flags until the transcript changes."""
    base = item.fingerprint.rsplit(":", 1)[0]
    _stopped_fingerprints[item.conversation_id] = base
    item.fingerprint = f"{base}:idle"
    item.app_status = "idle"


def clear_stopped(conversation_id: str) -> None:
    cid = (conversation_id or "").strip()
    if cid:
        _stopped_fingerprints.pop(cid, None)


def suppress_running_status(conversation_id: str, duration: float = 45.0) -> None:
    """Prevent stale DB or winding-down transcript bytes from bouncing a paused chat back to running."""
    cid = (conversation_id or "").strip()
    if cid:
        _pause_suppressed_until[cid] = time.time() + max(0.5, float(duration))


def clear_running_suppression(conversation_id: str) -> None:
    cid = (conversation_id or "").strip()
    if cid:
        _pause_suppressed_until.pop(cid, None)


def is_running_suppressed(conversation_id: str) -> bool:
    cid = (conversation_id or "").strip()
    if not cid:
        return False
    until = _pause_suppressed_until.get(cid)
    if until is None:
        return False
    if time.time() > until:
        _pause_suppressed_until.pop(cid, None)
        return False
    return True


def _is_agentapi_user_system_message(raw: str) -> bool:
    if not raw or "<SYSTEM_MESSAGE>" not in raw:
        return False
    for block in SYSTEM_MESSAGE_RE.findall(raw):
        stripped = block.strip()
        if not stripped.startswith("[Message]") or "content=" not in stripped:
            continue
        header, body = stripped.split("content=", 1)
        if not (SYSTEM_SENDER_RE.search(header) and SYSTEM_HIGH_PRIO_RE.search(header)):
            continue
        cleaned = body.strip()
        if cleaned and not cleaned.startswith("[Notice") and not cleaned.startswith("[plan review"):
            return True
    return False


def _effective_status(path: Path | None, fallback: str, updated: float) -> str:
    """Ignore historical RUNNING tool rows. Only the latest complete step is authoritative."""
    last: dict[str, Any] = {}
    last_is_user_sys = False
    if path:
        try:
            with path.open("rb") as stream:
                end = path.stat().st_size
                offset = max(0, end - 65536)
                stream.seek(offset)
                tail = stream.read()
                while offset and b"\n" not in tail.rstrip():
                    previous = offset
                    offset = max(0, offset - len(tail) - 65536)
                    stream.seek(offset)
                    tail = stream.read(previous - offset) + tail
                for line in reversed(tail.split(b"\n")):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(row, dict):
                        continue
                    rtype = row.get("type")
                    if rtype == "SYSTEM_MESSAGE":
                        if _is_agentapi_user_system_message(str(row.get("content") or "")):
                            last = row
                            last_is_user_sys = True
                            break
                        continue
                    last = row
                    break
            updated = _parse_iso_ts(last.get("created_at")) or path.stat().st_mtime
        except OSError:
            pass
    state = str(last.get("status") or "").upper()
    if state in {"FAILED", "ERROR"}:
        return "error"
    if state in {"CANCELLED", "CANCELED", "ABORTED"}:
        return "idle"
    if last.get("type") in {"ERROR_MESSAGE", "CORTEX_STEP_TYPE_ERROR_MESSAGE"}:
        return "idle"
    if last.get("type") == "PLANNER_RESPONSE" and not last.get("tool_calls") and state in {
        "", "DONE", "COMPLETED", "FINISHED", "SUCCESS", "CANCELLED", "CANCELED"
    }:
        return "idle"
    if time.time() - updated > SILENCE_SECONDS:
        return "error" if fallback == "error" else "idle"
    if state in {"RUNNING", "STREAMING", "PENDING", "IN_PROGRESS"} or last.get("tool_calls"):
        return "running"
    if (last_is_user_sys or last.get("type") in {"USER_INPUT", "GENERIC", "TOOL_RESULT"}) and fallback != "error":
        return "running"
    return fallback


def _refresh_index(item: LocalConversationIndex) -> None:
    item.app_status = _effective_status(item.transcript_path, item.app_status, item.updated_at)
    stopped = _stopped_fingerprints.get(item.conversation_id)
    if stopped == item.fingerprint:
        item.app_status = "idle"
    elif stopped:
        _stopped_fingerprints.pop(item.conversation_id, None)
    if is_running_suppressed(item.conversation_id) and item.app_status == "running":
        item.app_status = "idle"
    item.fingerprint += f":{item.app_status}"


def _normalize_project_id(raw: Any) -> str:
    pid = str(raw or "").strip()
    if not pid or pid.lower() == "outside-of-project":
        return ""
    return pid


def _read_cached_model_name(cid: str, conv_db_dir: Path) -> str:
    db_path = conv_db_dir / f"{cid}.db"
    if not db_path.is_file():
        return ""
    try:
        st = db_path.stat()
        wal_path = conv_db_dir / f"{cid}.db-wal"
        wal_mtime = 0
        wal_size = 0
        if wal_path.is_file():
            wst = wal_path.stat()
            wal_mtime = wst.st_mtime_ns
            wal_size = wst.st_size
        sig = (st.st_mtime_ns, st.st_size, wal_mtime, wal_size)
    except OSError:
        return ""

    cache_key = str(db_path)
    cached = _TELEMETRY_MODEL_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return cached[1]

    tel = read_conversation_telemetry(cid, conversations_dir=conv_db_dir)
    model_name = str(tel.get("model_name") or "") if tel else ""
    _TELEMETRY_MODEL_CACHE[cache_key] = (sig, model_name)
    return model_name


class IndexUnavailable(RuntimeError):
    """A partial desktop index must not be used to prune the local cache."""


def _query_summaries_safe(
    db_path: Path,
    conversation_id: str | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=2.0)
        cols = {row[1] for row in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
        wanted = [
            "conversation_id",
            "title",
            "step_count",
            "last_modified_time",
            "workspace_uris",
            "parent_conversation_id",
        ]
        optional = ["project_id", "status", "not_fully_idle", "killed"]
        select_cols = [c for c in wanted + optional if c in cols]
        if "conversation_id" not in select_cols:
            if conversation_id is None:
                raise IndexUnavailable("桌面会话索引暂不可读")
            return [], set()
        if conversation_id:
            rows = con.execute(
                f"SELECT {', '.join(select_cols)} FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchall()
        else:
            rows = con.execute(f"SELECT {', '.join(select_cols)} FROM conversation_summaries").fetchall()

        parent_children: set[str] = set()
        if not conversation_id:
            has_parents = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_parents'"
            ).fetchone()
            if has_parents:
                for pr in con.execute("SELECT conversation_id FROM conversation_parents").fetchall():
                    if pr and pr[0]:
                        parent_children.add(str(pr[0]).strip())

        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(zip(select_cols, r))
            out.append(item)
        return out, parent_children
    except (sqlite3.Error, OSError) as exc:
        if conversation_id is None:
            raise IndexUnavailable("桌面会话索引暂不可读") from exc
        return [], set()
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _scan_local_antigravity_index_with_excluded(
    roots: list[Path] | None = None,
) -> tuple[list[LocalConversationIndex], set[str]]:
    """Scan metadata & transcript file stat without reading full transcript bodies."""
    target_roots = roots if roots is not None else get_default_antigravity_roots()
    merged: dict[str, LocalConversationIndex] = {}
    excluded_ids: set[str] = set()

    for root in target_roots:
        if not root.is_dir():
            continue
        is_app_root = root.name == "antigravity"
        conv_db_dir = root / "conversations"
        db_path = root / "conversation_summaries.db"
        if db_path.is_file():
            rows, parent_children = _query_summaries_safe(db_path)
            excluded_ids.update(parent_children)
            for row in rows:
                cid = str(row.get("conversation_id") or "").strip()
                if not cid:
                    continue
                if str(row.get("parent_conversation_id") or "").strip():
                    excluded_ids.add(cid)
                    continue
                if int(row.get("killed") or 0) != 0:
                    excluded_ids.add(cid)
                    continue
                if cid in parent_children:
                    excluded_ids.add(cid)
                    continue
                logs_dir = root / "brain" / cid / ".system_generated" / "logs"
                t_path = logs_dir / "transcript.jsonl"
                f_path = logs_dir / "transcript_full.jsonl"
                has_t = t_path.is_file()
                has_f = f_path.is_file()
                t_size = 0
                t_mtime = 0
                if has_t:
                    st = t_path.stat()
                    t_size = st.st_size
                    t_mtime = int(st.st_mtime)
                sc = int(row.get("step_count") or 0)
                last_mod = row.get("last_modified_time")
                app_status = _normalize_app_status(
                    str(row.get("status") or ""),
                    row.get("not_fully_idle", 0),
                )
                project_id = _normalize_project_id(row.get("project_id"))
                fp = (
                    f"{SYNC_SCHEMA_VERSION}:{t_size}:{t_mtime}:{sc}:{project_id}"
                    if has_t
                    else f"{SYNC_SCHEMA_VERSION}:db:{last_mod}:{sc}:{project_id}"
                )
                updated_ts = max(_parse_iso_ts(last_mod), float(t_mtime))

                active_model = ""
                if is_app_root and conv_db_dir.is_dir():
                    active_model = _read_cached_model_name(cid, conv_db_dir)

                entry = LocalConversationIndex(
                    conversation_id=cid,
                    title=(str(row.get("title") or "").strip() or f"会话 {cid[:8]}"),
                    step_count=sc,
                    updated_at=updated_ts,
                    workspace_dir=_parse_workspace_uris(str(row.get("workspace_uris") or "")),
                    transcript_path=t_path if has_t else None,
                    full_path=f_path if has_f else None,
                    fingerprint=fp,
                    transcript_size=t_size,
                    project_id=project_id,
                    app_status=app_status,
                    active_model=active_model,
                    root_name=root.name,
                )
                prev = merged.get(cid)
                if prev is None:
                    merged[cid] = entry
                else:
                    # Prefer desktop App root (`antigravity`) or newer/larger transcript
                    prev_is_app = prev.root_name == "antigravity"
                    if (is_app_root and not prev_is_app) or (
                        is_app_root == prev_is_app
                        and (entry.transcript_size > prev.transcript_size or entry.updated_at > prev.updated_at)
                    ):
                        merged[cid] = entry

        # Pick up brand-new brain transcripts not yet indexed in sqlite,
        # while strictly skipping known subagents and killed sessions.
        brain_dir = root / "brain"
        if brain_dir.is_dir():
            for t_path in brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
                cid = t_path.parents[2].name
                if cid in merged or cid in excluded_ids:
                    continue
                st = t_path.stat()
                if st.st_size <= 0:
                    continue
                f_path = t_path.with_name("transcript_full.jsonl")
                fp = f"{SYNC_SCHEMA_VERSION}:{st.st_size}:{int(st.st_mtime)}:0"
                merged[cid] = LocalConversationIndex(
                    conversation_id=cid,
                    title=f"反重力会话 {cid[:8]}",
                    step_count=0,
                    updated_at=float(st.st_mtime),
                    workspace_dir="",
                    transcript_path=t_path,
                    full_path=f_path if f_path.is_file() else None,
                    fingerprint=fp,
                    transcript_size=st.st_size,
                    root_name=root.name,
                )

    items = list(merged.values())
    for item in items:
        _refresh_index(item)
    items.sort(key=lambda x: x.updated_at, reverse=True)
    return items, excluded_ids


def scan_local_antigravity_index(roots: list[Path] | None = None) -> list[LocalConversationIndex]:
    """Scan metadata & transcript file stat without reading full transcript bodies."""
    items, _ = _scan_local_antigravity_index_with_excluded(roots=roots)
    return items


def _clean_args(value: Any, depth: int = 0) -> Any:
    if depth >= 8:
        return value
    if isinstance(value, dict):
        return {k: _clean_args(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean_args(v, depth + 1) for v in value]
    if isinstance(value, str) and value.strip().startswith(('"', '{', '[')):
        try:
            return _clean_args(json.loads(value), depth + 1)
        except ValueError:
            pass
    return value


def _clean_user_text(
    raw: str,
    media_items: Any = None,
    attachments: list | None = None,
    allowed_roots: list[Path] | None = None,
    sticker_map: dict[str, Path] | None = None,
) -> str:
    text = raw or ""
    m = USER_REQUEST_RE.search(text)
    if m:
        extracted = m.group(1).strip()
    else:
        extracted = ADDITIONAL_META_RE.sub("", text).strip()

    roots = allowed_roots if allowed_roots is not None else get_allowed_media_roots()
    if extracted:
        extracted = rewrite_markdown_media(extracted, allowed_roots=roots, sticker_map=sticker_map)

    items = attachments if attachments is not None else resolve_media_items(media_items, roots)
    media_md = [
        f"![附件图片]({m['url']})" if m["kind"] == "image" else f"[{m['name']}]({m['url']})"
        for m in items
    ]
    parts: list[str] = []
    if extracted:
        parts.append(extracted)
    elif "approved this document" in text.lower():
        parts.append("✅ 已批准方案继续执行")

    if media_md:
        parts.extend(media_md)
    elif media_items:
        parts.append("[发送了图片/附件]" if not parts else "[附带了图片/附件]")

    return "\n\n".join(parts).strip()


def _extract_agentapi_user_message(
    raw: str,
    allowed_roots: list[Path] | None = None,
    sticker_map: dict[str, Path] | None = None,
) -> str:
    """Extract user messages relayed via agentapi send-message inside SYSTEM_MESSAGE."""
    text = raw or ""
    if not text or "<SYSTEM_MESSAGE>" not in text:
        return ""
    blocks = SYSTEM_MESSAGE_RE.findall(text)
    if not blocks:
        return ""

    roots = allowed_roots if allowed_roots is not None else get_allowed_media_roots()
    for block in blocks:
        stripped = block.strip()
        if not stripped.startswith("[Message]") or "content=" not in stripped:
            continue
        header, body = stripped.split("content=", 1)
        if not (SYSTEM_SENDER_RE.search(header) and SYSTEM_HIGH_PRIO_RE.search(header)):
            continue
        cleaned = body.strip()
        if not cleaned:
            continue
        if cleaned.startswith("[Notice") or cleaned.startswith("[plan review"):
            continue
        return rewrite_markdown_media(cleaned, allowed_roots=roots, sticker_map=sticker_map)
    return ""


def _load_full_lookup(full_path: Path | None) -> dict[int, dict[str, Any]]:
    if not full_path or not full_path.is_file():
        return {}
    lookup: dict[int, dict[str, Any]] = {}
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and "step_index" in obj:
                    lookup[int(obj["step_index"])] = obj
    except Exception:
        return {}
    return lookup


def parse_transcript_messages(transcript_path: Path | None, full_path: Path | None = None) -> list[ChatMessage]:
    """Parse transcript.jsonl into mobile-friendly ChatMessage turns."""
    if not transcript_path or not transcript_path.is_file():
        return []

    allowed_roots = get_allowed_media_roots()
    if len(transcript_path.parents) >= 4 and transcript_path.parents[3].name == "brain":
        brain_root = transcript_path.parents[3].resolve()
        if brain_root not in allowed_roots:
            allowed_roots.append(brain_root)
    sticker_map = load_sticker_map()

    messages: list[ChatMessage] = []
    full_lookup: dict[int, dict[str, Any]] | None = None

    pending_thoughts: list[str] = []
    pending_contents: list[str] = []
    pending_cards: list[dict[str, Any]] = []
    pending_ts: float = 0.0
    extra_tool_count = 0

    timeline: list[dict[str, Any]] = []
    started = finished = 0.0
    steps = 0

    last_text = None

    def finish_group(end: float) -> None:
        if timeline and timeline[-1]["type"] == "work_group":
            group = timeline[-1]
            group["finished_at"] = end
            group["duration_sec"] = round(max(0, end - group["started_at"]), 6)

    def flush_assistant() -> None:
        nonlocal timeline, steps, started, finished, last_text
        last_text = None
        nonlocal pending_thoughts, pending_contents, pending_cards, pending_ts, extra_tool_count
        if not timeline:
            steps = started = finished = 0
            return
        thought_text = "\n\n".join(pending_thoughts).strip()
        if len(thought_text) > 12000:
            thought_text = thought_text[:12000] + "\n...（思考日志已折叠截断）"
        content_text = "\n\n".join(pending_contents).strip()
        if content_text:
            content_text = rewrite_markdown_media(content_text, allowed_roots=allowed_roots, sticker_map=sticker_map)
        finish_group(finished)
        cards = list(pending_cards)
        if extra_tool_count > 0:
            cards.append(
                {
                    "cardType": "core.tool-call",
                    "id": f"tc-more-{len(messages)}",
                    "data": {
                        "name": "tool_summary",
                        "args": {"omitted_calls": extra_tool_count},
                        "status": "done",
                        "output": f"本轮共折叠省略了其余 {extra_tool_count} 次工具调用以保持手机端流畅",
                    },
                }
            )
        messages.append(
            ChatMessage(
                id=f"agy-a-{len(messages)}",
                role="assistant",
                content=content_text,
                thought=thought_text,
                cards=cards,
                timeline=timeline,
                media=[item for b in timeline if b["type"] == "media" for item in b["items"]],
                started_at=started, finished_at=finished,
                work_duration_sec=round(max(0, finished - started), 6),
                step_count=steps, tool_count=len(pending_cards) + extra_tool_count,
                timestamp=pending_ts or time.time(),
                status="done",
            )
        )
        timeline = []
        steps = started = finished = 0
        pending_thoughts = []
        pending_contents = []
        pending_cards = []
        pending_ts = 0.0
        extra_tool_count = 0

    with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            stype = str(obj.get("type") or "")
            step_idx = obj.get("step_index")
            truncated = obj.get("truncated_fields") or []
            if isinstance(truncated, list) and "content" in truncated and full_path is not None:
                if full_lookup is None:
                    full_lookup = _load_full_lookup(full_path)
                if isinstance(step_idx, int) and step_idx in full_lookup:
                    full_obj = full_lookup[step_idx]
                    if full_obj.get("content") is not None:
                        obj["content"] = full_obj["content"]

            ts = _parse_iso_ts(obj.get("created_at")) or finished or transcript_path.stat().st_mtime
            items = resolve_media_items(obj.get("media"), allowed_roots)

            if stype == "USER_INPUT":
                flush_assistant()
                started = finished = ts
                clean = _clean_user_text(
                    str(obj.get("content") or ""),
                    attachments=items,
                    media_items=obj.get("media"),
                    allowed_roots=allowed_roots,
                    sticker_map=sticker_map,
                )
                if clean:
                    messages.append(
                        ChatMessage(
                            id=f"agy-u-{step_idx if step_idx is not None else len(messages)}",
                            role="user",
                            content=clean, media=items,
                            timestamp=ts,
                            status="done",
                        )
                    )
            elif stype == "SYSTEM_MESSAGE":
                extracted = _extract_agentapi_user_message(
                    str(obj.get("content") or ""),
                    allowed_roots=allowed_roots,
                    sticker_map=sticker_map,
                )
                if extracted:
                    flush_assistant()
                    started = finished = ts
                    messages.append(
                        ChatMessage(
                            id=f"agy-su-{step_idx if step_idx is not None else len(messages)}",
                            role="user",
                            content=extracted,
                            timestamp=ts,
                            status="done",
                        )
                    )
            elif stype == "PLANNER_RESPONSE" or pending_ts or items:
                planner = stype == "PLANNER_RESPONSE"
                pending_ts = pending_ts or ts
                started = started or ts
                previous = finished or started
                finished = max(finished, ts)
                steps += 1
                th = str(obj.get("thinking") or "").strip()
                calls = [tc for tc in obj.get("tool_calls") or [] if isinstance(tc, dict)]
                ct = str(obj.get("content") or "").strip() if planner else ""
                if last_text is not None:
                    last_text["is_intermediate"] = True
                if th or calls or not planner:
                    if not timeline or timeline[-1]["type"] != "work_group":
                        timeline.append(dict(type="work_group", started_at=started if not timeline else previous,
                                             step_count=0, cards=[], thought=""))
                    group = timeline[-1]
                    group["step_count"] += 1
                    if th:
                        pending_thoughts.append(th)
                        group["thought"] = (group["thought"] + "\n\n" + th).strip()[:12000]
                    for tc_idx, tc in enumerate(calls):
                        args = _clean_args(tc.get("arguments") or tc.get("args") or tc.get("input") or {})
                        summary = ", ".join(f"{k}={v}" for k, v in args.items()) if isinstance(args, dict) else str(args)
                        card = {
                            "cardType": "core.tool-call",
                            "id": f"tc-{step_idx}-{tc_idx}",
                            "data": dict(name=str(tc.get("name") or "tool"), args=args,
                                         summary=summary[:240], status="done", output=""),
                        }
                        group["cards"].append(card)
                        if len(pending_cards) < 20:
                            pending_cards.append(card)
                        else:
                            extra_tool_count += 1
                finish_group(finished)
                if ct:
                    rendered = rewrite_markdown_media(ct, allowed_roots=allowed_roots, sticker_map=sticker_map)
                    pending_contents.append(rendered)
                    timeline.append(dict(type="text", content=rendered,
                                         timestamp=datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                                         is_intermediate=bool(calls) or obj.get("status") in ("RUNNING", "STREAMING")))
                    last_text = timeline[-1]
                if items:
                    timeline.append(dict(type="media", items=items))

    flush_assistant()
    sync_message_status(messages, _effective_status(transcript_path, "idle", 0))
    return messages


def align_local_sessions(
    client_fingerprints: dict[str, str] | None = None,
    roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Compare lightweight fingerprints against client & server caches without parsing transcripts."""
    fp_map = client_fingerprints or {}
    targets = roots if roots is not None else get_default_antigravity_roots()
    local_items, excluded_ids = _scan_local_antigravity_index_with_excluded(roots=targets)
    cached, pruned_ids = session_store.local_snapshot(
        {item.conversation_id: item.app_status for item in local_items},
        excluded_ids,
        prune_missing=bool(targets) and all((root / "conversation_summaries.db").is_file() for root in targets),
    )

    out_items: list[dict[str, Any]] = []
    counts = {"total": len(local_items), "new": 0, "needs_update": 0, "up_to_date": 0}

    for item in local_items:
        cid = item.conversation_id
        client_fp = fp_map.get(cid, "")
        srv = cached.get(cid)
        server_cached = bool(srv and srv.sync_fingerprint == item.fingerprint)

        if not client_fp:
            sync_status = "new"
            counts["new"] += 1
        elif client_fp != item.fingerprint or not server_cached:
            sync_status = "needs_update"
            counts["needs_update"] += 1
        else:
            sync_status = "up_to_date"
            counts["up_to_date"] += 1

        out_items.append(
            {
                "conversation_id": cid,
                "session_id": srv.id if srv else f"local-{cid[:12]}",
                "title": item.title,
                "project_id": item.project_id,
                "workspace_dir": item.workspace_dir,
                "active_model": item.active_model or (srv.active_model if srv else ""),
                "app_status": item.app_status,
                "step_count": item.step_count,
                "updated_at": item.updated_at,
                "fingerprint": item.fingerprint,
                "status": sync_status,
                "server_cached": server_cached,
            }
        )

    return {"items": out_items, "counts": counts, "pruned_session_ids": pruned_ids}


def pull_local_sessions(
    conversation_ids: list[str] | None = None,
    client_fingerprints: dict[str, str] | None = None,
    roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Incrementally parse only changed local conversations and persist to PC cache."""
    fp_map = client_fingerprints or {}
    local_items = scan_local_antigravity_index(roots=roots)
    requested = set(conversation_ids) if conversation_ids is not None else None

    cached, _ = session_store.local_snapshot()
    changes: dict[str, ChatSession] = {}
    selected: list[str] = []
    parsed_count = 0
    cache_hit_count = 0

    for item in local_items:
        cid = item.conversation_id
        if requested is not None:
            if cid not in requested:
                continue
        srv = cached.get(cid)
        if srv and srv.sync_fingerprint == item.fingerprint:
            if item.app_status != srv.app_status or (item.active_model and item.active_model != srv.active_model):
                updated = srv.model_copy(deep=True, update={
                    "app_status": item.app_status,
                    "active_model": item.active_model or srv.active_model,
                    "project_id": item.project_id or srv.project_id,
                })
                sync_message_status(updated.messages, updated.app_status)
                changes[cid] = updated
            if requested is None and fp_map.get(cid) == item.fingerprint:
                continue
            cache_hit_count += 1
            selected.append(cid)
            continue

        parsed_msgs = parse_transcript_messages(item.transcript_path, item.full_path)
        parsed_count += 1
        changes[cid] = session_store.build_synced_session(
            previous=srv,
            agy_conv_id=cid,
            title=item.title,
            workspace_dir=item.workspace_dir,
            messages=parsed_msgs,
            sync_fingerprint=item.fingerprint,
            step_count=item.step_count,
            updated_at=item.updated_at,
            project_id=item.project_id,
            active_model=item.active_model,
            app_status=item.app_status,
        )
        selected.append(cid)

    saved = session_store.commit_local_changes(cached, changes)
    return {
        "synced_sessions": [saved[cid].model_dump() for cid in selected if cid in saved],
        "parsed_count": parsed_count,
        "cache_hit_count": cache_hit_count,
    }


def get_single_conversation_index(
    conversation_id: str,
    roots: list[Path] | None = None,
) -> LocalConversationIndex | None:
    """Read O(1) lightweight index metadata for one live conversation without parsing transcript body."""
    cid = (conversation_id or "").strip()
    if not cid:
        return None

    target_roots = roots if roots is not None else get_default_antigravity_roots()
    best: LocalConversationIndex | None = None

    for root in target_roots:
        if not root.is_dir():
            continue
        is_app_root = root.name == "antigravity"
        conv_db_dir = root / "conversations"
        db_path = root / "conversation_summaries.db"
        logs_dir = root / "brain" / cid / ".system_generated" / "logs"
        t_path = logs_dir / "transcript.jsonl"
        f_path = logs_dir / "transcript_full.jsonl"
        has_t = t_path.is_file()
        has_f = f_path.is_file()
        t_size = 0
        t_mtime = 0
        if has_t:
            st = t_path.stat()
            t_size = st.st_size
            t_mtime = int(st.st_mtime)

        row: dict[str, Any] | None = None
        if db_path.is_file():
            rows, _ = _query_summaries_safe(db_path, conversation_id=cid)
            if rows:
                row = rows[0]

        if row is not None:
            sc = int(row.get("step_count") or 0)
            last_mod = row.get("last_modified_time")
            app_status = _normalize_app_status(
                str(row.get("status") or ""),
                row.get("not_fully_idle", 0),
            )
            project_id = _normalize_project_id(row.get("project_id"))
            fp = (
                f"{SYNC_SCHEMA_VERSION}:{t_size}:{t_mtime}:{sc}:{project_id}"
                if has_t
                else f"{SYNC_SCHEMA_VERSION}:db:{last_mod}:{sc}:{project_id}"
            )
            updated_ts = max(_parse_iso_ts(last_mod), float(t_mtime))
            active_model = _read_cached_model_name(cid, conv_db_dir) if (is_app_root and conv_db_dir.is_dir()) else ""
            entry = LocalConversationIndex(
                conversation_id=cid,
                title=(str(row.get("title") or "").strip() or f"会话 {cid[:8]}"),
                step_count=sc,
                updated_at=updated_ts,
                workspace_dir=_parse_workspace_uris(str(row.get("workspace_uris") or "")),
                transcript_path=t_path if has_t else None,
                full_path=f_path if has_f else None,
                fingerprint=fp,
                transcript_size=t_size,
                project_id=project_id,
                app_status=app_status,
                active_model=active_model,
                root_name=root.name,
            )
        elif has_t:
            fp = f"{SYNC_SCHEMA_VERSION}:{t_size}:{t_mtime}:0"
            active_model = _read_cached_model_name(cid, conv_db_dir) if (is_app_root and conv_db_dir.is_dir()) else ""
            entry = LocalConversationIndex(
                conversation_id=cid,
                title=f"反重力会话 {cid[:8]}",
                step_count=0,
                updated_at=float(t_mtime),
                workspace_dir="",
                transcript_path=t_path,
                full_path=f_path if has_f else None,
                fingerprint=fp,
                transcript_size=t_size,
                active_model=active_model,
                root_name=root.name,
            )
        else:
            continue

        if best is None:
            best = entry
        else:
            best_is_app = best.root_name == "antigravity"
            if (is_app_root and not best_is_app) or (
                is_app_root == best_is_app
                and (entry.transcript_size > best.transcript_size or entry.updated_at > best.updated_at)
            ):
                best = entry

    if best is None:
        return None
    _refresh_index(best)
    return best


def get_single_conversation_snapshot(
    conversation_id: str,
    roots: list[Path] | None = None,
) -> tuple[LocalConversationIndex | None, list[ChatMessage] | None]:
    """Read O(1) lightweight index & parsed messages for one live conversation without full scans."""
    best = get_single_conversation_index(conversation_id, roots=roots)
    if best is None:
        return None, None
    msgs = parse_transcript_messages(best.transcript_path, best.full_path)
    sync_message_status(msgs, best.app_status)
    return best, msgs
