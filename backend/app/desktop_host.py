"""Private newline-JSON control pipe for the desktop client. Run as app.desktop_host."""

from __future__ import annotations

import asyncio
import base64
import io
import ipaddress
import json
import logging
import os
import socket
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit

import psutil
import qrcode
import uvicorn
from fastapi import Request, Response
from pydantic import ValidationError
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import config, main
from app.agents import admin as agent_admin
from app.agy.bridge_client import get_bridge_plugin_dir
from app.agy.sessions import ChatSession
from app.codex.transport import CodexTransport, TransportError, _executable
from app.config import AuthStoreModel, SettingsModel
from app.desktop_board import Board


class HostError(Exception):
    """Only fixed, non-sensitive messages from this exception reach the client."""


_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "100.64.0.0/10",
))


def _private(address: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return any(ip in net for net in _NETWORKS)


def _origin(value: str) -> str:
    if not isinstance(value, str):
        raise HostError("外部地址格式有误。")
    value = value.strip()
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        if (parts.scheme in {"http", "https"} and parts.hostname and parts.username is None
                and parts.port != 0 and parts.path in {"", "/"} and not parts.netloc.endswith(":")
                and not any(c in "\\?#%" or c.isspace() or not c.isprintable() for c in value)):
            return value.rstrip("/")
    except ValueError:
        pass
    raise HostError("请填写 HTTP 或 HTTPS 根地址，不要包含账号、路径或查询参数。")


def _bind_host(settings: SettingsModel) -> str:
    if settings.tunnel_mode == "external":
        address = urlsplit(_origin(settings.external_public_url)).hostname
        if address and _private(address):
            return "0.0.0.0"
    return "127.0.0.1"


def _suggested_ip() -> str:
    candidates = []
    for name, addresses in psutil.net_if_addrs().items():
        adapter = name.lower()
        priority = 0 if any(k in adapter for k in ("wi-fi", "wlan", "无线")) else 1
        if any(k in adapter for k in ("virtual", "vethernet", "vmware", "vbox", "vpn", "tun")):
            priority = 2
        for addr in addresses:
            if addr.family == socket.AF_INET and _private(addr.address):
                candidates.append((priority, addr.address))
    return min(candidates)[1] if candidates else ""


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError
    return raw


def _profile() -> tuple[SettingsModel, AuthStoreModel]:
    # The ordinary loaders can replace damaged files with defaults. Fail closed here
    # before starting the application or applying changes to a migrated profile.
    root = config.get_data_dir()
    try:
        settings = SettingsModel.model_validate(_read_json(root / "settings.json"))
        auth = AuthStoreModel.model_validate(_read_json(root / "auth.json"))
        if bool(auth.passphrase_hash) != bool(auth.passphrase_salt):
            raise ValueError
        return settings, auth
    except (OSError, ValueError) as exc:
        raise HostError("配置损坏或无法读取，请先检查设置和认证文件。") from exc


def _validate_sessions() -> None:
    # The legacy store treats unparseable history as empty and seeds a new
    # session on startup. Validate without invoking that store or writing data.
    root = config.get_data_dir()
    history = root / "sessions.json"
    try:
        if history.exists():
            items = json.loads(history.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                raise ValueError
            for item in items:
                ChatSession.model_validate(item)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise HostError("会话历史无法读取，请检查 sessions.json。已停止启动，原文件未改动。") from exc
    try:
        registry = _read_json(root / "device_sessions.json")
        sessions = registry.get("sessions", {})
        pair = registry.get("fixed_pairs", {})
        if not isinstance(sessions, dict) or not isinstance(pair, dict):
            raise ValueError
        for entry in sessions.values():
            if (not isinstance(entry, dict) or type(entry.get("version")) is not int
                    or type(entry.get("expires_at")) not in (int, float)):
                raise ValueError
        if pair and (type(pair.get("version")) is not int or not isinstance(pair.get("nonce"), str)):
            raise ValueError
    except (OSError, ValueError, RecursionError) as exc:
        raise HostError("设备授权无法读取，请检查 device_sessions.json。已停止启动，原文件未改动。") from exc


def _configure(data: dict, settings: SettingsModel, auth: AuthStoreModel) -> None:
    values = settings.model_dump()
    for key, field in (("device", "device_name"), ("port", "port"), ("mode", "connection_mode"),
                       ("tunnel", "tunnel_mode"), ("url", "external_public_url")):
        if key in data:
            values[field] = data[key]
    try:
        # Only the local Desktop pipe can change the transport. Mobile settings
        # cannot grant themselves the rights of the desktop account.
        if "codex_link" in data:
            link = data["codex_link"]
            if link not in ("stdio", "direct", "desktop", "proxy"):
                raise HostError("未知的 Codex 连接模式。")
            follow = link == "desktop"
            if follow and not (settings.codex_transport == "direct" and settings.codex_follow_desktop):
                if data.get("confirm_desktop_permissions") is not True:
                    raise HostError("请在本机确认手机可以沿用桌面权限。")
            values.update(codex_transport="direct" if follow else link, codex_follow_desktop=follow)
        updated = SettingsModel.model_validate(values, strict=True)
        updated.device_name = updated.device_name.strip() or socket.gethostname() or "My-PC"
        updated.external_public_url = _origin(updated.external_public_url)
        if updated.tunnel_mode == "named" and not updated.named_tunnel_token.strip():
            raise HostError("尚未配置命名隧道凭据。")
        if data.get("passphrase"):
            if auth.passphrase_hash:
                raise HostError("已设置密码，不能通过初始化覆盖。")
            req = main.SetupAuthReq(passphrase=data["passphrase"])
            # Setup from the pipe must not create a phantom authenticated device.
            auth.passphrase_salt, auth.passphrase_hash = main.hash_passphrase(req.passphrase)
    except ValidationError as exc:
        raise HostError("请检查设备、端口、连接模式及初始密码（6–128 个字符）。") from exc
    root = config.get_data_dir()
    path = root / "settings.json"
    config._atomic_write_json(path, _read_json(path) | updated.model_dump())
    if data.get("passphrase"):
        path = root / "auth.json"
        config._atomic_write_json(path, _read_json(path) | auth.model_dump())


def _check_owner() -> None:
    path = config.get_backend_runtime_path()
    if not path.exists():
        return
    try:
        pid = int(_read_json(path)["pid"])
        if pid <= 0:
            raise ValueError
        if pid != os.getpid() and psutil.pid_exists(pid):
            raise HostError("已有网关占用反重力桥接，请先关闭原网关。")
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        raise HostError("无法核验反重力桥接文件归属，已拒绝接管。") from exc


def _reserve_bridge() -> BinaryIO:
    # Serialize simultaneous desktop starts even if their HTTP ports differ.
    _check_owner()
    path = config.get_backend_runtime_path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _check_owner()
    except (HostError, OSError) as exc:
        handle.close()
        raise HostError("反重力桥接正在使用，请先关闭原网关。") from exc
    return handle


def _listener(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen()
        return sock
    except OSError as exc:
        sock.close()
        raise HostError("网关端口已占用或不可用，请关闭原服务或更换端口。") from exc


def _local_request() -> Request:
    return Request({"type": "http", "method": "POST", "scheme": "http", "path": "/",
                    "agypocket.pipe": True, "query_string": b"", "client": ("127.0.0.1", 0),
                    "headers": [(b"host", b"127.0.0.1")]})


def _pair(url: str, reset: bool) -> dict:
    if not url:
        raise HostError("手机连接地址尚未就绪，请先配置外部地址或等待隧道启动。")
    info = main.create_pair_token(_local_request(), reset=reset)
    image = qrcode.make(url + info["qr_path"])
    with io.BytesIO() as buf:
        image.save(buf, format="PNG")
        return {"qr_png": base64.b64encode(buf.getvalue()).decode("ascii"),
                "expires_at": info["expires_at"]}


def _clients(auth: AuthStoreModel) -> int:
    sessions = _read_json(config.get_data_dir() / "device_sessions.json").get("sessions", {})
    now = time.time()
    return sum(s.get("version") == auth.session_version and s.get("expires_at", 0) > now
               for s in sessions.values())


def _desktop_app(port: int) -> ASGIApp:
    # WebView2's resource filter does not cover WebSockets. Restrict the embedded
    # workbench (including its service worker) to the exact local gateway origin.
    origin = f"127.0.0.1:{port}"
    policy = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' data: blob:; font-src 'self' data:; "
        f"connect-src 'self' ws://{origin}; object-src 'none'; frame-src 'none'; "
        "base-uri 'none'; form-action 'self'"
    )

    async def entry(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope["agypocket.desktop"] = True
            request = Request(scope)
            if (request.headers.get("host") == origin
                    and "AgyPocketDesktop/1.0" in request.headers.get("user-agent", "")
                    and main.is_direct_loopback(request)):
                async def protected_send(message: Message) -> None:
                    if message["type"] == "http.response.start":
                        headers = MutableHeaders(scope=message)
                        headers.append("Content-Security-Policy", policy)
                        headers["X-DNS-Prefetch-Control"] = "off"
                    await send(message)

                await main.app(scope, receive, protected_send)
                return
        await main.app(scope, receive, send)

    return entry


async def _serve(server: uvicorn.Server, sock: socket.socket) -> None:
    try:
        await server.serve(sockets=[sock])
    except SystemExit as exc:
        # Uvicorn uses sys.exit for lifespan failures. Keep the control pipe alive.
        raise HostError("启动网关失败，请检查反重力桥接占用和本地配置。") from exc


class DesktopHost:
    def __init__(self) -> None:
        self.board = Board()
        self.server: uvicorn.Server | None = None
        self.task: asyncio.Task | None = None
        self.sock: socket.socket | None = None
        self.bridge: BinaryIO | None = None
        self.discovery = {}
        self.next_scan = 0.0

    @property
    def running(self) -> bool:
        return (self.server is not None and self.server.started
                and self.task is not None and not self.task.done())

    async def start(self, settings: SettingsModel, auth: AuthStoreModel) -> None:
        if self.running:
            return
        if not auth.passphrase_hash:
            raise HostError("请先设置初始密码。")
        if settings.tunnel_mode == "named" and not settings.named_tunnel_token.strip():
            raise HostError("尚未配置命名隧道凭据。")
        host = _bind_host(settings)
        self.bridge = _reserve_bridge()
        try:
            await asyncio.to_thread(_validate_sessions)
            self.sock = _listener(host, settings.port)
            self.server = uvicorn.Server(uvicorn.Config(
                _desktop_app(settings.port), host=host, port=settings.port, log_config=None, access_log=False,
                proxy_headers=False, lifespan="on", timeout_graceful_shutdown=3,
            ))
            self.task = asyncio.create_task(_serve(self.server, self.sock))
            deadline = time.monotonic() + 12
            while not self.running:
                if self.task.done() or time.monotonic() > deadline:
                    raise HostError("启动网关失败，请检查反重力桥接及本地配置。")
                await asyncio.sleep(0.025)
            if settings.tunnel_mode != "external" or settings.external_public_url:
                await main.tunnel_manager.start()
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        self.board = Board()
        if self.task is not None and self.server is not None:
            self.server.should_exit = True
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(self.task, 12)
            # Lifespan handles ordinary shutdown. Also clear owned state if startup
            # failed after publishing the bridge and before entering the lifespan.
            with suppress(Exception):
                await main.tunnel_manager.stop()
            config.clear_backend_runtime()
            main.set_prevent_sleep(False)
            main.desktop_pairing_store.clear_temporary()
            main.pairing_store.clear_temporary()
        if self.sock is not None:
            self.sock.close()
        if self.bridge is not None:
            self.bridge.close()
        self.task = self.server = self.sock = self.bridge = None

    def _connection(self, settings: SettingsModel) -> tuple[str, str]:
        tunnel = main.tunnel_manager.get_status() if self.running else {}
        url = settings.external_public_url
        if settings.tunnel_mode == "quick":
            url = tunnel.get("public_url", "") if tunnel.get("mode") == "quick" else ""
        try:
            return _origin(url), tunnel.get("status", "stopped")
        except HostError:
            return "", "error"

    def _discover(self, settings: SettingsModel) -> dict:
        if time.monotonic() >= self.next_scan:
            plugin = get_bridge_plugin_dir()
            self.discovery = {
                "agy_ready": (plugin / "plugin.json").is_file()
                             and (plugin / "sidecars" / "bridge" / "server.mjs").is_file(),
                "codex_ready": False, "ip": "",
            }
            with suppress(TransportError, OSError, psutil.Error):
                _executable(settings.codex_path)
                self.discovery["codex_ready"] = True
            with suppress(OSError, psutil.Error):
                self.discovery["ip"] = _suggested_ip()
            self.next_scan = time.monotonic() + 20
        return self.discovery

    async def status(self, settings: SettingsModel, auth: AuthStoreModel) -> dict:
        url, tunnel_status = self._connection(settings)
        found = await asyncio.to_thread(self._discover, settings)
        result = {
            "running": self.running, "ready": bool(auth.passphrase_hash), "port": settings.port,
            "device": settings.device_name, "mode": settings.connection_mode,
            "tunnel": settings.tunnel_mode, "url": url, "tunnel_status": tunnel_status,
            "codex_enabled": settings.codex_enabled, "agy_ready": found["agy_ready"],
            "codex_ready": found["codex_ready"],
            "codex_link": ("desktop" if settings.codex_transport == "direct"
                           and settings.codex_follow_desktop else settings.codex_transport),
            "suggested_url": f"http://{found['ip']}:{settings.port}" if found["ip"] else "",
        }
        with suppress(OSError, ValueError, AttributeError, TypeError):
            result["clients"] = _clients(auth)
        return result

    async def dispatch(self, data: dict) -> dict:
        op = data.get("op")
        if self.task is not None and self.task.done():
            await self.stop()
        if op in ("stop", "restart"):
            await self.stop()
        if op in ("status", "stop"):
            return {}
        settings, auth = _profile()
        if op == "codex_probe":
            if not settings.codex_enabled:
                raise HostError("本机已关闭 Codex。")
            # Use a short-lived client and the same local checks as the gateway.
            # Never resume a thread, start a new process or alter settings here.
            async def ignore(*args):
                return None

            probe = CodexTransport(ignore, executable=settings.codex_path, mode="direct")
            try:
                await asyncio.wait_for(probe.start(), 10)
            except (TimeoutError, TransportError, OSError):
                raise HostError("尚未连上。请正常退出 Codex，从「启动共享 Codex」打开并稍后重试。") from None
            finally:
                await probe.close()
            return {}
        if op in ("board", "board_open"):
            if not self.running or not auth.passphrase_hash:
                raise HostError("请先启动网关，再打开工作台。")
            if op == "board":
                return {"board": await self.board.read(data, main.app.state.codex, settings.codex_enabled)}
            if data.get("source") != "codex" or not settings.codex_enabled:
                raise HostError("该来源不可打开。")
            try:
                from uuid import UUID
                tid = str(UUID(str(data.get("id"))))
                await main.app.state.codex.open(tid)
                return {}
            except Exception:
                raise HostError("无法打开原会话，请确认该会话可见且已安装 Codex。") from None
        if op in ("agents_list", "agents_save", "agents_prompt", "agents_enable", "agents_codex", "agents_verify"):
            try:
                return await agent_admin.run(data)
            except Exception as exc:
                raise HostError(agent_admin.reason(exc)) from None
        if op == "configure":
            if self.running:
                raise HostError("请先停止网关再修改设置。")
            _configure(data, settings, auth)
        elif op in ("start", "restart"):
            await self.start(settings, auth)
        elif op == "revoke":
            if not self.running:
                _check_owner()
            main.auth_revoke_all(_local_request(), Response())
        elif op in ("pair", "local_pair", "tunnel_restart"):
            if not self.running or not auth.passphrase_hash:
                raise HostError("请先设置密码并启动网关。")
            if op == "local_pair":
                token, _ = main.desktop_pairing_store.create()
                return {"pair_path": "/pair?t=desktop-" + token}
            if not self.server or _bind_host(settings) != self.server.config.host:
                raise HostError("监听地址已变更，请先重启网关。")
            if op == "pair":
                return _pair(self._connection(settings)[0], data.get("reset") is True)
            if settings.tunnel_mode == "named" and not settings.named_tunnel_token.strip():
                raise HostError("尚未配置命名隧道凭据。")
            if settings.tunnel_mode == "external" and not settings.external_public_url:
                raise HostError("当前仅本机可用，请先配置外部地址。")
            await main.tunnel_manager.restart()
        else:
            raise HostError("未知的桌面操作。")
        return {}

    async def reply(self, line: bytes) -> dict[str, Any]:
        error = ""
        extra = {}
        try:
            data = json.loads(line.decode("utf-8-sig"))
            if not isinstance(data, dict):
                raise HostError("桌面请求格式有误。")
            extra = await self.dispatch(data)
        except HostError as exc:
            error = str(exc)
        except Exception:
            error = "操作失败，请检查请求格式、配置和本地服务状态。"
        try:
            status = await self.status(*_profile())
        except Exception:
            # Do not invoke the ordinary settings loaders on a corrupt profile.
            status = {
                "running": self.running, "ready": False,
                "port": self.server.config.port if self.server else SettingsModel().port,
                "device": "", "mode": "fixed", "tunnel": "external", "url": "",
                "tunnel_status": "error", "codex_enabled": False, "agy_ready": False,
                "codex_ready": False, "suggested_url": "",
            }
            error = error or "无法读取本地服务配置。"
            extra = {}
        return {"ok": not error, "error": error, **status, **extra}


async def _run(commands: BinaryIO, output: BinaryIO) -> None:
    host = DesktopHost()
    try:
        while line := await asyncio.to_thread(commands.readline):
            reply = await host.reply(line)
            output.write((json.dumps(reply, ensure_ascii=True) + "\n").encode("ascii"))
            output.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        await host.stop()


def _main() -> None:
    # Keep both directions private even on Windows, where a duplicate of a
    # standard stream can be inheritable. Child programs see only the null device.
    logging.disable(logging.CRITICAL)
    with (
        os.fdopen(os.dup(sys.stdin.fileno()), "rb") as commands,
        os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output,
        open(os.devnull, "r+b") as null,
    ):
        os.set_inheritable(commands.fileno(), False)
        os.set_inheritable(output.fileno(), False)
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if stream is not None:
                os.dup2(null.fileno(), stream.fileno())
        asyncio.run(_run(commands, output))


if __name__ == "__main__":
    _main()
