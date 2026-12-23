"""Phone media capabilities are issued only for the corresponding visible messages."""
import asyncio
import base64
import json
import os
from io import BytesIO
from pathlib import Path
import time
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image
import pytest

from app.codex import pictures, phone_images, relay
from app.codex.media import MediaRegistry
from app.codex.projection import project_turns
from app.codex.transport import TransportError


def image():
    buf = BytesIO()
    Image.new("RGB", (1200, 32), "red").save(buf, "PNG")
    return buf.getvalue()


def url():
    return "data:image/png;base64," + base64.b64encode(image()).decode("ascii")


def uid():
    return str(uuid4())


@pytest.fixture
def data(isolated_env, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(isolated_env / ".codex"))
    project = isolated_env / "工作 项目"
    project.mkdir()
    return {"id": uid(), "cwd": str(project)}


def present(media, thread, *contents, turn=None):
    turns = [{"id": turn or uid(), "items": contents}]
    return media.present(thread, turns, project_turns(turns))


def user(*parts, key="user"):
    return {"id": key, "type": "userMessage", "content": list(parts)}


def test_explicit_attachment_outside_project_is_not_a_folder_grant(data, isolated_env):
    path = isolated_env / "照片 (1).png"
    path.write_bytes(image())
    media = MediaRegistry()
    output = present(media, data, user({"type": "localImage", "path": str(path)}),
                     {"id": "msg", "type": "agentMessage", "text": f"![图]({path})"})
    pic = output[0]["images"][0]["handle"]
    assert output[0]["text"] == "" and str(path) not in json.dumps(output[0], ensure_ascii=False)
    assert "codex-image-" not in output[1]["text"]
    assert media.read(data["id"], pic) == image()
    with pytest.raises(PermissionError):
        media.resolve(pic)
    with pytest.raises(PermissionError):
        media.read(uid(), pic)
    path.write_bytes(b"replaced")
    with pytest.raises(PermissionError):
        media.read(data["id"], pic)


def test_generated_only_current_thread_and_link_with_parentheses(data, isolated_env):
    media = MediaRegistry()
    directory = isolated_env / ".codex" / "generated_images"
    folder = directory / data["id"]
    folder.mkdir(parents=True)
    good = folder / "image (2).png"
    good.write_bytes(image())
    foreign = directory / uid() / good.name
    foreign.parent.mkdir()
    foreign.write_bytes(image())
    path = ("/" if os.name == "nt" else "") + good.as_posix()
    items = present(media, data,
                    {"type": "imageGeneration", "id": "a", "status": "completed", "savedPath": str(good)},
                    {"type": "agentMessage", "id": "b", "text": f"![图]({path}) [x]({foreign.as_uri()})"},
                    {"type": "imageGeneration", "id": "c", "status": "completed", "savedPath": str(foreign)})
    assert items[0]["role"] == "assistant" and items[0]["images"][0]["handle"]
    assert items[1]["text"].count("codex-image-") == 1
    assert "handle" not in items[2]["images"][0]


def test_inline_images_reject_remote_or_unknown_content(data):
    media = MediaRegistry()
    links = ["https://invalid.test/a.jpg", "data:image/svg+xml;base64,PHN2Zz4=",
             "data:image/png;base64,QUJD", url().replace("png", "jpeg"), url()]
    entry, = present(media, data, user(*({"type": "image", "url": link} for link in links)))
    assert [bool(i.get("handle")) for i in entry["images"]] == [False] * 4 + [True]
    assert "data:" not in json.dumps(entry)
    assert media.read(data["id"], entry["images"][-1]["handle"]) == image()
    for invalid in links[:-1]:
        with pytest.raises(ValueError):
            pictures.uploads([invalid])
    with pytest.raises(ValueError):
        pictures.uploads([url()] * 5)


def test_scope_restricted_reference_and_authenticated_original(data, client, monkeypatch):
    svc = client.app.state.codex
    tid, turn = data["id"], uid()
    ref = {"turnId": turn, "itemId": "msg", "index": 1, "sourceKey": "verified"}
    parts = [{"type": "text", "text": "caption"}, {"type": "image", "imageRef": ref}]
    item, = present(svc.media, data, user(*parts, key="msg"), turn=turn)
    invalid, = present(svc.media, data, user(*parts, key="msg"), turn=uid())
    assert "handle" not in invalid["images"][0]
    assert "verified" not in json.dumps(item)
    handle = item["images"][0]["handle"]
    route = f"/api/codex/threads/{tid}/images/{handle}"
    assert client.get(route).status_code == 401
    assert client.post("/api/auth/setup", json={"passphrase": uid()}).is_success
    auth = client.get("/api/auth/status").json()
    assert len(auth["codex_cache_scope"]) == 32 and auth["codex_cache_scope"] not in auth["device_token"]
    assert auth["codex_cache_scope"] == client.get("/api/auth/status").json()["codex_cache_scope"]
    monkeypatch.setattr(svc.catalog, "refresh", AsyncMock())
    rpc = AsyncMock(return_value={"url": url()})
    monkeypatch.setattr(svc.rpc, "call", rpc)
    assert client.get(route).status_code == 404
    svc.catalog.threads = {tid: data}
    assert client.get(route.replace(tid, uid())).status_code == 404
    rpc.assert_not_awaited()
    response = client.get(route)
    rpc.assert_awaited_once_with("thread/images/read", {"threadId": tid, **ref}, timeout=18)
    assert response.headers["content-type"] == "image/webp"
    assert max(Image.open(BytesIO(response.content)).size) == 800
    full = client.get(route + "?original=true")
    assert full.content == image() and "no-store" in full.headers["cache-control"]
    rpc.return_value = {"url": "https://invalid.test/x.jpg"}
    assert client.get(route).status_code == 404


def test_legacy_without_image_deferral(client, monkeypatch):
    svc = client.app.state.codex
    monkeypatch.setattr(svc.rpc, "_experimental", True)
    params = {"threadId": "t", "itemsView": "full", "limit": 1}
    rpc = AsyncMock(side_effect=[{"data": [{"id": "turn"}]}, TransportError("unsupported", -32601), {"data": []}])
    monkeypatch.setattr(svc.rpc, "call", rpc)
    assert asyncio.run(svc._history(params)) == {"data": []}
    assert rpc.await_args.args == ("thread/turns/list", params)


def test_phone_image_paths_expire_and_bind_to_receipt(data):
    port = relay.setup()
    tid, turn, mid = data["id"], uid(), uid()
    with port.db(write=True) as db:
        db.execute("INSERT INTO live VALUES(?,?,'hook',?,1)", (tid, turn, int(time.time())))
    photos = pictures.uploads([url()])
    phone_images.send(tid, turn, mid, "photo", photos)
    file, = phone_images._files(tid, mid)
    assert file.read_bytes() == image()
    assert not phone_images._files(uid(), mid)
    snapshot = relay.snapshot(tid)
    assert str(file) in snapshot["items"][0]["_body"]
    receipt = phone_images.present(tid, relay.public(snapshot, turn), MediaRegistry())
    assert receipt["items"][0]["images"][0]["handle"]
    assert "phone-images" not in json.dumps(receipt)
    with pytest.raises(HTTPException):
        phone_images.send(tid, turn, mid, "photo", photos)
    assert file.exists()
    relay.cancel(tid, mid)
    phone_images.remove(tid, mid)
    assert not file.exists()
    with pytest.raises(HTTPException):
        phone_images.send(tid, uid(), uid(), "stale", photos)
    assert not list(file.parent.iterdir())
    other = uid()
    phone_images.send(tid, turn, other, "", photos)
    file, = phone_images._files(tid, other)
    os.utime(file, (1, 1))
    assert phone_images.prune() == 0 and not file.exists()
