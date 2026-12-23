"""Display-only Codex file cards. A card is never a download authorization."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import unquote

from app.agy.media import decode_local_path, is_denied_sensitive_path
from app.codex.catalog import local_path, standalone_root
from app.codex.media import LOCAL_LINK_RE

# A successful native fileChange/add may announce a new document without a
# Markdown link. Code and data files require an explicit link in the answer.
_DOCUMENTS = set("""
    .pdf .docx .doc .odt .rtf .xlsx .xls .ods .pptx .ppt .odp .epub .csv .tsv .md .txt
    .zip .7z .tar .gz .rar .tgz .bz2 .xz .zst .html .htm .svg .mp4 .m4v .mov .webm
    .mkv .avi .mp3 .wav .m4a .ogg .flac .aac .srt .vtt .glb .gltf .obj .stl .blend
    .psd .ai .eps .tif .tiff .heic .drawio .excalidraw
""".split())
_LINKED = _DOCUMENTS | set("""
    .json .geojson .xml .tex .ipynb .py .ts .tsx .js .jsx .css .vue .rs .go .java .kt
    .c .h .cpp .hpp .cs .swift .dart .sql .diff .patch .mjs .r .parquet .feather
""".split())
_PRIVATE = re.compile(
    r"(?:^|[._ -])(?:auth|credentials?|secrets?|cookies?|sessions?|passwords?|tokens?|"
    r"private[-_ ]?key|api[-_ ]?keys?|config|settings|keychain|keyring|pair[-_ ]?qr)(?:[._ -]|$)", re.I)
_UNSAFE = re.compile(r'[\x00-\x1f\x7f\\\/<>:"|?*\u202a-\u202e\u2066-\u2069]')
_TURN = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_reserved = getattr(os.path, "isreserved", lambda path: path.is_reserved())
# Standalone output paths, including a drive letter after a short Chinese label.
_PATH_LINE = re.compile(
    r"(?m)^(?:[ \t>*-]*)(?:[^\n\r:：]{1,32}[:：][ \t]*)?"
    r"(?P<target>(?:/?[a-zA-Z]:[\\/]|file:///|/(?!/))[^\r\n]{1,4096}?)[。 \t]*\r?$")
MISSING = "文件已变更、移走或不可用，请重新同步会话。"


def _workspace(thread: dict) -> Path | None:
    cwd = local_path(thread.get("cwd"))
    if not cwd:
        return None
    root = Path(cwd)
    if root == Path.home():
        root = standalone_root()
    if not root.is_absolute() or root == Path(root.anchor):
        return None
    return root


def _candidate(raw: str, root: Path, *, link: bool) -> Path | None:
    if not isinstance(raw, str) or not raw or len(raw) > 4096:
        return None
    if link:
        raw = re.sub(r"""\s+(?:"[^"]*"|'[^']*')$""", "", raw.strip()).strip("<>")
        raw = raw.replace(r"\(", "(").replace(r"\)", ")")
        if raw.startswith("/api/"):
            return None
        decoded, line = decode_local_path(raw)
        if line:
            return None
        raw = decoded or unquote(raw)
    else:
        raw = raw.removeprefix("\\\\?\\")
    if re.match(r"^/[a-zA-Z]:[\\/]", raw):
        raw = raw[1:]
    if raw.startswith(("\\", "//")) or "\x00" in raw:
        return None
    path = Path(raw)
    if ".." in path.parts or path.suffix.lower() not in (_LINKED if link else _DOCUMENTS):
        return None
    if not path.is_absolute():
        if path.anchor or ":" in raw:
            return None
        path = root / path
    if not path.is_relative_to(root):
        return None
    return path


def _identity(info: os.stat_result) -> tuple[int, ...]:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError(MISSING)
    # On Windows lstat and fstat can disagree about st_ctime (creation
    # versus change time). Use the explicit birth time there when available.
    stamp = getattr(info, "st_birthtime_ns", 0) if os.name == "nt" else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp


def _inspect(path: Path, root: Path) -> tuple[int, ...]:
    # Scope and path syntax are checked before touching the filesystem. Never
    # stat a network share or resolve through a symlink, junction or cloud stub.
    if not path.is_relative_to(root) or root == Path(root.anchor):
        raise PermissionError(MISSING)
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) not in (2, 3, 6):
            raise PermissionError(MISSING)
    home = local_path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"))
    if home and path.is_relative_to(Path(home)):
        raise PermissionError(MISSING)
    if _PRIVATE.search(path.name) or len(path.name.encode("utf-8")) > 255:
        raise PermissionError(MISSING)
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if (part.startswith(".") or part.rstrip(" .") != part or _UNSAFE.search(part)
                or part.casefold() in {"appdata", "node_modules", "secrets", "credentials", "__pycache__"}
                or os.name == "nt" and (_reserved(current) or re.search(r"~[0-9]", part))):
            raise PermissionError(MISSING)
        info = current.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE)):
            raise PermissionError(MISSING)
    if is_denied_sensitive_path(path):
        raise PermissionError(MISSING)
    return _identity(info)


@dataclass(frozen=True)
class Output:
    tid: str
    turn: str
    root: Path
    path: Path
    identity: tuple[int, ...]

    @property
    def handle(self) -> str:
        # Stable across restarts. The server reproduces it from the original
        # turn and current filesystem metadata, never from a client path.
        key = repr((self.tid, self.turn, os.path.normcase(self.path), self.identity))
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]

    def card(self) -> dict:
        return {"handle": self.handle, "turn": self.turn, "name": self.path.name, "size": self.identity[2]}

    def open(self, thread: dict) -> BinaryIO:
        if thread["id"] != self.tid or _workspace(thread) != self.root or _inspect(self.path, self.root) != self.identity:
            raise PermissionError(MISSING)
        file = self.path.open("rb")
        try:
            if _identity(os.fstat(file.fileno())) != self.identity:
                raise PermissionError(MISSING)
            return file
        except BaseException:
            file.close()
            raise


def _mark_reply(item: dict, attach) -> None:
    """Collapse local destinations to captions, retaining the rest of the Markdown."""
    text = item["text"]
    if not any(sign in text for sign in ("](", "`", "/", "\\")):
        return

    def line(match: re.Match) -> str:
        output = attach(match["target"], item)
        return match[0].replace(match["target"], output.path.name) if output else match[0]

    parts, start = [], 0
    for match in LOCAL_LINK_RE.finditer(text):
        parts.append(_PATH_LINE.sub(line, text[start:match.start()]))
        original = match[0]
        if match["code"]:
            # A single inline path or bare document name may be the only
            # reference. Never treat a fenced command/example as a file.
            if original.startswith("`") and not original.startswith("``"):
                value = original[1:-1]
                if "/" in value or "\\" in value or Path(value).suffix.lower() in _DOCUMENTS:
                    output = attach(value, item)
                    if output:
                        original = f"`{output.path.name}`"
        elif not match[2]:
            output = attach(match[4], item)
            if output:
                original = match[3] or output.path.name
        parts.append(original)
        start = match.end()
    parts.append(_PATH_LINE.sub(line, text[start:]))
    item["text"] = "".join(parts)


def _published(row: dict) -> bool:
    moderation = row.get("moderation") or {}
    mode = (moderation.get("display") or {}).get("mode")
    return mode not in ("hide", "block") and (not moderation.get("moderated") or mode == "show")


def project(thread: dict, turns: list[dict], items: list[dict]) -> dict[str, Output]:
    """Attach metadata to the display projection without opening any files."""
    root = _workspace(thread)
    if not root or not thread.get("id"):
        return {}
    by_id = {item["id"]: item for item in items}
    found: dict[str, Output] = {}
    budget = 96
    for turn in reversed(turns):
        turn_id = turn.get("id")
        if not isinstance(turn_id, str) or not _TURN.fullmatch(turn_id):
            continue
        rows = [row for row in turn.get("items") or [] if isinstance(row, dict)
                and row.get("type") in ("agentMessage", "fileChange") and row.get("id") in by_id and _published(row)]
        replies = [by_id[row["id"]] for row in rows if row["type"] == "agentMessage"
                   and row.get("phase") != "commentary" and by_id[row["id"]]["role"] == "assistant"
                   and by_id[row["id"]]["status"] == "completed"]
        seen: dict[Path, Output | None] = {}

        def attach(value: str, to: dict, *, link: bool = True) -> Output | None:
            nonlocal budget
            if not budget:
                return None
            try:
                path = _candidate(value, root, link=link)
                if path is None:
                    return None
                if path in seen:
                    return seen[path]
                seen[path] = None
                budget -= 1
                output = Output(thread["id"], turn_id, root, path, _inspect(path, root))
                seen[path] = output
                found[output.handle] = output
                to.setdefault("files", []).append(output.card())
                return output
            except (OSError, ValueError, RuntimeError, OverflowError):
                return None

        for reply in replies:
            _mark_reply(reply, attach)
        for row in rows:
            if row["type"] != "fileChange" or row.get("status") != "completed":
                continue
            owner = replies[-1] if replies else by_id[row["id"]]
            for change in row.get("changes") or []:
                if isinstance(change, dict) and (change.get("kind") or {}).get("type") == "add":
                    attach(change.get("path"), owner, link=False)
        if not budget:
            break
    return found


@dataclass
class _Ticket:
    device: str
    file: Output
    expires: float
    android: bool


class Downloads:
    """Short-lived tickets are issued only by authenticated, intentional POSTs."""

    def __init__(self):
        self.pending: OrderedDict[str, _Ticket] = OrderedDict()

    def issue(self, device: str, output: Output, *, android: bool = False) -> str:
        now = time.monotonic()
        while self.pending and (len(self.pending) >= 128 or next(iter(self.pending.values())).expires <= now):
            self.pending.popitem(last=False)
        key = secrets.token_urlsafe(24)
        self.pending[key] = _Ticket(device, output, now + 60, android)
        return key

    def take(self, key: str, tid: str, device: str) -> tuple[Output, bool]:
        ticket = self.pending.get(key)
        if not ticket or ticket.device != device or ticket.file.tid != tid or ticket.expires <= time.monotonic():
            raise PermissionError(MISSING)
        if ticket.android:
            # The app's WebView first requests attachment headers. Its existing
            # DownloadListener then reopens the URL using the same device cookie.
            ticket.android = False
            return ticket.file, True
        del self.pending[key]
        return ticket.file, False
