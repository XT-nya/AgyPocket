"""Exercise the real gateway and auth stack without launching a Codex process."""
from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.codex import catalog
from app.codex.transport import CodexTransport
from app.config import SettingsModel, save_settings
from app.main import app


BASE = "/api/codex"
TID = "01234567-89ab-4cde-8fab-0123456789ab"
THREAD = f"{BASE}/threads/{TID}"
ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture(autouse=True)
def offline(monkeypatch, isolated_env):
    # Install before lifespan so even an accidental eager startup is harmless.
    monkeypatch.setattr(CodexTransport, "start", AsyncMock(return_value=None))
    monkeypatch.setattr(CodexTransport, "call", AsyncMock(side_effect=AssertionError("unexpected Codex RPC")))
    monkeypatch.setattr(catalog, "standalone_root", lambda: isolated_env / "standalone")


def setup(client):
    response = client.post("/api/auth/setup", json={"passphrase": uuid4().hex})
    assert response.status_code == 200
    return response.json()


def assert_ws_closed(client, code, headers=ORIGIN, path="/ws/codex"):
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(path, headers=headers):
            pytest.fail("gateway accepted a forbidden WebSocket")
    assert closed.value.code == code


def assert_invalid_frame_closes_socket(ws):
    # Wait for server cleanup before TestClient cancels the ASGI task on exit.
    ws.send_json(None)
    assert ws.receive()["type"] == "websocket.close"


def test_android_public_health_does_not_start_codex(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    health = response.json()
    assert health["ok"] is True
    assert health["service"] == "agypocket"
    assert health["device_name"]
    assert health["connection_mode"] in {"fixed", "temp"}
    client.app.state.codex.rpc.start.assert_not_awaited()


def test_codex_routes_require_login_and_cookie_writes_require_csrf(client):
    setup(client)
    anonymous = TestClient(client.app)
    for path in (f"{BASE}/catalog", f"{BASE}/threads", THREAD, "/api/media?path=codex-image-invalid"):
        assert anonymous.get(path).status_code == 401, path

    writes = [
        ("POST", f"{BASE}/threads", {"project_id": "", "model": ""}),
        ("POST", f"{THREAD}/send", {"text": "test", "mode": "send", "request_id": str(uuid4())}),
        ("POST", f"{THREAD}/interrupt", {}),
        ("POST", f"{THREAD}/questions/t-{uuid4().hex}", {
            "delivery": "reply", "answers": ["B"], "request_id": str(uuid4()),
        }),
        ("POST", f"{THREAD}/open", {}),
        ("POST", f"{THREAD}/queue/{TID}/start", {}),
        ("DELETE", f"{THREAD}/queue/{TID}", None),
        ("POST", f"{BASE}/approvals/{uuid4().hex}", {"allow": True}),
    ]
    for method, path, payload in writes:
        assert anonymous.request(method, path, json=payload).status_code == 401, path
        assert client.request(method, path, json=payload).status_code == 403, path
    wrong = client.post(f"{THREAD}/interrupt", headers={"X-CSRF-Token": "wrong"})
    assert wrong.status_code == 403
    client.app.state.codex.rpc.start.assert_not_awaited()
    client.app.state.codex.rpc.call.assert_not_awaited()


def test_authenticated_catalog_and_create_keep_antigravity_history_separate(client):
    auth = setup(client)
    before = client.get("/api/sessions").json()["sessions"]
    rpc = client.app.state.codex.rpc

    def reply(method, params):
        if method == "thread/list":
            return {"data": [
                {"id": TID, "name": "Desktop", "source": "vscode", "originator": "Codex Desktop"},
                {"id": str(uuid4()), "parentThreadId": TID, "source": "vscode", "originator": "Codex Desktop"},
            ]}
        if method in {"model/list", "project/list"}:
            return {"data": []}
        if method == "thread/start":
            return {"sandbox": {"type": "workspaceWrite"}, "approvalPolicy": "on-request",
                    "approvalsReviewer": "user", "thread": {"id": str(uuid4()), "cwd": params["cwd"],
                               "source": "appServer", "originator": "AgyPocket"}}
        raise AssertionError(f"unexpected RPC {method}")

    rpc.call.side_effect = reply
    phone = TestClient(client.app)
    token = {"X-Agy-Token": auth["device_token"]}
    assert phone.get(f"{BASE}/catalog", headers=token).status_code == 200
    listing = client.get(f"{BASE}/threads")
    assert listing.status_code == 200
    assert listing.headers["Cache-Control"] == "no-store"
    assert [row["id"] for row in listing.json()["data"]] == [TID]
    csrf = {"X-CSRF-Token": auth["csrf_token"]}
    created = client.post(f"{BASE}/threads", headers=csrf, json={"project_id": "", "model": ""})
    assert created.status_code == 200
    assert created.json()["id"] != TID
    assert client.get("/api/sessions").json()["sessions"] == before
    assert client.post("/api/auth/revoke-all", headers=csrf).status_code == 200
    assert phone.get(f"{BASE}/threads", headers=token).status_code == 401


def test_phone_cannot_supply_local_paths_sandbox_or_untyped_approval(client):
    csrf = {"X-CSRF-Token": setup(client)["csrf_token"]}
    assert client.post(f"{BASE}/threads", headers=csrf, json={"cwd": "arbitrary"}).status_code == 422
    payload = {"text": "test", "request_id": str(uuid4()), "sandbox": "arbitrary"}
    assert client.post(f"{THREAD}/send", headers=csrf, json=payload).status_code == 422
    assert client.post(f"{BASE}/approvals/{uuid4().hex}", headers=csrf, json={"allow": "true"}).status_code == 422
    client.app.state.codex.rpc.call.assert_not_awaited()


def test_codex_ws_requires_login_and_matching_origin(client):
    auth = setup(client)
    assert_ws_closed(TestClient(client.app), 4401)
    assert_ws_closed(client, 4401, {"Origin": "https://elsewhere.example"})
    with client.websocket_connect("/ws/codex", headers=ORIGIN) as ws:
        assert ws.receive_json() == {"type": "approvals", "data": []}
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        assert_invalid_frame_closes_socket(ws)
    # A WebView can authenticate a socket with a device token before it has cookies.
    phone = TestClient(client.app)
    path = "/ws/codex?token=" + auth["device_token"]
    with phone.websocket_connect(path, headers=ORIGIN) as ws:
        assert ws.receive_json() == {"type": "approvals", "data": []}
        assert_invalid_frame_closes_socket(ws)
    assert client.post("/api/auth/revoke-all", headers={"X-CSRF-Token": auth["csrf_token"]}).status_code == 200
    assert_ws_closed(phone, 4401, path=path)
    assert not client.app.state.codex.peers


def test_disabled_codex_keeps_gateway_available(isolated_env):
    save_settings(SettingsModel(codex_enabled=False))
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        auth = setup(client)
        # Remote settings must not override the local opt-out.
        client.patch("/api/settings", headers={"X-CSRF-Token": auth["csrf_token"]},
                     json={"codex_enabled": True})
        assert client.get(f"{BASE}/catalog").status_code == 403
        assert client.get(f"{BASE}/threads").status_code == 403
        assert_ws_closed(client, 4401)
        assert client.get("/api/health").json()["ok"] is True
        assert client.get("/api/sessions").status_code == 200
        CodexTransport.start.assert_not_awaited()
        CodexTransport.call.assert_not_awaited()


def test_question_reconnect_and_explicit_authenticated_answer(client):
    import asyncio
    from app.codex.questions import REQUEST
    from app.codex.service import State

    auth = setup(client)
    service = client.app.state.codex
    pending = {}

    async def start_question():
        service.states[TID] = State(owned=True, active="running")
        pending["task"] = asyncio.create_task(service.event(REQUEST, {
            "threadId": TID, "turnId": "running", "itemId": "ask", "isBlocking": True,
            "questions": [{"id": "theme", "question": "Pick a theme", "header": "Desktop",
                           "options": [{"label": "Blue", "description": "Default"},
                                       {"label": "Green", "description": "Optional"}]}],
        }, 41))
        await asyncio.sleep(0)

    with client.websocket_connect("/ws/codex", headers=ORIGIN) as ws:
        assert ws.receive_json()["type"] == "approvals"
        client.portal.call(start_question)
        message = ws.receive_json()
        assert message["type"] == "questions"
        prompt, = message["data"]
        assert not prompt["external"] and prompt["thread_id"] == TID
        assert_invalid_frame_closes_socket(ws)
    assert not pending["task"].done()
    with client.websocket_connect("/ws/codex", headers=ORIGIN) as ws:
        ws.send_json({"type": "hello"})
        assert ws.receive_json()["type"] == "approvals"
        assert ws.receive_json()["type"] == "approvals"
        assert ws.receive_json() == message
        path = f'{THREAD}/questions/{prompt["id"]}'
        client.headers["X-CSRF-Token"] = auth["csrf_token"]
        body = dict(answers=["Green"], delivery="reply", request_id=str(uuid4()))
        for invalid in (dict(allow=True), dict(answers=["Pink"]), dict(answers=[False]),
                        dict(answers=["x" * 4001]), dict(answers=[]), dict(delivery="steer")):
            assert client.post(path, json={**body, **invalid}).status_code == 422
        assert client.post(path, json={**body, "delivery": "queue"}).status_code == 409
        assert client.post(path.replace(TID, str(uuid4())), json=body).status_code == 409
        assert not pending["task"].done()
        assert client.post(path, json=body).status_code == 200
        assert ws.receive_json() == {"type": "questions", "data": []}
        assert client.post(path, json=body).status_code == 409
        assert_invalid_frame_closes_socket(ws)
    assert pending["task"].result() == {"answers": {"theme": {"answers": ["Green"]}}}
    assert service.approvals.list() == []
    service.rpc.call.assert_not_awaited()

def test_phone_cannot_select_shared_writer_or_elevate_permissions(client):
    from app.config import load_settings
    auth = setup(client)
    client.patch("/api/settings", headers={"X-CSRF-Token": auth["csrf_token"]},
                 json={"codex_transport": "direct", "codex_link": "desktop",
                       "codex_follow_desktop": True, "confirm_desktop_permissions": True})
    assert load_settings().codex_transport == "stdio"
    assert not load_settings().codex_follow_desktop
