"""Local media/sticker path resolution, whitelist enforcement, and Markdown rewriting."""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import tempfile
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, quote, unquote, urlparse

from app.agy.projects import list_antigravity_projects
from app.config import PROJECT_ROOT, get_data_dir, load_settings

MAX_MEDIA_BYTES = 50 * 1024 * 1024

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".avif",
    ".ico",
}

FORCE_ATTACHMENT_EXTENSIONS = {
    ".svg",
    ".html",
    ".htm",
    ".xhtml",
    ".xml",
    ".js",
    ".mjs",
}

SENSITIVE_FILENAMES = {
    ".env",
    "auth.json",
    "internal_hook_secret.json",
    "sessions.json",
    "settings.json",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
}

SENSITIVE_SUFFIXES = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db-wal",
    ".db-shm",
}

CODE_SPAN_OR_FENCE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`")
MD_LINK_OR_IMG_RE = re.compile(r"(!?)\[([^\]\n]*)\]\((<[^>\n]+>|[^)\n]+)\)")
MEME_TAG_RE = re.compile(r"\[表情[:：]\s*([^\[\]\r\n]{1,120}?)\](?:\(https?://[^)\s]+\))?")
STICKER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_/\\]):([^:\[\]\s\x00-\x1f]{1,40}):(?![A-Za-z0-9_])")
FOLD_QUOTES_RE = re.compile(r"[\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f«»]")
LOOSE_CAPTION_STRIP_RE = re.compile(r"[\"' \t\r\n·・!！?？.,，。~～\-_]")
LINE_FRAGMENT_RE = re.compile(r"#(L\d+(?:-L?\d+)?)$", re.IGNORECASE)
WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[/\\]")

_sticker_cache: dict[str, object] = {
    "sig": None,
    "map": {},
}


def _expand_home_path(raw: str) -> Path | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s == "~":
        return Path.home()
    if s.startswith("~/") or s.startswith("~\\"):
        return Path.home() / s[2:]
    return Path(s)


def _read_meme_v2_config(config_path: Path | None = None) -> tuple[list[Path], list[str], float]:
    """Read agy-meme v2 packsDirs and activePacks from ~/.gemini/meme-config.json."""
    home = Path.home()
    cfg_path = config_path or (home / ".gemini" / "meme-config.json")
    default_packs_dir = home / ".gemini" / "meme-packs"
    bundled_packs_dir = home / ".gemini" / "config" / "plugins" / "agy-meme" / "packs"

    packs_dirs: list[Path] = []
    active_packs: list[str] = ["gemini-neko"]
    cfg_mtime = 0.0

    if cfg_path.is_file():
        try:
            cfg_mtime = float(cfg_path.stat().st_mtime)
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                raw_dirs = parsed.get("packsDirs")
                if isinstance(raw_dirs, list):
                    for item in raw_dirs:
                        expanded = _expand_home_path(str(item or ""))
                        if expanded is not None:
                            packs_dirs.append(expanded)
                raw_active = parsed.get("activePacks")
                if isinstance(raw_active, list):
                    cleaned_active = [str(p).strip() for p in raw_active if str(p or "").strip()]
                    if cleaned_active:
                        active_packs = cleaned_active
        except Exception:
            pass

    if not packs_dirs:
        packs_dirs.append(default_packs_dir)
    packs_dirs.append(bundled_packs_dir)

    deduped: list[Path] = []
    seen: set[str] = set()
    for d in packs_dirs:
        try:
            resolved = d.resolve()
        except Exception:
            resolved = d
        key = str(resolved).lower() if os.name == "nt" else str(resolved)
        if key not in seen:
            seen.add(key)
            deduped.append(resolved)
    return deduped, active_packs, cfg_mtime


def _fold_meme_caption(text: str) -> str:
    folded = FOLD_QUOTES_RE.sub('"', str(text or "").strip())
    return re.sub(r"\s+", " ", folded)


def _loose_meme_caption(text: str) -> str:
    return LOOSE_CAPTION_STRIP_RE.sub("", _fold_meme_caption(text)).lower()


def _lookup_sticker(raw_key: str, stickers: dict[str, Path]) -> Path | None:
    key = str(raw_key or "").strip()
    if not key or not stickers:
        return None
    direct = stickers.get(key)
    if direct is not None:
        return direct
    folded = _fold_meme_caption(key)
    if folded:
        direct_folded = stickers.get(folded)
        if direct_folded is not None:
            return direct_folded
    loose_target = _loose_meme_caption(key)
    if not loose_target:
        return None
    for cand_key, fpath in stickers.items():
        if _loose_meme_caption(cand_key) == loose_target:
            return fpath
    return None


def get_allowed_media_roots() -> list[Path]:
    """Return canonical whitelist root directories permitted for /api/media."""
    home = Path.home()
    meme_packs_dirs, _, _ = _read_meme_v2_config()
    candidates: list[Path] = [
        PROJECT_ROOT / "config" / "scratch",
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
        home / ".gemini" / "config" / "plugins" / "agy-meme" / "assets",
        home / ".gemini" / "config" / "agy-meme-data" / "images",
        home / ".gemini" / "meme-packs",
        *meme_packs_dirs,
    ]

    scratch = get_data_dir() / "scratch"
    if scratch.resolve() == get_data_dir().resolve() / "scratch":
        candidates.append(scratch)
    settings = load_settings()
    ws = (settings.workspace_dir or "").strip()
    if ws:
        candidates.insert(0, Path(ws))

    try:
        proj_info = list_antigravity_projects()
        for proj in proj_info.get("projects") or []:
            for folder in proj.get("folders") or []:
                f_str = str(folder or "").strip()
                if f_str:
                    candidates.append(Path(f_str))
    except Exception:
        pass

    roots: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except Exception:
            continue
        key = str(resolved).lower() if os.name == "nt" else str(resolved)
        if key not in seen:
            seen.add(key)
            roots.append(resolved)
    return roots


def is_denied_sensitive_path(resolved: Path) -> bool:
    """Reject AgyPocket secrets/config files, databases, env files, and private keys."""
    for cfg_root in (PROJECT_ROOT / "config", get_data_dir() / "runtime", get_data_dir() / "agents" / "phone-files"):
        try:
            if resolved.is_relative_to(cfg_root.resolve()):
                if cfg_root == PROJECT_ROOT / "config" and resolved.is_relative_to(cfg_root.resolve() / "scratch"):
                    continue
                return True
        except Exception:
            pass

    try:
        data_dir = get_data_dir().resolve()
        if resolved.parent == data_dir and resolved.suffix.lower() in {".json", ".tmp", ".log"}:
            return True
    except Exception:
        pass

    if any(part.lower() in {".git", ".ssh", ".venv"} for part in resolved.parts):
        return True
    name_lower = resolved.name.lower()
    if name_lower in SENSITIVE_FILENAMES or name_lower.startswith(".env."):
        return True
    if resolved.suffix.lower() in SENSITIVE_SUFFIXES:
        return True
    return False


def decode_local_path(raw: str) -> tuple[str, str]:
    """Decode a file:/// URI or Windows absolute path into (path_str, line_fragment).

    Returns ("", "") for web/non-local schemes or empty strings.
    """
    text = (raw or "").strip()
    if not text or "\x00" in text:
        return "", ""

    if text.startswith("<") and text.endswith(">") and len(text) > 2:
        text = text[1:-1].strip()

    fragment = ""
    frag_match = LINE_FRAGMENT_RE.search(text)
    if frag_match:
        fragment = f"#{frag_match.group(1)}"
        text = text[: frag_match.start()]

    if text.startswith("/api/media?"):
        text = parse_qs(text.partition("?")[2]).get("path", [""])[0]
    if not text.lower().startswith("file:"):
        text = unquote(text)
    if WIN_DRIVE_PATH_RE.match(text):
        return text, fragment

    try:
        parsed = urlparse(text)
    except ValueError:
        return "", ""
    if parsed.scheme.lower() == "file":
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            # UNC path
            path_part = unquote(parsed.path or "")
            return f"\\\\{parsed.netloc}{path_part.replace('/', chr(92))}", fragment
        path_str = unquote(parsed.path or "")
        if len(path_str) >= 3 and path_str[0] == "/" and path_str[1].isalpha() and path_str[2] == ":":
            path_str = path_str[1:]
        if os.name == "nt":
            path_str = path_str.replace("/", "\\")
        if not fragment and parsed.fragment:
            fragment = f"#{parsed.fragment}"
        return path_str, fragment

    if parsed.scheme:
        # Reject http://, https://, data:, javascript:, etc.
        return "", ""

    if text.startswith("/") or text.startswith("\\\\"):
        return text, fragment

    return "", ""


def resolve_allowed_media_path(
    raw_path: str,
    allowed_roots: Iterable[Path] | None = None,
) -> Path:
    """Resolve raw local path or file:/// URI and enforce whitelist & file checks."""
    decoded, _ = decode_local_path(raw_path)
    if not decoded or "\x00" in decoded or decoded.replace("\\", "/").startswith("//") or ":" in decoded[2:]:
        raise PermissionError("仅允许访问白名单内的本地绝对路径或 file:/// 资源")

    candidate = Path(decoded)
    if not candidate.is_absolute():
        raise PermissionError("拒绝相对路径访问")

    try:
        resolved = candidate.resolve()
    except Exception as exc:
        raise PermissionError("路径解析失败") from exc

    roots = list(allowed_roots) if allowed_roots is not None else get_allowed_media_roots()
    in_whitelist = False
    for root in roots:
        try:
            root_resolved = root.resolve()
        except Exception:
            continue
        if resolved.is_relative_to(root_resolved):
            in_whitelist = True
            break

    if not in_whitelist or is_denied_sensitive_path(resolved):
        raise PermissionError("目标路径不在允许访问的目录白名单内")

    if not resolved.is_file():
        raise FileNotFoundError("请求的媒体或文件不存在")

    size = resolved.stat().st_size
    if size > MAX_MEDIA_BYTES:
        raise ValueError("文件超过 50 MiB 传输限制")

    return resolved


def is_image_path(path_or_str: Path | str, mime_type: str = "") -> bool:
    """Return True if mime_type or extension indicates a safe inline raster image."""
    mime = (mime_type or "").strip().lower()
    if mime.startswith("image/") and "svg" not in mime:
        return True
    suffix = Path(str(path_or_str)).suffix.lower()
    return suffix in IMAGE_EXTENSIONS


def build_media_url(path: Path | str, download: bool = False) -> str:
    """Construct /api/media relative URL for frontend consumption."""
    encoded = quote(str(path), safe="")
    if download:
        return f"/api/media?path={encoded}&download=1"
    return f"/api/media?path={encoded}"


def resolve_media_items(raw, roots: list[Path]) -> list[dict[str, str]]:
    """Materialize inline raster images only, using content-addressed scratch files."""
    items = []
    for entry in raw if isinstance(raw, list) else [raw]:
        item = entry if isinstance(entry, dict) else {"uri": entry}
        ref = str(item.get("uri") or item.get("path") or item.get("file_path") or item.get("url") or "")
        mime = str(item.get("mime_type") or item.get("mimeType") or item.get("mime") or "").lower()
        data = item.get("base64") or item.get("data") or item.get("inline_data")
        if isinstance(data, dict):
            mime = str(data.get("mime_type") or data.get("mimeType") or mime).lower()
            data = data.get("data")
        if ref.startswith("data:"):
            data = ref
        try:
            if isinstance(data, str) and data and (not ref or ref.startswith("data:")):
                if data.startswith("data:"):
                    header, _, data = data.partition(",")
                    mime = header[5:].split(";")[0].lower()
                ext = mimetypes.guess_extension(mime)
                if ext not in IMAGE_EXTENSIONS or len(data) > 4 * ((MAX_MEDIA_BYTES + 2) // 3):
                    continue
                blob = base64.b64decode(data, validate=True)
                if not blob or len(blob) > MAX_MEDIA_BYTES:
                    continue
                directory = get_data_dir() / "scratch"
                if directory.resolve() != get_data_dir().resolve() / "scratch":
                    continue
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / (hashlib.sha256(blob).hexdigest() + ext)
                if not path.exists():
                    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
                        tmp.write(blob)
                    os.replace(tmp.name, path)
                ref = str(path)
            path = resolve_allowed_media_path(ref, roots)
        except (OSError, ValueError):
            continue
        image = is_image_path(path)
        items.append(dict(url=build_media_url(path, download=not image), name=path.name,
                          mime=mimetypes.guess_type(str(path))[0] or mime or "application/octet-stream",
                          kind="image" if image else "file"))
    return items


def _load_v2_pack_rows(pack_dir: Path) -> list[dict[str, str]]:
    """Read sticker rows from an agy-meme v2 pack (memes.json -> index.db -> image walk)."""
    memes_json = pack_dir / "memes.json"
    if memes_json.is_file():
        try:
            parsed = json.loads(memes_json.read_text(encoding="utf-8"))
            raw_rows = parsed.get("memes") if isinstance(parsed, dict) else parsed
            if isinstance(raw_rows, list) and raw_rows:
                return [r for r in raw_rows if isinstance(r, dict)]
        except Exception:
            pass

    index_db = pack_dir / "index.db"
    if index_db.is_file():
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"file:{index_db.as_posix()}?mode=ro", uri=True, timeout=1.5)
            rows = con.execute("SELECT path, file_name, caption FROM memes").fetchall()
            if rows:
                return [
                    {
                        "path": str(r[0] or ""),
                        "file_name": str(r[1] or ""),
                        "caption": str(r[2] or ""),
                    }
                    for r in rows
                ]
        except Exception:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    out: list[dict[str, str]] = []
    try:
        for fpath in sorted(pack_dir.rglob("*")):
            if not fpath.is_file():
                continue
            if fpath.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            rel = fpath.relative_to(pack_dir).as_posix()
            out.append({"path": rel, "file_name": fpath.name, "caption": fpath.stem})
    except Exception:
        pass
    return out


def _discover_v2_packs(
    packs_dirs: list[Path],
    active_packs: list[str],
) -> list[tuple[str, Path, float, float]]:
    discovered: dict[str, tuple[Path, float, float]] = {}
    for base in packs_dirs:
        if not base.is_dir():
            continue
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except Exception:
            continue
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            pack_id = entry.name
            if pack_id in discovered:
                continue
            memes_json = entry / "memes.json"
            index_db = entry / "index.db"
            has_memes_dir = (entry / "memes").is_dir()
            if not memes_json.is_file() and not index_db.is_file() and not has_memes_dir:
                continue
            mj_mtime = float(memes_json.stat().st_mtime) if memes_json.is_file() else 0.0
            db_mtime = float(index_db.stat().st_mtime) if index_db.is_file() else 0.0
            discovered[pack_id] = (entry, mj_mtime, db_mtime)

    ordered: list[tuple[str, Path, float, float]] = []
    seen_ids: set[str] = set()
    for pid in active_packs:
        if pid in discovered and pid not in seen_ids:
            entry, mj_m, db_m = discovered[pid]
            ordered.append((pid, entry, mj_m, db_m))
            seen_ids.add(pid)
    for pid in sorted(discovered.keys(), key=str.lower):
        if pid not in seen_ids:
            entry, mj_m, db_m = discovered[pid]
            ordered.append((pid, entry, mj_m, db_m))
            seen_ids.add(pid)
    return ordered


def load_sticker_map(
    assets_dir: Path | None = None,
    data_dir: Path | None = None,
    meme_config_path: Path | None = None,
    packs_dirs: Iterable[Path] | None = None,
) -> dict[str, Path]:
    """Load read-only mapping of sticker caption/name -> local image file path (agy-meme v2 & v1)."""
    target_assets = assets_dir or (
        Path.home() / ".gemini" / "config" / "plugins" / "agy-meme" / "assets" / "sticker"
    )
    target_data = data_dir or Path(
        os.getenv("PLUGIN_DATA") or (Path.home() / ".gemini" / "config" / "agy-meme-data")
    )

    load_v2 = packs_dirs is not None or (assets_dir is None and data_dir is None)
    v2_packs: list[tuple[str, Path, float, float]] = []
    v2_cfg_mtime = 0.0
    if load_v2:
        if packs_dirs is not None:
            resolved_dirs = [Path(p) for p in packs_dirs]
            active_packs = ["gemini-neko"]
        else:
            resolved_dirs, active_packs, v2_cfg_mtime = _read_meme_v2_config(meme_config_path)
        v2_packs = _discover_v2_packs(resolved_dirs, active_packs)

    index_path = target_assets / "stickers_index.json"
    db_path = target_data / "collection.sqlite3"
    idx_mtime = index_path.stat().st_mtime if index_path.is_file() else 0.0
    db_mtime = db_path.stat().st_mtime if db_path.is_file() else 0.0
    v2_sig = tuple((pid, str(pdir), mj_m, db_m) for pid, pdir, mj_m, db_m in v2_packs)
    sig = (str(target_assets), idx_mtime, str(target_data), db_mtime, v2_cfg_mtime, v2_sig)

    if _sticker_cache["sig"] == sig and isinstance(_sticker_cache["map"], dict):
        return _sticker_cache["map"]  # type: ignore[return-value]

    mapping: dict[str, Path] = {}

    # 1. agy-meme v2 packs (memes.json / index.db / image walk)
    for _pid, pack_dir, _mj_m, _db_m in v2_packs:
        try:
            pack_root = pack_dir.resolve()
        except Exception:
            continue
        for row in _load_v2_pack_rows(pack_root):
            rel_raw = str(row.get("path") or "").strip()
            if not rel_raw:
                continue
            try:
                fpath = (pack_root / rel_raw).resolve()
            except Exception:
                continue
            if not fpath.is_relative_to(pack_root) or not fpath.is_file():
                continue
            if fpath.suffix.lower() not in IMAGE_EXTENSIONS:
                continue

            caption = str(row.get("caption") or "").strip()
            fname = str(row.get("file_name") or fpath.name).strip()
            stem = Path(fname).stem if fname else fpath.stem

            if caption and caption not in mapping:
                mapping[caption] = fpath
            if stem and stem not in mapping:
                mapping[stem] = fpath

    # 2. Legacy agy-meme v1 stickers_index.json & collection.sqlite3
    if index_path.is_file():
        try:
            items = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(items, list):
                for row in items:
                    if not isinstance(row, dict):
                        continue
                    name = str(row.get("name") or "").strip()
                    fname = str(row.get("filename") or "").strip()
                    if not name or not fname:
                        continue
                    fpath = (target_assets / fname).resolve()
                    if fpath.is_file() and name not in mapping:
                        mapping[name] = fpath
        except Exception:
            pass

    images_dir = target_data / "images"
    if db_path.is_file() and images_dir.is_dir():
        import hashlib

        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
            rows = con.execute("SELECT name, ext, image FROM stickers").fetchall()
            for name_raw, ext_raw, blob in rows:
                name = str(name_raw or "").strip()
                ext = str(ext_raw or "").strip().lstrip(".")
                if not name or not ext or not isinstance(blob, (bytes, bytearray)):
                    continue
                digest = hashlib.sha256(bytes(blob)).hexdigest()
                img_path = (images_dir / f"{digest}.{ext}").resolve()
                if img_path.is_file() and name not in mapping:
                    mapping[name] = img_path
        except Exception:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    _sticker_cache["sig"] = sig
    _sticker_cache["map"] = mapping
    return mapping


def _split_markdown_target(raw_target: str) -> str:
    t = raw_target.strip()
    if t.startswith("<") and t.endswith(">"):
        return t[1:-1].strip()
    m = re.match(r'^(.+?)\s+(?:"[^"]*"|\'[^\']*\')$', t)
    if m:
        return m.group(1).strip()
    return t


def rewrite_markdown_media(
    text: str,
    allowed_roots: Iterable[Path] | None = None,
    sticker_map: dict[str, Path] | None = None,
) -> str:
    """Rewrite local file:/// or Windows path Markdown links/images and :sticker: tokens."""
    if not text:
        return text

    roots = list(allowed_roots) if allowed_roots is not None else get_allowed_media_roots()
    stickers = sticker_map if sticker_map is not None else load_sticker_map()

    masked: list[str] = []

    def _mask(value: str) -> str:
        idx = len(masked)
        masked.append(value)
        return f"\x00AGYMASK{idx}\x00"

    # 1. Protect fenced code blocks & inline code spans
    working = CODE_SPAN_OR_FENCE_RE.sub(lambda m: _mask(m.group(0)), text)

    # 2. Rewrite Markdown images & links referencing allowed local paths
    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(2)
        target = _split_markdown_target(match.group(3))
        decoded, frag = decode_local_path(target)
        if not decoded:
            relative = Path(unquote(target))
            if relative.anchor or ":" in target or ".." in relative.parts or not is_image_path(relative):
                return match.group(0)
            target = next((str(root / relative) for root in roots if (root / relative).is_file()), "")
            if not target:
                return match.group(0)
        try:
            resolved = resolve_allowed_media_path(target, allowed_roots=roots)
        except Exception:
            return match.group(0)

        if is_image_path(resolved):
            alt = label or resolved.name
            return _mask(f"![{alt}]({build_media_url(resolved, download=False)})")

        disp_label = label or resolved.name
        if frag and frag.lower() not in disp_label.lower():
            disp_label = f"{disp_label}{frag}"
        return _mask(f"[{disp_label}]({build_media_url(resolved, download=True)})")

    working = MD_LINK_OR_IMG_RE.sub(_replace_link, working)

    # 3. Replace known agy-meme v2 `[表情: ...]` tags and legacy `:sticker:` tokens outside code/links
    if stickers:
        def _replace_meme_tag(match: re.Match[str]) -> str:
            caption = match.group(1).strip()
            fpath = _lookup_sticker(caption, stickers)
            if not fpath:
                return match.group(0)
            try:
                resolved = resolve_allowed_media_path(str(fpath), allowed_roots=roots)
            except Exception:
                return match.group(0)
            safe_alt = caption.replace("[", "").replace("]", "").strip() or resolved.stem
            return _mask(f"![agy-meme · {safe_alt}]({build_media_url(resolved, download=False)})")

        working = MEME_TAG_RE.sub(_replace_meme_tag, working)

        def _replace_sticker(match: re.Match[str]) -> str:
            name = match.group(1)
            fpath = stickers.get(name)
            if not fpath:
                return match.group(0)
            try:
                resolved = resolve_allowed_media_path(str(fpath), allowed_roots=roots)
            except Exception:
                return match.group(0)
            return _mask(f"![agy-meme · {name}]({build_media_url(resolved, download=False)})")

        working = STICKER_TOKEN_RE.sub(_replace_sticker, working)

    # 4. Restore masked spans
    for idx, original in enumerate(masked):
        working = working.replace(f"\x00AGYMASK{idx}\x00", original)

    return working
