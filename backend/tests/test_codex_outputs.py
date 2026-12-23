"""No file payload in chat or cache. Only explicitly requested, revalidated downloads."""
from __future__ import annotations

import asyncio
import json
import os
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.codex import outputs
from app.codex.projection import project_turns
from app.codex.routes import _Attachment
from app.codex.transport import CodexTransport
from app.config import SettingsModel, save_settings


@pytest.fixture(autouse=True)
def offline(isolated_env, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(isolated_env / ".codex"))
    monkeypatch.setattr(CodexTransport, "start", AsyncMock(return_value=None))
    monkeypatch.setattr(CodexTransport, "call", AsyncMock(side_effect=AssertionError("unexpected Codex RPC")))


@pytest.fixture
def thread(isolated_env):
    workspace = isolated_env / "studio"
    workspace.mkdir()
    return {"id": str(uuid4()), "cwd": str(workspace), "source": "vscode", "originator": "Codex Desktop"}


def message(text, **extra):
    return {"id": "answer", "type": "agentMessage", "text": text, **extra}


def present(thread, *raw):
    turns = [{"id": "turn", "items": list(raw)}]
    items = project_turns(turns)
    grants = outputs.project(thread, turns, items)
    return items, grants


def test_card_contains_only_display_metadata_and_does_not_open_files(thread, monkeypatch):
    path = Path(thread["cwd"]) / "小 结 (2).pdf"
    path.write_bytes(b"private")
    paths = [path.as_uri(), f"<{path}>", path.name, str(path).replace(" ", "%20")]
    text = " ".join(f"[下载]({p})" for p in paths)
    text += f"\n成品：{path}。\n\n`{path}`"
    monkeypatch.setattr(Path, "open", lambda *a, **kw: pytest.fail("file opened while projecting metadata"))
    items, grants = present(thread, message(text))
    assert len(grants) == 1
    assert items[0]["files"] == [{"handle": next(iter(grants)), "turn": "turn", "name": path.name, "size": 7}]
    assert "private" not in json.dumps(items)
    assert str(path) not in items[0]["text"] and "file:///" not in items[0]["text"]
    assert present(thread, message(text))[1] == grants
    assert present(thread, message(f"本次生成 `{path.name}`。"))[1] == grants
    assert not set(present(dict(thread, id=str(uuid4())), message(text))[1]).intersection(grants)


def test_links_and_new_native_documents_are_deduplicated_within_a_turn(thread):
    root = Path(thread["cwd"])
    for name in ["brief.pdf", "new.mp4", "code.py", "preview.png", "config.json"]:
        (root / name).write_bytes(b"hello")
    changes = {"id": "tool", "type": "fileChange", "status": "completed", "changes": [
        {"path": str(root / name), "kind": {"type": "add"}, "diff": "PRIVATE"}
        for name in ["brief.pdf", "new.mp4", "code.py", "preview.png", "config.json"]]}
    items, _ = present(thread, changes, message("[成果](brief.pdf) ![预览](preview.png)"))
    assert [f["name"] for f in items[1]["files"]] == ["brief.pdf", "new.mp4"]
    assert "files" not in items[0] and "PRIVATE" not in json.dumps(items)
    assert [f["name"] for f in present(thread, changes)[0][0]["files"]] == ["brief.pdf", "new.mp4"]
    assert not present(thread, dict(changes, status="failed"))[1]
    assert not present(thread, dict(changes, moderation={"display": {"mode": "block"}}))[1]
    assert not present(thread, dict(changes, changes=[
        {"path": str(root / "brief.pdf"), "kind": {"type": "update"}}]))[1]
    assert not present(thread, message("[定位源码](code.py#L3)"))[1]
    assert present(thread, message("[脚本](code.py)"))[0][0]["files"][0]["name"] == "code.py"


def test_no_grants_from_user_tools_hidden_messages_code_or_untrusted_paths(thread, isolated_env):
    root = Path(thread["cwd"])
    (root / "report.pdf").write_bytes(b"output")
    outside = isolated_env / "other.pdf"
    outside.write_bytes(b"other")
    link = "[report](report.pdf)"
    for raw in (
        {"id": "user", "type": "userMessage", "content": [{"type": "text", "text": link}]},
        {"id": "tool", "type": "commandExecution", "aggregatedOutput": link},
        {"id": "plan", "type": "plan", "text": link},
        message(link, phase="commentary"),
        message(link, moderation={"display": {"mode": "hide"}}),
        message(link, status="inProgress"),
        message(f"```md\n{link}\n{root / 'report.pdf'}\n```"),
        message(f"`{link}`"),
    ):
        assert not present(thread, raw)[1]
    private = [".env.txt", "auth.json", "config.json", "pair_qr.json", "passwords.csv", "api-key.txt",
               "keys.pem", "state.db", "secret.zip", "credentials/file.txt", ".ssh/data.txt",
               ".git/HEAD.txt", ".codex/sessions/test.md", "node_modules/foo/readme.md"]
    for name in private:
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"PRIVATE")
    for target in [*private, str(outside), "../other.pdf", "%2e%2e/other.pdf", "file://network/share/report.pdf",
                   "//network/share/report.pdf", "https://invalid.test/report.pdf", "report.pdf:extra.md",
                   "%00report.pdf", "/api/media?path=report.pdf"]:
        assert not present(thread, message(f"[bad](<{target}>)"))[1], target
    assert not present(dict(thread, cwd=str(root.anchor)), message(f"[bad]({root / 'report.pdf'})"))[1]


def test_no_hardlinks_or_symlinks(thread, isolated_env):
    root = Path(thread["cwd"])
    private = isolated_env / "test.txt"
    private.write_bytes(b"do not serve")
    os.link(private, root / "linked.txt")
    assert not present(thread, message("[test](linked.txt)"))[1]
    try:
        (root / "ptr.txt").symlink_to(private)
    except OSError:
        # Windows may reserve symlink creation for developers or admins.
        return
    assert not present(thread, message("[test](ptr.txt)"))[1]


@pytest.fixture
def download(client, thread):
    password = uuid4().hex
    auth = client.post("/api/auth/setup", json={"passphrase": password}).json()
    path = Path(thread["cwd"]) / "交付文件 + 计划 (一).txt"
    path.write_bytes(b"test" * 200000)
    item = message(f"[文本](<{path}>)")
    card = present(thread, item)[0][0]["files"][0]
    service = client.app.state.codex

    def reply(method, params):
        if method == "thread/list":
            assert params["currentAccountOnly"] and not params["archived"]
            return {"data": [thread]}
        if method == "project/list":
            return {"data": []}
        assert params["threadId"] == thread["id"]
        if method == "thread/read":
            return {"thread": thread}
        if method == "thread/items/list":
            assert params["deferImages"] and params["deferOutput"]["commandExecution"]
            return {"data": [{"turnId": "turn", "item": item}] if params["turnId"] == "turn" else []}
        raise AssertionError("unexpected RPC " + method)

    service.rpc.call.side_effect = reply
    base = "/api/codex/threads/" + thread["id"]
    start = base + "/files/" + card["handle"] + "/prepare"
    headers = {"X-Agy-Token": auth["device_token"]}

    def prepare(**kwargs):
        return client.post(start, json={"turn": card["turn"], **kwargs}, headers=headers)

    return path, item, base, start, prepare, headers, password


def test_receipt_requires_device_cookie_csrf_live_thread_and_only_streams_on_demand(client, download, monkeypatch):
    path, _, base, start, prepare, headers, password = download
    other = TestClient(client.app)
    assert other.post(start, json={"turn": "turn"}).status_code == 401
    assert client.post(start, json={"turn": "turn"}).status_code == 403
    assert prepare(path=str(path)).status_code == 422
    assert prepare(turn="../unsafe").status_code == 422
    assert prepare(turn="different").status_code == 404
    forged = base + "/files/" + "0" * 40 + "/prepare"
    assert client.post(forged, json={"turn": "turn"}, headers=headers).status_code == 404
    opened = []
    original = Path.open

    def track(file, *a, **kw):
        if file == path:
            opened.append(file)
        return original(file, *a, **kw)

    monkeypatch.setattr(Path, "open", track)
    prepared = prepare()
    assert prepared.status_code == 200 and set(prepared.json()) == {"ticket"}
    assert prepared.headers["cache-control"] == "no-store"
    url = base + "/downloads/" + prepared.json()["ticket"]
    assert other.get(url).status_code == 401
    assert other.post("/api/auth/login", json={"passphrase": password}).status_code == 200
    assert other.get(url).status_code == 404
    forged = "/api/codex/threads/" + str(uuid4()) + "/downloads/" + prepared.json()["ticket"]
    assert client.get(forged).status_code == 404
    assert opened == []
    response = client.get(url)
    assert opened == [path] and response.content == b"test" * 200000
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-length"] == "800000"
    assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''" + quote(path.name)
    assert response.headers["cache-control"] == "no-store" and response.headers["x-content-type-options"] == "nosniff"
    assert client.get(url).status_code == 404


def test_android_listener_handshake_transfers_file_once(client, download, monkeypatch):
    _, _, base, _, prepare, _, _ = download
    # WebView consumes the headers, then MainActivity re-opens with the cookie.
    url = base + "/downloads/" + prepare(android=True).json()["ticket"]
    with monkeypatch.context() as m:
        m.setattr(outputs.Output, "open", lambda *a: pytest.fail("WebView started a second stream"))
        first = client.get(url)
        assert first.status_code == 200 and first.content == b""
        assert first.headers["content-disposition"].startswith("attachment;")
    assert client.get(url).content == b"test" * 200000
    assert client.get(url).status_code == 404


def test_recheck_files_after_replacement_deletion_rollback_and_account_changes(client, download, thread):
    path, item, base, _, prepare, _, _ = download
    original = item["text"]
    item["text"] = "rolled back"
    assert prepare().status_code == 404
    item["text"] = original
    stale = base + "/downloads/" + prepare().json()["ticket"]
    thread["parentThreadId"] = str(uuid4())
    assert client.get(stale).status_code == 404
    thread.pop("parentThreadId")
    href = base + "/downloads/" + prepare().json()["ticket"]
    path.write_bytes(b"private replacement")
    assert client.get(href).status_code == 404
    assert prepare().status_code == 404
    path.unlink()
    assert prepare().status_code == 404
    thread["parentThreadId"] = str(uuid4())
    assert prepare().status_code == 404


def test_expiration_and_feature_disable(client, download):
    _, _, base, _, prepare, _, _ = download
    ticket = prepare().json()["ticket"]
    pending = client.app.state.codex.downloads.pending[ticket]
    pending.expires = 0
    assert client.get(base + "/downloads/" + ticket).status_code == 404
    ticket = prepare().json()["ticket"]
    save_settings(SettingsModel(codex_enabled=False))
    assert prepare().status_code == 403
    assert client.get(base + "/downloads/" + ticket).status_code == 403


def test_stream_bounds_and_cleanup_even_on_disconnect():
    async def run(disconnect):
        data = BytesIO(b"x" * 800000)
        response = _Attachment(data, 600000, {})
        parts = []

        async def send(message):
            if message["type"] == "http.response.body":
                parts.append(len(message["body"]))
                if disconnect:
                    raise RuntimeError("simulated cancellation")

        try:
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send)
        except RuntimeError as exc:
            assert disconnect and "cancellation" in str(exc)
        assert data.closed and max(parts) <= 256 * 1024
        assert sum(parts) == (256 * 1024 if disconnect else 600000)

    asyncio.run(run(False))
    asyncio.run(run(True))
