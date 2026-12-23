"""Offline demonstration of AgyPocket Agent v1. No model, shell or network."""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

SDK = Path(__file__).resolve().parents[2] / "backend" / "app" / "agents" / "port.py"
spec = importlib.util.spec_from_file_location("pocket_port", SDK)
port = importlib.util.module_from_spec(spec)
spec.loader.exec_module(port)
THREAD = "offline-demo"


def demo(path, duration, interval):
    link = port.Port(path)

    def call(op, **params):
        return link.request({"v": 1, "op": op, **params})

    def publish(text, role="assistant"):
        call("message", thread=THREAD, role=role, id=uuid4().hex, text=text)

    def status():
        call("session", thread=THREAD, title="回声测试", project="离线演示",
             status="running" if turn else "idle", turn=turn)

    hello = call("hello", capabilities=["send", "steer", "interrupt"])
    turn, finish = "", 0
    status()
    publish("已连接本机回声示例。发送一条消息开始演示，运行时可测试追加和中断。", "notice")
    print("connected", ",".join(hello["capabilities"]) or "read-only", flush=True)
    deadline = time.monotonic() + duration
    try:
        while time.monotonic() < deadline:
            if turn and time.monotonic() >= finish:
                turn = ""
                status()
                publish("演示回合已完成。")
            item = call("poll", thread=THREAD)["command"]
            if not item:
                time.sleep(interval)
                continue
            action = item["action"]
            accepted = (item["thread"] == THREAD and item["turn"] == turn and
                        ((not turn and action == "send") or (turn and action in ("steer", "interrupt"))))
            if accepted:
                if action == "send":
                    turn = uuid4().hex
                    finish = time.monotonic() + 45
                elif action == "interrupt":
                    turn = ""
                status()
            call("ack", id=item["id"], accepted=bool(accepted))
            if not accepted:
                publish("原回合已变动，未执行。", "notice")
            elif action == "interrupt":
                publish("演示回合已中断。")
            else:
                label = "收到" if action == "send" else "本轮追加"
                publish(f"{label} · {item['text']}"[:port.MAX_TEXT])
    finally:
        if turn:
            turn = ""
            status()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="运行 AgyPocket 本地回声演示，无需密钥。仅用于单独的测试连接。")
    parser.add_argument("--link", type=Path, required=True, help="桌面 Agent 页生成的本机测试连接文件绝对路径")
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--interval", type=float, default=1)
    args = parser.parse_args()
    try:
        demo(args.link, max(1, min(3600, args.seconds)), max(.2, min(10, args.interval)))
    except KeyboardInterrupt:
        pass
    except (port.PortError, OSError, sqlite3.Error):
        print("连接不可用或授权已变更。请在客户端检查连接后重新运行。")
        raise SystemExit(1)
