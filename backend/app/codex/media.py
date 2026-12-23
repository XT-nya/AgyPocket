"""Short-lived, thread-specific grants for local images in Codex replies."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from urllib.parse import unquote

from PIL import Image

from app.agy.media import (
    CODE_SPAN_OR_FENCE_RE, IMAGE_EXTENSIONS, decode_local_path,
    resolve_allowed_media_path,
)
from app.codex.catalog import local_path
from app.codex import pictures

# Parentheses are a common part of Windows screenshot filenames. Support one
# balanced level, as well as angle brackets and Markdown backslash escapes.
LOCAL_LINK_RE = re.compile(f"(?P<code>{CODE_SPAN_OR_FENCE_RE.pattern})|"
                           r"(!?)\[([^\]\n]*)\]\((<[^>\n]+>|(?:\\[()]|\([^()\n]*\)|[^()\n])++)\)")
_DENIED = "此图片未获授权或已失效，请刷新会话。"
_FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG"}


@dataclass(frozen=True)
class _Grant:
    thread_id: str
    root: Path
    path: Path
    identity: tuple[int, int, int, int]
    native: bool


@dataclass(frozen=True)
class _Reference:
    thread_id: str
    turn_id: str
    item_id: str
    index: int
    source_key: str | None
    generated: bool


@dataclass(frozen=True)
class _Inline:
    thread_id: str
    digest: bytes


def _home():
    home = local_path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"))
    return Path(home) if home else None


def _generated(home, thread_id):
    if home and isinstance(thread_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", thread_id):
        return home / "generated_images" / thread_id
    return None


def _candidate(target: str, cwd: Path | None) -> Path | None:
    target = re.sub(r"""\s+(?:"[^"]*"|'[^']*')$""", "", target.strip()).strip("<>")
    target = target.replace(r"\(", "(").replace(r"\)", ")")
    if re.match(r"^/[A-Za-z]:[\\/]", target):
        target = target[1:]
    if target.startswith("/api/"):
        return None
    decoded, _ = decode_local_path(target)
    name = decoded or unquote(target)
    if not name or "\x00" in name or name.replace("\\", "/").startswith("//") or ":" in name[2:]:
        return None
    path = Path(name)
    if ".." in path.parts or path.suffix.lower() not in IMAGE_EXTENSIONS:
        return None
    if path.is_absolute():
        return path
    if not cwd or path.anchor or ":" in name:
        return None
    return cwd / path


def _check(path: Path, root: Path, thread_id: str, *, native=False) -> _Grant:
    # Check lexical scope *before* stat/resolve. Don't follow a link into a share
    # or treat a renamed directory as the original project after registration.
    if not path.is_relative_to(root) or root == Path(root.anchor):
        raise PermissionError(_DENIED)
    home = _home()
    generated = _generated(home, thread_id)
    codex_image = bool(home and (path.is_relative_to(home / "attachments")
                                or generated and path.is_relative_to(generated)))
    if home and path.is_relative_to(home) and not codex_image:
        raise PermissionError(_DENIED)
    if os.name == "nt":
        import ctypes
        # Reject mapped network drives as well as UNC paths, before any stat.
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) not in (2, 3, 6):
            raise PermissionError(_DENIED)
    if path.name.lower().startswith(("pair_qr", "pair-qr")):
        raise PermissionError(_DENIED)
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        name = part.lower().rstrip(" .")
        if (name in {".gemini", ".env", ".ssh", ".git", ".venv"} or name.startswith(".env.")
                or name == ".codex" and (not codex_image or current != home)):
            raise PermissionError(_DENIED)
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError(_DENIED)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError(_DENIED)
    # The shared resolver still enforces its denylist, root check and 50 MiB cap.
    resolved = resolve_allowed_media_path(path.as_uri(), allowed_roots=[root])
    suffix = resolved.suffix.lower()
    if resolved != path or suffix not in IMAGE_EXTENSIONS:
        raise PermissionError(_DENIED)
    # Never serve arbitrary text renamed .png. Inspect just the image header.
    expected = _FORMATS.get(suffix, suffix[1:].upper())
    with Image.open(resolved, formats=[expected]) as im:
        if im.width * im.height > pictures.MAX_PIXELS:
            raise PermissionError(_DENIED)
    return _Grant(thread_id, root, resolved, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size), native)


class MediaRegistry:
    """Private to one gateway lifetime. No user-provided paths in the download API."""

    def __init__(self, capacity: int = 512):
        self._capacity = max(1, capacity)
        self._lock = Lock()
        self._handles: OrderedDict[_Grant | _Reference | _Inline, str] = OrderedDict()
        self._grants: dict[str, _Grant | _Reference | _Inline] = {}
        self._legacy: dict[str, bytes] = {}
        self._bytes = 0

    def _register(self, grant: _Grant | _Reference | _Inline, payload=b"") -> str:
        with self._lock:
            if grant in self._handles:
                self._handles.move_to_end(grant)
                return self._handles[grant]
            handle = "codex-image-" + secrets.token_urlsafe(24)
            self._grants[handle] = grant
            self._handles[grant] = handle
            if payload:
                self._legacy[handle] = payload
                self._bytes += len(payload)
            while len(self._handles) > self._capacity or self._bytes > pictures.MAX_READ:
                _, old = self._handles.popitem(last=False)
                self._grants.pop(old)
                self._bytes -= len(self._legacy.pop(old, b""))
            return handle

    def rewrite(self, thread: dict, items: list[dict]) -> list[dict]:
        thread_id = thread.get("id")
        if not thread_id:
            return items
        cwd = local_path(thread.get("cwd"))
        workspace = Path(cwd) if cwd else None
        home = _home()
        roots = [r for r in (workspace, home / "attachments" if home else None, _generated(home, thread_id)) if r]
        remaining = 64

        def replace(match: re.Match) -> str:
            nonlocal remaining
            if match["code"] or not remaining:
                return match[0]
            _, marker, alt, target = match.groups()
            try:
                path = _candidate(target, workspace)
                if path is not None:
                    for root in roots:
                        if path.is_relative_to(root):
                            remaining -= 1
                            handle = self._register(_check(path, root, thread_id))
                            return f"{marker}[{alt}](/api/media?path={handle})"
            except (OSError, ValueError, RuntimeError, KeyError, Image.DecompressionBombError):
                pass
            return match[0]

        return [
            {**item, "text": LOCAL_LINK_RE.sub(replace, item["text"])}
            if item.get("role") == "assistant" and "](" in item.get("text", "") else item
            for item in items
        ]

    def local(self, tid: str, source: str, root: Path | None = None) -> str:
        """Use only native typed localImage attachments or our own staged files.

        Never call this for a path from plain user/assistant Markdown or HTTP.
        An explicit user attachment can legitimately be outside the project.
        """
        if not isinstance(source, str) or len(source) > 4096:
            raise PermissionError(_DENIED)
        source = source.removeprefix("\\\\?\\")
        if (source.startswith(("UNC\\", "\\\\", "//")) or "\x00" in source or ":" in source[2:]
                or (os.name == "nt" and not re.match(r"^[a-zA-Z]:[\\/]", source))):
            raise PermissionError(_DENIED)
        path = Path(source)
        if not path.is_absolute() or ".." in path.parts or path.suffix.lower() not in IMAGE_EXTENSIONS:
            raise PermissionError(_DENIED)
        return self._register(_check(path, root or path.parent, tid, native=True))

    def _native(self, tid, turn, item, part, index, generated, cwd):
        if part.get("type") == "localImage":
            return self.local(tid, part.get("path"))
        # Prefer the original saved file where the item belongs to this thread.
        # A saved-path field from the model cannot grant access outside it.
        if generated and part.get("savedPath"):
            for root in (_generated(_home(), tid), Path(cwd) if cwd else None):
                if root:
                    try:
                        return self.local(tid, part["savedPath"], root)
                    except (OSError, ValueError, RuntimeError, KeyError, Image.DecompressionBombError):
                        continue
        ref = part.get("imageRef")
        if isinstance(ref, dict):
            source = ref.get("sourceKey")
            if (ref.get("itemId") != item or ref.get("turnId") != turn or ref.get("index") != index
                    or not isinstance(turn, str) or not turn or not isinstance(item, str) or not item
                    or (source is not None and (not isinstance(source, str) or len(source) > 1024))):
                raise PermissionError(_DENIED)
            return self._register(_Reference(tid, turn, item, index, source, generated))
        if not generated and part.get("fileId"):
            raise ValueError("cloud attachment unavailable")
        value = part.get("result") if generated else part.get("url")
        data, mime = pictures.unpack(value, raw=generated)
        pictures.inspect(data, mime)
        return self._register(_Inline(tid, hashlib.sha256(data).digest()), data)

    def present(self, thread: dict, turns: list[dict], items: list[dict]) -> list[dict]:
        """Add opaque handles to already projected messages. Never copy raw tool fields."""
        items = self.rewrite(thread, items)
        by_id = {i["id"]: i for i in items}
        tid = thread["id"]
        cwd = local_path(thread.get("cwd"))
        left = 64
        for turn in reversed(turns):
            for row in reversed(turn.get("items") or []):
                if not isinstance(row, dict) or row.get("type") not in ("userMessage", "imageGeneration"):
                    continue
                target = by_id.get(row.get("id"))
                generated = row.get("type") == "imageGeneration"
                if not target or generated and row.get("status") != "completed":
                    continue
                mode = (row.get("moderation") or {}).get("display") or {}
                if mode.get("mode") in ("hide", "block"):
                    continue
                entries = []
                for index, part in enumerate([row] if generated else row.get("content") or []):
                    if not isinstance(part, dict) or part.get("type") not in ("localImage", "image", "imageGeneration"):
                        continue
                    if not left:
                        entries.append({"label": "本页图片较多，请在电脑查看"})
                        break
                    left -= 1
                    label = "Codex 生成图" if generated else "你发送的图片"
                    try:
                        handle = self._native(tid, turn.get("id"), row["id"], part, index, generated, cwd)
                        entries.append({"handle": handle, "label": label})
                    except FileNotFoundError:
                        entries.append({"label": "原图已失效"})
                    except (OSError, ValueError, RuntimeError, KeyError, Image.DecompressionBombError):
                        entries.append({"label": "此图片暂时无法预览"})
                if entries:
                    target["images"] = entries
                    if generated:
                        target.update(role="assistant", label="生成图片", text="")
                    elif target["text"] == "［非文本消息］":
                        target["text"] = ""
        return items

    def read(self, tid: str, handle: str) -> bytes | _Reference:
        with self._lock:
            grant = self._grants.get(handle)
            if not grant or grant.thread_id != tid:
                raise PermissionError(_DENIED)
            self._handles.move_to_end(grant)
            if isinstance(grant, _Reference):
                return grant
            if isinstance(grant, _Inline):
                return self._legacy[handle]
        path = self.resolve(handle, tid)
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if grant.identity != (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size):
                raise PermissionError(_DENIED)
            return stream.read(pictures.MAX_READ + 1)

    def resolve(self, handle: str, tid: str | None = None) -> Path:
        with self._lock:
            grant = self._grants.get(handle)
        if isinstance(grant, _Grant) and (not grant.native or grant.thread_id == tid):
            try:
                if _check(grant.path, grant.root, grant.thread_id, native=grant.native) == grant:
                    return grant.path
            except (OSError, ValueError, RuntimeError, KeyError, Image.DecompressionBombError):
                pass
        raise PermissionError(_DENIED)
