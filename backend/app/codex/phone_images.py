"""Cooperative desktop hooks carry text. Stage phone photos as exact local references."""
from __future__ import annotations

from contextlib import suppress
from pathlib import Path
import os
import re
import stat
import threading
import time
from uuid import UUID

from fastapi import HTTPException

from app.codex import relay
from app.config import get_data_dir

_MARK = "\n\n[AgyPocket 手机图片 · 在本机按需查看，临时文件保留 24 小时]"
_FILE = re.compile(r"[a-f0-9]{32}-[a-f0-9]{32}-[0-3]\.(?:jpg|png|webp)")
_POOL = 128 * 1024 * 1024
_lock = threading.RLock()


def _folder(create=False):
    root = get_data_dir()
    folder = root / "agents" / "phone-images"
    for p in (folder.parent, folder):
        if create:
            p.mkdir(mode=0o700, exist_ok=True)
        info = p.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise PermissionError("invalid image store")
    return folder


def _files(tid, mid):
    stem = UUID(str(tid)).hex + "-" + UUID(str(mid)).hex + "-"
    return sorted(p for p in _folder().glob(stem + "*") if _FILE.fullmatch(p.name))


def prune():
    with _lock, suppress(OSError):
        size = 0
        for item in _folder().iterdir():
            if not _FILE.fullmatch(item.name):
                continue
            with suppress(OSError):
                info = item.lstat()
                if not stat.S_ISREG(info.st_mode):
                    continue
                if info.st_mtime <= time.time() - 86400:
                    item.unlink()
                else:
                    size += info.st_size
        return size
    return 0


def remove(tid, mid):
    with _lock, suppress(OSError, ValueError):
        for path in _files(tid, mid):
            with suppress(OSError):
                path.unlink()


def _note(files):
    return _MARK + "".join(f"\n{file}" for file in files)


def send(tid, turn, mid, text, images):
    with _lock:
        created = []
        try:
            folder = _folder(True)
            if prune() + sum(len(p.data) for p in images) > _POOL:
                raise HTTPException(409, "手机图片临时空间已满，请稍后再试。")
            if _files(tid, mid):
                raise HTTPException(409, "图片已提交过，请核对手机追加记录。")
            for i, image in enumerate(images):
                path = folder / f"{UUID(tid).hex}-{UUID(mid).hex}-{i}{image.suffix}"
                with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
                                       0o600), "wb") as f:
                    created.append(path)
                    f.write(image.data)
            relay.send(tid, turn, mid, (text.strip() or "图片") + _note(created))
        except Exception as exc:
            for path in created:
                with suppress(OSError):
                    path.unlink()
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(409, "暂存图片失败，消息未发出。") from exc


def present(tid, receipts, media):
    """Trust only the exact files we created for the corresponding receipt."""
    with _lock:
        for item in receipts["items"]:
            text = item["text"]
            if _MARK not in text:
                continue
            item["text"] = text.rsplit(_MARK, 1)[0] or "图片"
            try:
                files = _files(tid, item["id"])
                if not files or not text.endswith(_note(files)):
                    raise ValueError("missing image")
                item["images"] = [
                    {"handle": media.local(tid, str(p), _folder()), "label": "手机追加的图片", "temporary": True}
                    for p in files
                ]
            except (OSError, ValueError, RuntimeError, KeyError):
                item["images"] = [{"label": "原图已失效"}]
    return receipts
