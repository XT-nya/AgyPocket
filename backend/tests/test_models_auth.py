from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main
from app.agy.models_catalog import ModelCatalogService, parse_agy_models_output
from app.config import load_auth_store
from app.security.auth import SESSION_TTL_SECONDS, PairingTokenStore, create_session_token, verify_session_token


@pytest.fixture
def device(client):
    response = client.post("/api/auth/setup", json={"passphrase": "test-passphrase"})
    assert response.status_code == 200
    return response.json()["device_token"]


def test_catalog_api(client, device, monkeypatch):
    catalog = ModelCatalogService()
    monkeypatch.setattr(main, "model_catalog_service", catalog)
    rows = "Fetching available models...\nunit-high\tUnit (High)\nunit-medium   Unit (Medium)\n"
    monkeypatch.setattr(catalog, "_fetch_cli", AsyncMock(return_value=parse_agy_models_output(rows)))
    session = main.session_store.create_session(model="Unit (High)")
    data = client.get("/api/models", params={"session_id": session.id}).json()
    assert data["error"] is None and data["source"] == "cli"
    assert data["current_model_id"] == "unit-high"
    assert data["current_model_name"] == "Unit (High)"
    family = data["families"][0]
    assert family["default_effort"] == "medium"
    assert family["short_name"] and all(i["short_name"] for i in family["efforts"])
    monkeypatch.setattr(catalog, "_fetch_cli", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr(catalog, "_fetch_bridge", AsyncMock(side_effect=NotImplementedError()))
    result = client.get("/api/models?refresh=true").json()
    assert result["cached"] and result["families"] and result["error"] is None


def test_catalog_empty_exception_and_bridge(client, device, monkeypatch):
    catalog = ModelCatalogService()
    monkeypatch.setattr(main, "model_catalog_service", catalog)
    monkeypatch.setattr(catalog, "_fetch_cli", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr(catalog, "_fetch_bridge", AsyncMock(side_effect=NotImplementedError()))
    monkeypatch.setattr(catalog, "_local_models", lambda: [])
    data = client.get("/api/models").json()
    assert data["error"].strip() and "NotImplementedError" in data["error"]
    rows = parse_agy_models_output(json.dumps({"models": [
        {"modelId": "unit-low", "displayName": "Unit (Low)"},
        {"modelId": "hidden-high", "displayName": "Hidden", "disabled": True},
    ]}))
    monkeypatch.setattr(catalog, "_fetch_bridge", AsyncMock(return_value=rows))
    data = client.get("/api/models?refresh=true").json()
    assert data["source"] == "bridge" and data["error"] is None
    assert len(data["families"]) == 1


def test_restart_and_sliding_session(client, device, isolated_env):
    assert (isolated_env / "device_sessions.json").exists()
    code = (
        "from app.config import load_auth_store; "
        "from app.security.auth import verify_session_token; "
        "import sys; assert verify_session_token(sys.stdin.read(), load_auth_store())"
    )
    subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(__file__).resolve().parents[1],
                   input=device, text=True, check=True)
    store = load_auth_store()
    token = create_session_token(store, now=1000)
    assert verify_session_token(token, store, now=1000 + SESSION_TTL_SECONDS - 10)
    assert verify_session_token(token, store, now=1000 + SESSION_TTL_SECONDS + 10)
    assert not verify_session_token(token, store, now=1000 + SESSION_TTL_SECONDS * 3)


def test_fixed_reuse_reset_and_bookmark(client, device, monkeypatch):
    pair = client.post("/api/auth/pair-token").json()
    assert pair["reusable"] and pair["expires_at"] == 0
    monkeypatch.setattr(main, "pairing_store", PairingTokenStore())
    assert client.post("/api/auth/pair-token").json()["token"] == pair["token"]
    phone = TestClient(client.app)
    for visitor in (phone, TestClient(client.app)):
        assert visitor.get(pair["qr_path"], follow_redirects=False).status_code == 302
    renewed = client.post("/api/auth/pair-token?reset=true").json()
    assert renewed["token"] != pair["token"]
    assert TestClient(client.app).get(pair["qr_path"], follow_redirects=False).status_code == 401
    response = phone.get(pair["qr_path"], follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == "/"
    assert "HttpOnly" in response.headers["set-cookie"]
    assert phone.get("/api/auth/status").json()["device_token"]


@pytest.mark.parametrize("header", ["Authorization", "X-Agy-Token"])
def test_token_headers(client, device, header):
    phone = TestClient(client.app)
    headers = {header: ("Bearer " if header == "Authorization" else "") + device}
    assert phone.get("/api/sessions", headers=headers).status_code == 200
    phone.cookies.clear()
    assert phone.get("/pair?t=expired", headers=headers, follow_redirects=False).status_code == 302
    phone.cookies.clear()
    assert phone.post("/api/auth/renew", headers=headers).json()["device_token"] == device
    assert phone.get("/api/auth/status").json()["authenticated"]
    assert phone.post("/api/auth/logout", headers=headers).status_code == 200
    assert phone.get("/api/sessions", headers=headers).status_code == 401


def test_ws_token_snapshot_and_ping(client, device):
    phone = TestClient(client.app)
    with phone.websocket_connect("/ws/chat?token=" + device) as ws:
        snapshot = ws.receive_json()
        assert snapshot["type"] == "session_snapshot"
        assert snapshot["sessions"][0]["running"] is False
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        ws.send_json({"type": "watch_session", "session_id": snapshot["sessions"][0]["id"]})
        assert ws.receive_json()["app_status"] == "idle"
    with pytest.raises(WebSocketDisconnect):
        with phone.websocket_connect("/ws/chat?token=invalid"):
            pytest.fail("invalid token accepted")

def test_heartbeat_and_revoke(client, device, monkeypatch):
    monkeypatch.setattr(main, "WS_HEARTBEAT_SECONDS", 0.05)
    phone = TestClient(client.app)
    with phone.websocket_connect("/ws/chat?token=" + device) as ws:
        assert ws.receive_json()["type"] == "session_snapshot"
        assert ws.receive_json()["type"] == "ping"
        ws.send_json({"type": "pong"})
    pair = client.post("/api/auth/pair-token").json()
    assert client.post("/api/auth/revoke-all").status_code == 200
    assert phone.get("/api/sessions", headers={"X-Agy-Token": device}).status_code == 401
    assert phone.get(pair["qr_path"], follow_redirects=False).status_code == 401


def test_temp_is_single_use(client, device):
    assert client.patch("/api/settings", json={"connection_mode": "temp"},
                        headers={"X-Agy-Token": device}).status_code == 200
    pair = client.post("/api/auth/pair-token").json()
    assert not pair["reusable"]
    assert TestClient(client.app).get(pair["pair_path"], follow_redirects=False).status_code == 302
    assert TestClient(client.app).get(pair["pair_path"], follow_redirects=False).status_code == 401
