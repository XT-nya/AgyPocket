"""Attach a second client to the opted-in desktop app-server. Never launch it."""
from __future__ import annotations

import json
import logging
import os
import re
import socket
from contextlib import suppress
from pathlib import Path

import psutil
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect


def directory() -> Path:
    root = os.getenv("LOCALAPPDATA") if os.name == "nt" else None
    return (Path(root) if root else Path.home() / ".local/share") / "AgyPocket" / "codex-direct"


def _owner(pid: int, binary: Path) -> psutil.Process:
    proc = psutil.Process(pid)
    account = psutil.Process().username()
    if proc.username() != account or Path(proc.exe()) != binary:
        raise ValueError("unexpected executable")
    parent = proc.parent()
    if parent and parent.name().lower() == "agypocket.codexhost.exe":
        if parent.username() != account:
            raise ValueError("unexpected host")
        parent = parent.parent()
    if not parent or parent.username() != account or parent.name().lower() not in {
        "chatgpt.exe", "codex.exe", "chatgpt", "codex",
    } or Path(parent.exe()).parent != binary.parent.parent:
        raise ValueError("not a desktop child")
    return proc


def _check_socket(proc, sock, port):
    # Check the accepted half of this exact connection before sending a bearer.
    # This also closes the port-reuse race between discovery and connect().
    local = sock.getsockname()
    for conn in proc.net_connections(kind="tcp4"):
        if (conn.status == psutil.CONN_ESTABLISHED and conn.raddr == local
                and conn.laddr == ("127.0.0.1", port) and proc.is_running()):
            return
    raise ValueError("socket owner mismatch")


class DirectConnection:
    def __init__(self, ws):
        self.ws = ws

    def poll(self):
        # websockets 13 lacks close_code. The reader detaches on EOF there.
        return None if getattr(self.ws, "close_code", None) is None else 0

    def receive(self):
        try:
            return self.ws.recv()
        except WebSocketException as exc:
            raise OSError("disconnected") from exc

    def send(self, text: str):
        try:
            self.ws.send(text)
        except WebSocketException as exc:
            raise OSError("disconnected") from exc

    def close(self):
        self.ws.close()


def _live_endpoint(binary: Path, root: Path) -> dict:
    # A temporary helper can remove the shared descriptor on exit. Recover only
    # a unique opted-in app-server with its actual desktop relay still connected.
    matches = []
    for candidate in psutil.process_iter(["name"]):
        if (candidate.info["name"] or "").casefold() != binary.name.casefold():
            continue
        with suppress(psutil.Error, ValueError, OSError, IndexError):
            proc = _owner(candidate.pid, binary)
            host = proc.parent()
            if not host or host.name().casefold() != "agypocket.codexhost.exe":
                continue
            args = proc.cmdline()
            path = Path(args[args.index("--ws-token-file") + 1])
            endpoint = re.fullmatch(r"ws://127\.0\.0\.1:([0-9]{4,5})", args[args.index("--listen") + 1])
            if not endpoint or path.parent != root or path.suffix != ".token" or not path.is_file():
                continue
            port = int(endpoint[1])
            if any(c.status == psutil.CONN_ESTABLISHED and c.raddr == ("127.0.0.1", port)
                   for c in host.net_connections(kind="tcp4")):
                matches.append(dict(pid=proc.pid, port=port, session=path.stem))
    if len(matches) != 1:
        raise ValueError("no unique connected desktop host")
    return matches[0]


def attach(binary: Path, max_frame: int) -> DirectConnection:
    # Local-only rendezvous. No host, path, bearer or pid is supplied by the phone.
    root = directory()
    try:
        meta = json.loads((root / "owner.json").read_text(encoding="utf-8-sig"))
        if isinstance(meta, dict) and type(meta.get("pid")) is int and not psutil.pid_exists(meta["pid"]):
            raise FileNotFoundError()
    except FileNotFoundError:
        meta = _live_endpoint(binary, root)
    pid, port, name = meta["pid"], meta["port"], meta["session"]
    if (type(pid) is not int or pid <= 0 or type(port) is not int or not 1024 <= port <= 65535
            or not re.fullmatch(r"[a-f0-9]{32}", name)):
        raise ValueError("invalid session")
    proc = _owner(pid, binary)
    url = f"ws://127.0.0.1:{port}"
    path = root / (name + ".token")
    args = proc.cmdline()
    if "app-server" not in args or not all(
        args.count(k) == 1 and args[args.index(k) + 1] == v
        for k, v in [("--listen", url), ("--ws-auth", "capability-token"), ("--ws-token-file", str(path))]
    ):
        raise ValueError("unexpected transport")
    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    try:
        _check_socket(proc, sock, port)
        token = path.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
            raise ValueError("invalid capability")
        # A preconnected socket disallows proxy routing and redirection. Disable
        # protocol debug logs, including the Authorization handshake header.
        logger = logging.Logger("codex-direct")
        logger.disabled = True
        ws = connect(url, sock=sock, additional_headers={"Authorization": "Bearer " + token},
                     compression=None, open_timeout=4, close_timeout=1, max_size=max_frame, logger=logger)
        return DirectConnection(ws)
    except BaseException:
        sock.close()
        raise
