"""One local Codex app-server connection. No TCP listener, shell or RPC retries."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Awaitable, Callable

import psutil

from app.codex.direct import DirectConnection, attach

Connection = subprocess.Popen | DirectConnection

EventHandler = Callable[[str, dict, int | str | None], Awaitable[dict | None]]
_MAX_FRAME = 64 * 1024 * 1024  # Individual history items may contain inline images.
_BUSY = re.compile(
    r"thread [0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12} already has an active writer"
)


class TransportError(Exception):
    def __init__(self, message: str, code: str | int = "transport_error"):
        super().__init__(message)
        self.code = code


def _rpc_error(error: dict) -> TransportError:
    # Never return raw RPC error strings: they can contain command lines, home
    # paths and arbitrary values from user-controlled configuration.
    code = error.get("code")
    code = code if type(code) is int else -32603
    message = error.get("message")
    if code == -32600 and isinstance(message, str) and _BUSY.fullmatch(message):
        return TransportError("该会话正由桌面端或另一连接写入。", "active_writer")
    return TransportError(f"Codex 请求失败（{code}）。", code)


def _desktop_binary() -> Path | None:
    """Prefer the running desktop application's bundle, not arbitrary codex processes."""
    owner = psutil.Process().username()
    for process in psutil.process_iter(["name", "exe"]):
        if (process.info["name"] or "").lower() not in ("codex", "codex.exe"):
            continue
        path = Path(process.info["exe"] or "")
        if not path.is_absolute() or path.parent.name.lower() != "resources":
            continue
        bundle = path.parents[1]
        if not (
            bundle.name.lower() == "codex"
            or (bundle.name.lower() == "contents" and bundle.parent.name.lower() == "codex.app")
            or (bundle.name.lower() == "app" and bundle.parent.name.lower().startswith("openai.codex_"))
        ):
            continue
        with suppress(psutil.Error, OSError):
            if process.username() == owner and path.is_file():
                return path
    return None


def _executable(configured: str) -> tuple[str, str]:
    if configured:
        path = Path(configured)
        if (not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK)
                or (os.name == "nt" and path.suffix.lower() != ".exe")):
            raise TransportError("请在电脑上配置 Codex 可执行文件的绝对路径。", "invalid_path")
        return str(path), "configured"

    with suppress(psutil.Error, OSError):
        desktop = _desktop_binary()
        if desktop:
            return str(desktop), "desktop"

    binary = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if binary and Path(binary).is_absolute():
        return binary, "cli"
    if os.name == "nt":
        # npm installs a .cmd shim. Resolve the native executable without cmd.exe.
        shim = shutil.which("codex.cmd")
        if shim and Path(shim).is_absolute():
            package = Path(shim).parent / "node_modules" / "@openai" / "codex"
            roots = [package, *package.glob("node_modules/@openai/codex-win32-*")]
            for root in roots:
                for exe in root.glob("vendor/*-windows-msvc/*/codex.exe"):
                    if exe.is_file():
                        return str(exe), "cli"
    raise TransportError("未找到 Codex，请启动桌面版或在电脑上配置 Codex 路径。", "not_found")


def _open(executable: str, mode: str) -> tuple[Connection, str]:
    if mode == "direct":
        try:
            desktop = _desktop_binary()
            if desktop is None or (executable and Path(executable) != desktop):
                raise ValueError()
            return attach(desktop, _MAX_FRAME), "desktop"
        except Exception:
            raise TransportError("未连上共享进程。请在电脑正常退出 Codex 后，从 AgyPocket「设置 → 启动共享 Codex」打开，或切回独立连接。",
                                 "direct_unavailable") from None
    binary, source = _executable(executable)
    args = ["proxy"] if mode == "proxy" else ["--listen", "stdio://"]
    # A gateway launched from a Codex terminal must not reuse the launching
    # turn's identity or private tools. Keep CODEX_HOME and normal user settings.
    env = os.environ.copy()
    for key in (
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_SESSION_ID", "CODEX_THREAD_ID",
        "CODEX_TOOL_CALL_ID", "CODEX_MCP_PARENT_BINDING", "CODEX_MCP_PARENT_PID",
        "CODEX_APP_TOOLS_PIPE_PATH",
    ):
        env.pop(key, None)
    proc = subprocess.Popen(
        [binary, "app-server", *args],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,  # Diagnostic messages may contain private paths or credentials.
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc, source


def _reap(proc: Connection, writing: bool = False) -> None:
    if isinstance(proc, DirectConnection):
        proc.close()
        return
    # A blocked BufferedWriter holds its lock. Closing it first would hang shutdown.
    if writing and proc.poll() is None:
        with suppress(OSError):
            proc.kill()
    with suppress(OSError):
        proc.stdin.close()
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            proc.kill()
        proc.wait()
    with suppress(OSError):
        proc.stdout.close()


def _read_frame(proc: Connection) -> dict | None:
    data = proc.receive() if isinstance(proc, DirectConnection) else proc.stdout.readline(_MAX_FRAME + 1)
    if not data:
        return None
    if len(data) > _MAX_FRAME:
        raise ValueError("frame too large")
    message = json.loads(data)
    if not isinstance(message, dict):
        raise ValueError("invalid frame")
    return message


def _write_frame(proc: Connection, message: dict) -> None:
    data = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if isinstance(proc, DirectConnection):
        proc.send(data)
        return
    proc.stdin.write(data.encode() + b"\n")
    proc.stdin.flush()


class CodexTransport:
    """Run blocking pipe I/O off-loop, including on Windows SelectorEventLoop."""

    def __init__(self, on_event: EventHandler, *, executable: str = "", mode: str = "stdio"):
        if mode not in {"stdio", "proxy", "direct"}:
            raise TransportError("不支持的 Codex 连接方式。", "invalid_mode")
        self._on_event = on_event
        self._executable = executable
        self._mode = mode
        self._source = "configured" if executable else "cli"
        self._version = ""
        self._experimental = False
        self._ready = False
        self._proc: Connection | None = None
        self._lifecycle = asyncio.Lock()
        self._writes = asyncio.Lock()
        self._writing: asyncio.Task | None = None
        self._sequence = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._requests: dict[tuple[Connection, int | str], asyncio.Task] = {}
        self._resolved: set[tuple[Connection, int | str]] = set()
        self._cleanup: set[asyncio.Task] = set()
        self._events: asyncio.Queue[tuple[Connection, str, dict, int | str | None]] = asyncio.Queue()
        self._notifications: asyncio.Task | None = None
        self._reader: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._ready and self._proc is not None and self._proc.poll() is None

    @property
    def version(self) -> str:
        return self._version

    @property
    def experimental(self) -> bool:
        return self._experimental

    @property
    def source(self) -> str:
        return self._source

    async def start(self) -> None:
        async with self._lifecycle:
            if self.running:
                return
            if self._proc is not None:
                self._detach(self._proc)
            opening = asyncio.create_task(asyncio.to_thread(_open, self._executable, self._mode))
            try:
                proc, self._source = await asyncio.shield(opening)
            except asyncio.CancelledError:
                # A cancelled to_thread call cannot stop a Popen already in progress.
                with suppress(Exception):
                    orphan, _ = await opening
                    await asyncio.to_thread(_reap, orphan)
                raise
            except TransportError:
                raise
            except Exception:
                raise TransportError("无法启动 Codex，请检查本机路径和访问权限。", "start_failed") from None

            self._proc = proc
            if self._notifications is None:
                self._notifications = asyncio.create_task(self._notify())
            self._reader = asyncio.create_task(self._read(proc))
            try:
                async with asyncio.timeout(20):
                    info = {"clientInfo": {"name": "agypocket", "title": "AgyPocket", "version": "1.0.0"}}
                    # Retry only negotiation, and only on an explicit invalid-params rejection.
                    for caps in ({"experimentalApi": True, "requiredHumanApproval": True},
                                 {"experimentalApi": True}, {}):
                        try:
                            params = {**info, "capabilities": caps} if caps else info
                            reply = await self._rpc(proc, "initialize", params)
                            break
                        except TransportError as exc:
                            if exc.code != -32602 or not caps:
                                raise
                    await self._send(proc, {"method": "initialized"})
                    if proc is not self._proc:
                        raise TransportError("Codex 初始化时连接已断开。", "disconnected")
                    match = re.search(r"/(\d+\.\d+\.\d+[-a-zA-Z0-9.+]*)", str(reply.get("userAgent", "")))
                    self._version = match[1] if match else ""
                    self._experimental = bool(caps)
                    self._ready = True
            except TimeoutError:
                self._detach(proc)
                raise TransportError("Codex 初始化超时。", "timeout") from None
            except TransportError as exc:
                self._detach(proc)
                if self._mode == "proxy" and exc.code == "disconnected":
                    raise TransportError("请确认本机 Codex 守护进程已运行。", "disconnected") from None
                raise
            except BaseException:
                self._detach(proc)
                raise

    async def call(self, method: str, params: dict, timeout: float = 30) -> dict:
        try:
            async with asyncio.timeout(timeout):
                await self.start()
                proc = self._proc
                if proc is None:
                    raise TransportError("Codex 连接已断开。", "disconnected")
                return await self._rpc(proc, method, params)
        except TimeoutError:
            raise TransportError("Codex 响应超时，请刷新确认执行状态。", "timeout") from None

    async def _rpc(self, proc: Connection, method: str, params: dict) -> dict:
        self._sequence += 1
        key = self._sequence
        response = self._pending[key] = asyncio.get_running_loop().create_future()
        try:
            await self._send(proc, {"id": key, "method": method, "params": params})
            return await response
        finally:
            self._pending.pop(key, None)
            if response.done() and not response.cancelled():
                response.exception()  # Consume an error that raced a failed or cancelled write.

    async def _send(self, proc: Connection, message: dict) -> None:
        # A cancelled watcher must neither enqueue an unsent RPC nor kill a
        # different turn on this pipe. Once writing starts, the I/O task owns
        # the lock until the complete frame is flushed, even if its caller left.
        await self._writes.acquire()
        if self._proc is not proc:
            self._writes.release()
            raise TransportError("Codex 连接已断开。", "disconnected")
        self._writing = asyncio.create_task(self._flush(proc, message))
        self._writing.add_done_callback(self._flushed)
        await asyncio.shield(self._writing)

    def _flushed(self, task: asyncio.Task) -> None:
        self._writing = None
        self._writes.release()
        if not task.cancelled():
            task.exception()  # Its caller may no longer be waiting.

    async def _flush(self, proc: Connection, message: dict) -> None:
        try:
            async with asyncio.timeout(20):
                await asyncio.to_thread(_write_frame, proc, message)
        except (TypeError, ValueError, RecursionError):
            raise TransportError("Codex 请求格式无效。", "bad_params") from None
        except OSError:  # Includes the write deadline expiring on a blocked pipe.
            self._detach(proc)
            raise TransportError("Codex 连接已断开，请刷新确认执行状态。", "disconnected") from None

    async def _read(self, proc: Connection) -> None:
        try:
            while self._proc is proc:
                frame = await asyncio.to_thread(_read_frame, proc)
                if frame is None or self._proc is not proc:
                    break
                key = frame.get("id")
                if key is not None and type(key) not in (str, int):
                    continue
                method = frame.get("method")
                if isinstance(method, str):
                    params = frame.get("params") or {}
                    if not isinstance(params, dict):
                        continue
                    self._events.put_nowait((proc, method, params, key))
                elif (future := self._pending.get(key)) is not None and not future.done():
                    if isinstance(frame.get("error"), dict):
                        future.set_exception(_rpc_error(frame["error"]))
                    elif isinstance(frame.get("result"), dict):
                        future.set_result(frame["result"])
                    else:
                        future.set_exception(TransportError("Codex 响应格式无效。", "invalid_response"))
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            self._detach(proc)

    async def _notify(self) -> None:
        # Dispatch approvals after their item/started and patch updates. An outstanding
        # human decision must never stall the stream, RPC replies or other approvals.
        while True:
            proc, method, params, key = await self._events.get()
            if key is not None:
                if proc is self._proc and (proc, key) not in self._requests:
                    job = asyncio.create_task(self._answer(proc, method, params, key))
                    self._requests[proc, key] = job
                    job.add_done_callback(lambda _, token=(proc, key): self._release(token))
                    await asyncio.sleep(0)
                continue
            if method == "serverRequest/resolved":
                resolved = params.get("requestId")
                if type(resolved) in (int, str) and (proc, resolved) in self._requests:
                    self._resolved.add((proc, resolved))
            with suppress(Exception):
                await self._on_event(method, params, None)

    def _release(self, token: tuple[Connection, str | int]) -> None:
        self._requests.pop(token, None)
        self._resolved.discard(token)

    async def _answer(self, proc: Connection, method: str, params: dict, key: str | int) -> None:
        try:
            result = await self._on_event(method, params, key)
            if result is None and self._mode == "direct":
                # Requests for another client's turn belong to Desktop. Even
                # an error reply could settle the request before its user acts.
                return
            if result is None:
                response = {"error": {"code": -32601, "message": "Unsupported server request"}}
            else:
                response = {"result": result}
        except Exception:
            response = {"error": {"code": -32603, "message": "Request handler failed"}}
        if (proc, key) not in self._resolved:
            with suppress(TransportError, TimeoutError):
                async with asyncio.timeout(20):
                    await self._send(proc, {"id": key, **response})

    def _detach(self, proc: Connection, *, closing: bool = False) -> None:
        if self._proc is not proc:
            return
        self._proc = None
        if self._ready and not closing:
            self._events.put_nowait((proc, "transport/disconnected", {}, None))
        self._ready = self._experimental = False
        self._version = ""
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TransportError("Codex 连接已关闭。", "closed" if closing else "disconnected"))
        self._pending.clear()
        for job in self._requests.values():
            if job is not asyncio.current_task():
                job.cancel()
        cleanup = asyncio.create_task(asyncio.to_thread(_reap, proc, self._writes.locked()))
        self._cleanup.add(cleanup)
        cleanup.add_done_callback(self._cleanup.discard)

    async def close(self) -> None:
        async with self._lifecycle:
            if self._proc is not None:
                self._detach(self._proc, closing=True)
            tasks = {*self._cleanup, *self._requests.values()}
            if self._writing is not None:
                tasks.add(self._writing)
            if self._reader is not None:
                tasks.add(self._reader)
                self._reader = None
            if self._notifications is not None:
                self._notifications.cancel()
                tasks.add(self._notifications)
                self._notifications = None
            tasks.discard(asyncio.current_task())
            await asyncio.gather(*tasks, return_exceptions=True)
            self._events = asyncio.Queue()
