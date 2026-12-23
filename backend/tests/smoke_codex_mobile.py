"""Optional headless mobile smoke. Uses Vite sources, never the daily app or dist.

Requires Node 24, frontend dependencies, playwright-core, a Chromium executable
in AGYPOCKET_TEST_CHROME and the local Codex program. No production build needed.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from unittest.mock import patch

import uvicorn

from smoke_codex_local import isolated, mock


ROOT = Path(__file__).resolve().parents[2]


def run(cwd, model, args, node, browser, modules, system):
    from app import main
    from app.codex import catalog
    from app.codex.service import Service
    from app.codex.transport import CodexTransport
    from app.config import SettingsModel, save_settings

    folder = cwd / "standalone"
    marker = cwd / "delay"
    snapshot = Service.snapshot
    info = Service.info
    call = CodexTransport.call
    confirmed = set()
    model.reply_text = (
        "我把正在运行和等待处理的任务放在左边，点一条会话就能在右边查看详情。\n\n![工作台](board%20(1).png)"
        "\n\n附上[工作台说明](<工作台说明 (1).md>)和[任务清单](任务清单.csv)。"
    )

    async def delayed(service, *a, **kw):
        for _ in range(300):
            if not marker.exists():
                break
            await asyncio.sleep(.05)
        return await snapshot(service, *a, **kw)

    async def demo_info(service):
        value = await info(service)
        return {**value, "models": [dict(m, name="演示模型") for m in value["models"]]}

    async def check_provider(transport, method, params, *a, **kw):
        if method in ("turn/start", "turn/steer"):
            assert params.get("threadId") in confirmed
        result = await call(transport, method, params, *a, **kw)
        if method == "thread/start":
            row = result["thread"]
            assert row.get("modelProvider") == "pocket_mock"
            confirmed.add(row["id"])
        return result

    # No remote-control handlers in the test process, even if a test clicks the wrong tab.
    routes = [r for r in main.app.router.routes
              if not getattr(r, "path", "").startswith(("/ws/desktop", "/api/desktop"))]

    with (
        socket.socket() as sock,
        patch.object(main.app.router, "routes", routes),
        patch("app.agy.models_catalog.find_agy_binary", return_value=None),
        patch.object(catalog, "standalone_root", return_value=folder),
        patch.object(main, "set_prevent_sleep"),
        patch.object(main, "ensure_dpi_awareness"),
        patch("app.codex.service.open_desktop", side_effect=AssertionError("no desktop links")),
        patch.object(Service, "snapshot", delayed),
        patch.object(Service, "info", demo_info),
        patch.object(CodexTransport, "call", check_provider),
    ):
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        save_settings(SettingsModel(prevent_sleep=False, codex_sandbox="read-only", port=port, device_name="Studio"))
        server = uvicorn.Server(uvicorn.Config(
            main.app, host="127.0.0.1", port=port, log_level="error", access_log=False,
            timeout_graceful_shutdown=8, timeout_keep_alive=1, loop="asyncio"))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        proc = None
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            # The browser's crash handler and UI libraries use Windows' known
            # folders. Playwright creates a disposable profile in the test TMP.
            env = dict(os.environ, **system, AGYPOCKET_TEST_CHROME=browser, NODE_PATH=modules)
            proc = subprocess.Popen(
                [node, str(ROOT / "frontend/tests/codexMobile.cjs"), str(port),
                 str(args.width), str(args.output or "")],
                env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            deadline = time.monotonic() + 110
            while proc.poll() is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Mobile smoke timed out")
                if (cwd / "finish").exists() and not model.release.is_set():
                    for project in folder.glob("pocket-*"):
                        if project.is_dir() and not project.is_symlink():
                            shutil.copyfile(ROOT / "docs/screenshots/desktop-board-light.png", project / "board (1).png")
                            (project / "工作台说明 (1).md").write_bytes("# 工作台\n手机按需下载测试".encode())
                            (project / "任务清单.csv").write_bytes("任务,进度\n工作台,完成".encode())
                    model.release.set()
                time.sleep(.04)
            print(proc.stdout.read().decode("utf-8", errors="replace")[-1200:], flush=True)
            assert proc.returncode == 0
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=8)
            marker.unlink(missing_ok=True)
            model.release.set()
            server.should_exit = True
            thread.join(20)
            assert not thread.is_alive()
            if server.started:
                assert not main.app.state.codex.rpc.running and not main.app.state.codex.peers


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions are required for this smoke test.")
    parser = argparse.ArgumentParser()
    parser.add_argument("--width", type=int, choices=(320, 375, 390, 430), default=390)
    parser.add_argument("--output", type=Path, help="Optional new folder for synthetic UI previews")
    opts = parser.parse_args()
    if opts.output:
        opts.output = opts.output.resolve()
        opts.output.mkdir(parents=True, exist_ok=False)
    chrome = os.environ["AGYPOCKET_TEST_CHROME"]
    module_path = os.environ.get("NODE_PATH", "")
    system_env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "PROGRAMW6432", "COMMONPROGRAMFILES",
        "LOCALAPPDATA", "APPDATA", "USERPROFILE", "USERDOMAIN", "USERNAME", "PUBLIC", "HOMEDRIVE", "HOMEPATH",
    }}
    binary = shutil.which("node")
    assert binary and Path(chrome).is_file() and Path(chrome).is_absolute()
    with isolated() as (home, work), mock(home) as fixture:
        assert home.parent == work.parent and home.parent.name.startswith("agy-smoke-")
        run(work, fixture, opts, binary, chrome, module_path, system_env)
