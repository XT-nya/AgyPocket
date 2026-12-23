"""Desktop tickets are private to one gateway. Phone logins survive relaunches."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import Response
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main
from app.config import SettingsModel, load_auth_store, save_settings
from app.desktop_host import _desktop_app, _local_request
from app.security.auth import verify_session_token

LOCAL = ("127.0.0.1", 53321)
ORIGIN = "http://127.0.0.1:18765"


@pytest.fixture
def desktop(isolated_env, monkeypatch):
    for name in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(name, str(isolated_env))
    monkeypatch.delenv("AGYPOCKET_DESKTOP", raising=False)
    save_settings(SettingsModel(prevent_sleep=False, tunnel_mode="external"))
    monkeypatch.setattr(main, "set_prevent_sleep", lambda _: None)
    monkeypatch.setattr(main, "ensure_dpi_awareness", lambda: None)
    for name in ("start", "restart"):
        monkeypatch.setattr(main.tunnel_manager, name, AsyncMock(side_effect=AssertionError("unexpected tunnel")))
    return _desktop_app(18765)


def _ticket():
    return "/pair?t=desktop-" + main.desktop_pairing_store.create()[0]


def _setup(client):
    response = client.post("/api/auth/setup", json={"passphrase": "fixture-only-password"})
    assert response.status_code == 200
    return response.json()["device_token"]


def test_ticket_replacement_replay_logout_and_phone_compatibility(desktop, isolated_env):
    registry = isolated_env / "device_sessions.json"
    with TestClient(desktop, base_url=ORIGIN, client=LOCAL) as phone:
        mobile = _setup(phone)
        fixed = main.create_pair_token(_local_request())["qr_path"]
        before = registry.read_bytes()
        ui = TestClient(desktop, base_url=ORIGIN, client=LOCAL)
        ticket = _ticket()
        forwarded = {"X-Forwarded-For": "192.0.2.1"}
        assert ui.get(ticket, headers=forwarded, follow_redirects=False).status_code == 401
        login = ui.get(ticket, follow_redirects=False)
        assert login.status_code == 302
        assert "max-age" not in login.headers["set-cookie"].lower()
        assert ui.get(ticket, follow_redirects=False).status_code == 401
        first = ui.get("/api/auth/status").json()["device_token"]
        assert first and first != mobile
        assert not ui.get("/api/auth/status", headers=forwarded).json()["authenticated"]
        assert ui.get("/api/sessions").status_code == 200
        socket_url = ORIGIN.replace("http://", "ws://") + "/ws/chat"
        with ui.websocket_connect(socket_url) as ws:
            assert ws.receive_json()["type"] == "session_snapshot"
        with pytest.raises(WebSocketDisconnect):
            with ui.websocket_connect(socket_url, headers=forwarded.copy()):
                pytest.fail("forwarded desktop login accepted")
        # A non-local desktop header must not bypass CSRF for a valid phone cookie.
        assert phone.post("/api/auth/renew", headers={**forwarded, "X-Agy-Token": first}).status_code == 403
        assert ui.get(_ticket(), follow_redirects=False).status_code == 302
        second = ui.get("/api/auth/status").json()["device_token"]
        assert second and not verify_session_token(first, load_auth_store())
        assert ui.post("/api/auth/logout", headers={"X-Agy-Token": second}).status_code == 200
        assert not verify_session_token(second, load_auth_store())
        assert registry.read_bytes() == before
        assert phone.get("/api/auth/status", headers=forwarded).json()["authenticated"]
        visitor = TestClient(desktop, client=("192.0.2.2", 45000))
        assert visitor.get(fixed, follow_redirects=False).status_code == 302
        assert len(json.loads(registry.read_bytes())["sessions"]) == 2


def test_only_phone_survives_new_process_or_gateway_restart(desktop):
    with TestClient(desktop, base_url=ORIGIN, client=LOCAL) as ui:
        phone = _setup(ui)
        assert ui.get(_ticket(), follow_redirects=False).status_code == 302
        local = ui.get("/api/auth/status").json()["device_token"]
        assert local and verify_session_token(local, load_auth_store())
        check = (
            "import sys, json; from app.config import load_auth_store; "
            "from app.security.auth import verify_session_token; "
            "store = load_auth_store(); "
            "assert [verify_session_token(t, store) for t in json.load(sys.stdin)] == [True, False]"
        )
        subprocess.run(
            [sys.executable, "-B", "-c", check], cwd=Path(__file__).resolve().parents[1],
            input=json.dumps([phone, local]), text=True, check=True, timeout=15,
        )
        unused = _ticket()
    with TestClient(desktop, base_url=ORIGIN, client=LOCAL) as restarted:
        assert not verify_session_token(local, load_auth_store())
        assert restarted.get(unused, follow_redirects=False).status_code == 401
        assert restarted.get("/api/sessions", headers={"X-Agy-Token": phone}).status_code == 200


def test_desktop_management_requires_authentication_and_preserves_pipe(desktop):
    with TestClient(desktop, base_url=ORIGIN, client=LOCAL) as ui:
        phone = _setup(ui)
        anonymous = TestClient(desktop, base_url=ORIGIN, client=LOCAL)
        fake_headers = {"agypocket.pipe": "true", "User-Agent": "AgyPocketDesktop/1.0"}
        assert anonymous.get("/api/tunnel/status", headers=fake_headers).status_code == 401
        for path in ("auth/pair-token", "auth/revoke-all", "tunnel/start", "tunnel/restart", "tunnel/kill"):
            assert anonymous.post("/api/" + path, headers=fake_headers).status_code == 401
            assert ui.post("/api/" + path).status_code == 403
        assert anonymous.get("/api/tunnel/status", headers={"X-Agy-Token": phone}).status_code == 200
        csrf = {"X-CSRF-Token": ui.cookies["agypocket_csrf"]}
        assert ui.post("/api/auth/pair-token", headers=csrf).status_code == 200
        assert main.create_pair_token(_local_request())["reusable"]
        assert ui.get(_ticket(), follow_redirects=False).status_code == 302
        local = ui.get("/api/auth/status").json()["device_token"]
        unused = _ticket()
        assert main.auth_revoke_all(_local_request(), Response())["ok"]
        assert not verify_session_token(local, load_auth_store())
        assert not verify_session_token(phone, load_auth_store())
        assert ui.get(unused, follow_redirects=False).status_code == 401


def test_script_launcher_keeps_direct_local_access_only(desktop, monkeypatch):
    with TestClient(main.app, base_url=ORIGIN, client=LOCAL) as launcher:
        _setup(launcher)
        launcher.cookies.clear()
        route = "/api/auth/pair-token"
        assert launcher.post(route).status_code == 200
        assert launcher.post(route, headers={"Host": "example.invalid"}).status_code == 401
        monkeypatch.setenv("AGYPOCKET_DESKTOP", "1")
        assert launcher.post(route).status_code == 401
