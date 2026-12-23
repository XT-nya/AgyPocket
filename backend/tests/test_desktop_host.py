"""Exercise the desktop pipe against a real, isolated loopback gateway."""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path
from queue import Empty, Queue

import httpx
import psutil
import pytest

from app.config import SettingsModel, get_backend_runtime_path, load_settings, save_settings
from app.desktop_host import HostError, _bind_host

BACKEND = Path(__file__).resolve().parents[1]
PASSWORD = "fixture-password-42"
NAMED_TOKEN = "fixture-named-secret"
EXTERNAL = "https://example.invalid"  # external mode only advertises this origin


class Host:
    def __init__(self, process: subprocess.Popen):
        self.process = process
        self.lines = Queue()
        self.reader = threading.Thread(target=self._read_lines, daemon=True)
        self.reader.start()

    def _read_lines(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, op, *, ok=True, **payload):
        command = json.dumps({"op": op, **payload}, ensure_ascii=False)
        self.process.stdin.write((command + "\n").encode())
        self.process.stdin.flush()
        try:
            line = self.lines.get(timeout=20)
        except Empty:
            pytest.fail(f"Desktop host timed out handling {op}")
        assert line is not None, f"Desktop host exited during {op}"
        assert PASSWORD.encode() not in line and NAMED_TOKEN.encode() not in line
        response = json.loads(line)
        assert response["ok"] is ok, f"{op} returned {response['error']!r}"
        assert bool(response["error"]) is not ok
        return response

    def eof(self):
        self.process.stdin.close()
        assert self.process.wait(timeout=15) == 0


@pytest.fixture
def host(isolated_env: Path):
    # Also isolate the plugin/CLI discovery paths from the developer's profile.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    save_settings(SettingsModel(
        port=port, prevent_sleep=False, named_tunnel_token=NAMED_TOKEN,
        codex_path=str(isolated_env / "missing.exe"), tunnel_mode="external",
    ))
    env = dict(os.environ, AGYPOCKET_DESKTOP="1", HOME=str(isolated_env),
               USERPROFILE=str(isolated_env), CODEX_HOME=str(isolated_env / ".codex"))
    with (isolated_env / "host.stderr").open("w+b") as log, subprocess.Popen(
        [sys.executable, "-X", "utf8", "-u", "-m", "app.desktop_host"],
        cwd=BACKEND, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        child = Host(proc)
        try:
            yield child
        finally:
            try:
                if proc.poll() is None:
                    child.eof()
            finally:
                if proc.poll() is None:
                    with suppress(psutil.NoSuchProcess):
                        for worker in psutil.Process(proc.pid).children(recursive=True):
                            worker.kill()
                    proc.kill()
                    proc.wait(timeout=5)
        child.reader.join(timeout=3)
        assert child.lines.get(timeout=1) is None  # no unsolicited records
        log.seek(0)
        stderr = log.read()
        for secret in (EXTERNAL, NAMED_TOKEN, PASSWORD, "/pair?t=", "desktop-"):
            assert secret.encode() not in stderr


def test_desktop_host_pipe_pairing_restart_and_eof(host):
    runtime = get_backend_runtime_path()
    initial = host.send("status")
    assert not host.send("board", ok=False)["running"]
    assert not initial["ready"] and not initial["running"]
    assert not host.send("start", ok=False)["running"]
    assert not host.send("configure", passphrase="short", ok=False)["ready"]
    assert not host.send("configure", url=f"{EXTERNAL}/?token={NAMED_TOKEN}", ok=False)["ready"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    saved = host.send("configure", passphrase=PASSWORD, device="测试工作台", port=port,
                      mode="fixed", tunnel="external", url=EXTERNAL)
    assert saved["ready"] and saved["device"] == "测试工作台"
    assert saved["clients"] == 0
    assert saved["url"] == EXTERNAL and saved["port"] == port
    assert load_settings().named_tunnel_token == NAMED_TOKEN
    assert not load_settings().prevent_sleep
    assert not host.send("configure", passphrase=PASSWORD, ok=False)["running"]
    assert host.send("start")["running"]
    assert host.send("start")["running"]
    board = host.send("board")["board"]
    assert any(row["source"] == "agy" for row in board["rows"])
    assert next(s for s in board["sources"] if s["key"] == "codex")["state"] == "error"
    assert host.send("board_open", source="agy", id="bad", ok=False)["running"]
    assert host.send("board_open", source="codex", id="file:///unsafe", ok=False)["running"]
    assert host.send("tunnel_restart")["url"] == EXTERNAL
    assert host.send("configure", device="修改", ok=False)["device"] == "测试工作台"
    # Windows virtual environments can run python.exe via a redirector process.
    pid = json.loads(runtime.read_bytes())["pid"]
    launcher = psutil.Process(host.process.pid)
    assert pid == launcher.pid or pid in {p.pid for p in launcher.children(recursive=True)}
    sockets = psutil.Process(pid).net_connections(kind="tcp")
    assert [s.laddr for s in sockets if s.status == psutil.CONN_LISTEN] == [("127.0.0.1", port)]
    qr = host.send("pair")
    assert qr["expires_at"] == 0 and "token" not in qr and "pair_path" not in qr
    assert base64.b64decode(qr["qr_png"], validate=True).startswith(b"\x89PNG\r\n\x1a\n")
    assert host.send("pair", reset=True)["qr_png"] != qr["qr_png"]
    ticket = host.send("local_pair")["pair_path"]
    assert ticket.startswith("/pair?t=desktop-")
    origin = f"http://127.0.0.1:{port}"
    with (
        httpx.Client(base_url=origin, trust_env=False) as ui,
        httpx.Client(base_url=origin, trust_env=False) as other,
    ):
        assert ui.get("/api/health").json()["pid"] == pid
        desktop = {"User-Agent": "WebView2 AgyPocketDesktop/1.0"}
        for path in ("/", "/sw.js"):
            headers = ui.get(path, headers=desktop).headers
            assert f"connect-src 'self' ws://127.0.0.1:{port};" in headers["content-security-policy"]
            assert headers["x-dns-prefetch-control"] == "off"
        assert "content-security-policy" not in other.get("/").headers
        forwarded = {**desktop, "X-Forwarded-For": "192.0.2.1"}
        assert "content-security-policy" not in other.get("/", headers=forwarded).headers
        assert other.get(ticket, headers={"X-Forwarded-For": "192.0.2.1"}).status_code == 401
        assert ui.get(ticket).status_code == 302
        assert ui.get("/api/auth/status").json()["authenticated"]
        assert host.send("status")["clients"] == 0  # Workbench login is process-local.
        assert other.get(ticket).status_code == 401
        unused = host.send("local_pair")["pair_path"]
        assert host.send("revoke")["clients"] == 0
        assert not ui.get("/api/auth/status").json()["authenticated"]
        assert other.get(unused).status_code == 401
    ticket = host.send("local_pair")["pair_path"]
    assert host.send("restart")["running"]
    assert httpx.get(origin + ticket, trust_env=False).status_code == 401
    assert not host.send("stop")["running"]
    assert not host.send("stop")["running"]
    assert not runtime.exists()
    host.send("local_pair", ok=False)
    host.send("configure", mode="temp")
    assert host.send("start")["running"]
    assert host.send("pair")["expires_at"] > 0
    host.eof()
    assert not runtime.exists()


def test_desktop_host_refuses_live_listener_and_foreign_bridge(host):
    runtime = get_backend_runtime_path()
    with socket.socket() as owner:
        owner.bind(("127.0.0.1", 0))
        owner.listen()
        host.send("configure", port=owner.getsockname()[1], passphrase=PASSWORD, url=EXTERNAL)
        assert not host.send("start", ok=False)["running"]
        assert not runtime.exists()
        assert owner.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
    runtime.parent.mkdir(parents=True, exist_ok=True)
    foreign = json.dumps({"pid": os.getpid(), "port": 10101, "secret": NAMED_TOKEN}).encode()
    runtime.write_bytes(foreign)
    assert not host.send("start", ok=False)["running"]
    host.eof()
    assert runtime.read_bytes() == foreign


@pytest.mark.parametrize("name", ["settings.json", "auth.json"])
def test_desktop_host_preserves_damaged_profile(host, isolated_env, name):
    host.send("configure", passphrase=PASSWORD)
    path = isolated_env / name
    damaged = b'{"truncated":"' + NAMED_TOKEN.encode()
    path.write_bytes(damaged)
    for op in ("status", "start", "configure"):
        assert not host.send(op, ok=False)["running"]
        assert path.read_bytes() == damaged
        assert not get_backend_runtime_path().exists()


def test_desktop_host_rejects_unreadable_history_before_lifespan(host, isolated_env):
    host.send("configure", passphrase=PASSWORD)
    for name, bad_schema, repaired in (
        ("sessions.json", b'[{"messages":"invalid"}]', b"[]"),
        ("device_sessions.json", b'{"sessions":{"device":null}}', b"{}"),
    ):
        path = isolated_env / name
        for damaged in (b'{"truncated":"' + NAMED_TOKEN.encode(), bad_schema):
            path.write_bytes(damaged)
            reply = host.send("start", ok=False)
            assert not reply["running"] and name in reply["error"]
            assert path.read_bytes() == damaged
            assert not get_backend_runtime_path().exists()
        path.write_bytes(repaired)
    assert host.send("start")["running"]


def test_desktop_host_control_pipe_is_private(isolated_env):
    # Probe in a disposable interpreter so descriptor replacement never touches pytest.
    probe = """
import os, subprocess, sys
from app import desktop_host

async def inspect(commands, output):
    assert not os.get_inheritable(commands.fileno())
    assert not os.get_inheritable(output.fileno())
    child = subprocess.run(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read(1))"],
        stdout=subprocess.PIPE, timeout=5, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert child.stdout == b""
    assert os.read(0, 1) == b""
    os.write(1, b"discarded")
    output.write(commands.readline())

desktop_host._run = inspect
desktop_host._main()
"""
    env = dict(os.environ, AGYPOCKET_DESKTOP="1", HOME=str(isolated_env),
               USERPROFILE=str(isolated_env), CODEX_HOME=str(isolated_env / ".codex"))
    data = b'{"op":"status"}\n'
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-u", "-c", probe], cwd=BACKEND, env=env,
        input=data, capture_output=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0 and result.stdout == data


@pytest.mark.parametrize("url, lan", [
    ("", False), ("http://127.0.0.1", False), ("https://example.invalid", False),
    ("https://10.0.0.1.example.invalid", False), ("http://172.32.0.1", False),
    ("https://100.128.0.1", False), ("http://192.168.4.2:18181/", True),
    ("https://10.4.3.2", True), ("http://172.31.0.1", True), ("http://100.64.0.1", True),
])
def test_desktop_lan_requires_explicit_private_address(url, lan):
    settings = SettingsModel(tunnel_mode="external", external_public_url=url)
    assert _bind_host(settings) == ("0.0.0.0" if lan else "127.0.0.1")
    for mode in ("quick", "named"):
        settings.tunnel_mode = mode
        assert _bind_host(settings) == "127.0.0.1"


@pytest.mark.parametrize("url", ["https://user@10.0.0.1", "https://10.0.0.1/?token=test"])
def test_desktop_rejects_non_origin_urls(url):
    with pytest.raises(HostError):
        _bind_host(SettingsModel(tunnel_mode="external", external_public_url=url))

def test_codex_link_local_opt_in_and_rollback(host):
    assert host.send("status")["codex_link"] == "stdio"
    host.send("configure", ok=False, codex_link="desktop")
    host.send("configure", ok=False, codex_link="desktop", confirm_desktop_permissions="true")
    host.send("configure", ok=False, codex_link="unknown")
    assert host.send("configure", codex_link="direct")["codex_link"] == "direct"
    assert not load_settings().codex_follow_desktop
    assert host.send("configure", codex_link="desktop",
                     confirm_desktop_permissions=True)["codex_link"] == "desktop"
    assert load_settings().codex_follow_desktop and load_settings().codex_transport == "direct"
    assert host.send("configure", device="test")["codex_link"] == "desktop"
    assert host.send("configure", codex_link="stdio")["codex_link"] == "stdio"
    assert not load_settings().codex_follow_desktop
    assert host.send("codex_probe", ok=False)["codex_link"] == "stdio"
    assert not host.send("status")["running"]
