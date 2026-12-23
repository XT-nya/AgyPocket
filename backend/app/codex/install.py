"""Desktop-only installer for the three reviewed AgyPocket command hooks.

Nothing here is exposed as a phone endpoint. Use the public Codex hooks/list
and config/batchWrite operations after an explicit local user review.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import time
from uuid import uuid4

from app.config import PROJECT_ROOT, get_data_dir, load_settings
from app.codex import relay
from app.codex.transport import CodexTransport


EVENTS = ("UserPromptSubmit", "PostToolUse", "Stop")
NAMES = {"userPromptSubmit": "UserPromptSubmit", "postToolUse": "PostToolUse", "stop": "Stop"}
SOURCE = PROJECT_ROOT / "plugin" / "codex-pocket-bridge" / "hooks" / "relay.py"


def home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").absolute()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def spec():
    payload = SOURCE.read_bytes()
    sha = digest(payload)
    dest = get_data_dir() / "agents" / "hooks" / sha / "relay.py"
    paths = [str(Path(sys.executable).absolute()), str(dest), str(relay.path())]
    if any(any(c in arg for c in "\r\n\x00") for arg in paths):
        raise ValueError("invalid path")
    if os.name == "nt":
        quote = lambda text: "'" + text.replace("'", "''") + "'"
        prefix = "& "
    else:
        quote, prefix = shlex.quote, ""
    cmd = prefix + quote(paths[0]) + " -I -S -X utf8 " + quote(paths[1]) + " " + quote(paths[2])
    groups = {}
    for name in EVENTS:
        handler = {"type": "command", "command": cmd, "timeout": 5}
        if name == "UserPromptSubmit":
            handler["async"] = True
        if name == "PostToolUse":
            handler["additionalContextLimit"] = 0
        groups[name] = {"hooks": [handler]}
    return dest, sha, groups


def _original(path):
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError("unsafe file")
    return path.read_bytes() if path.exists() else None


def _read():
    path = home() / "hooks.json"
    content = _original(path)
    data = json.loads(content.decode("utf-8-sig")) if content is not None else {"hooks": {}}
    if not isinstance(data, dict) or not isinstance(data.setdefault("hooks", {}), dict):
        raise ValueError("format")
    for event in EVENTS:
        if not isinstance(data["hooks"].get(event, []), list):
            raise ValueError("format")
    return path, content, data


def _replace(path, content):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(content)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def state():
    dest, sha, groups = spec()
    path, _, config = _read()
    found = sum(group in config["hooks"].get(name, []) for name, group in groups.items())
    return {"installed": found == len(EVENTS) and _original(dest) == SOURCE.read_bytes(),
            "partial": bool(found) and found != len(EVENTS), "digest": sha,
            "file": str(path), "source": str(SOURCE), "command": groups["Stop"]["hooks"][0]["command"]}


def _backup(path, content, folder):
    if content is not None:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (folder / path.name).open("xb") as stream:
            stream.write(content)
        if (folder / path.name).read_bytes() != content:
            raise ValueError("backup verification failed")


def _merge(enable, sha):
    dest, current, groups = spec()
    if sha != current:
        raise ValueError("review changed")
    path, original, root = _read()
    folder = home() / "agypocket-backups" / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
    for name, group in groups.items():
        values = root["hooks"].get(name, [])
        if values.count(group) > 1:
            raise ValueError("duplicate configuration")
        if enable and group not in values:
            values.append(group)
            root["hooks"][name] = values
        if not enable and group in values:
            values.remove(group)
    if enable:
        file = _original(dest)
        if file is None:
            payload = SOURCE.read_bytes()
            if digest(payload) != current:
                raise ValueError("script changed")
            _replace(dest, payload)
        if digest(_original(dest)) != current:
            raise ValueError("script changed")
    content = (json.dumps(root, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _backup(path, original, folder)
    config_file = home() / "config.toml"
    _backup(config_file, _original(config_file), folder)
    if _original(path) != original:
        raise ValueError("conflicting edits")
    if enable or original is not None:
        _replace(path, content)
    return folder, content, original


async def _ignored(*_):
    return None


async def _listed(rpc):
    page = await rpc.call("hooks/list", {"cwds": [str(PROJECT_ROOT)]})
    entries = page.get("data", [])
    if len(entries) != 1 or entries[0].get("errors"):
        raise ValueError("Codex cannot validate hook file")
    target = (home() / "hooks.json").resolve()
    return [x for x in entries[0]["hooks"] if x["source"] == "user"
            and Path(x["sourcePath"]).resolve() == target and x.get("eventName") in NAMES]


def _match(rows, sha):
    dest, current, groups = spec()
    path, _, config = _read()
    if current != sha or digest(_original(dest)) != sha:
        raise ValueError("definition changed")
    # Check Codex's exact source, event, matcher group and handler indices.
    # Never select a handler by display order or a substring of its command.
    selected = []
    event_keys = {"UserPromptSubmit": "user_prompt_submit", "PostToolUse": "post_tool_use", "Stop": "stop"}
    for name, group in groups.items():
        values = config["hooks"].get(name, [])
        if values.count(group) != 1:
            raise ValueError("definition missing")
        expected = f"{path}:{event_keys[name]}:{values.index(group)}:0"
        matches = [x for x in rows if NAMES[x["eventName"]] == name and x["key"] == expected]
        if len(matches) != 1:
            raise ValueError("cannot identify the reviewed handler")
        entry = matches[0]
        if (not entry["enabled"] or entry.get("isManaged") or entry.get("pluginId")
                or entry.get("matcher") or entry["timeoutSec"] != 5):
            raise ValueError("unexpected hook definition")
        selected.append(entry)
    return selected


async def verify():
    result = state()
    if not result["installed"]:
        return {**result, "trusted": False}
    rpc = CodexTransport(_ignored, executable=load_settings().codex_path)
    try:
        rows = _match(await _listed(rpc), result["digest"])
        return {**result, "trusted": all(row["trustStatus"] == "trusted" for row in rows)}
    finally:
        await rpc.close()


async def configure(enable, reviewed_sha, *, trust=False):
    """Call only from the desktop review action. Never trust other hooks."""
    if type(enable) is not bool or type(trust) is not bool:
        raise ValueError("invalid action")
    folder, content, original = _merge(enable, reviewed_sha)
    port = relay.setup()
    if not enable:
        port.enable(False)
        return {"installed": False, "trusted": False}
    if not trust:
        port.enable(True)
        return state()
    rpc = CodexTransport(_ignored, executable=load_settings().codex_path)
    try:
        rows = _match(await _listed(rpc), reviewed_sha)
        if _original(home() / "hooks.json") != content:
            raise ValueError("hook definitions changed")
        updates = {x["key"]: {"trusted_hash": x["currentHash"]} for x in rows if x["trustStatus"] != "trusted"}
        if updates:
            config_file = home() / "config.toml"
            before = folder / "config.toml"
            baseline = before.read_bytes() if before.exists() else None
            if _original(config_file) != baseline:
                raise ValueError("settings changed")
            reply = await rpc.call("config/batchWrite", {
                "edits": [{"keyPath": "hooks.state", "mergeStrategy": "upsert", "value": updates}],
                "reloadUserConfig": True,
            })
            if reply["status"] != "ok":
                raise ValueError("settings not applied")
        actual = _match(await _listed(rpc), reviewed_sha)
        if not all(x["trustStatus"] == "trusted" for x in actual):
            raise ValueError("review required")
        port.enable(True)
        return {**state(), "trusted": True}
    except Exception:
        if _original(home() / "hooks.json") == content:
            previous = original if original is not None else b'{"hooks":{}}\n'
            _replace(home() / "hooks.json", previous)
        raise
    finally:
        await rpc.close()
