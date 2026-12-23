"""Native inline photos, same-turn steering and readback using a loopback model."""
import asyncio
import base64
import io
import json
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

from smoke_codex_local import isolated, mock, TestClient, request, send, wait_for_snapshot, MockResponses


def png(color):
    out = io.BytesIO()
    Image.new("RGB", (96, 64), color).save(out, "PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode("ascii")


async def run(fixture, cwd):
    from app import main
    from app.codex import catalog
    from app.config import SettingsModel, save_settings
    from app.codex.transport import CodexTransport

    save_settings(SettingsModel(prevent_sleep=False, codex_sandbox="read-only"))
    calls = []
    original = MockResponses.do_POST

    def respond(req):
        data = req.rfile.read(int(req.headers["Content-Length"]))
        req.rfile = io.BytesIO(data)
        calls.append(json.loads(data)["input"])
        return original(req)

    async def ignore(*args):
        pass

    peer = CodexTransport(ignore)
    with (
        patch.object(MockResponses, "do_POST", respond),
        patch.object(catalog, "standalone_root", return_value=cwd / "standalone"),
        patch.object(main, "set_prevent_sleep"),
        patch.object(main, "ensure_dpi_awareness"),
        TestClient(main.app, client=("127.0.0.1", 50000)) as client,
    ):
        try:
            assert not (await peer.call("thread/list", {}))["data"]
            test = (await peer.call("thread/start", {
                "cwd": str(cwd), "historyMode": "paginated", "sandbox": "read-only",
            }))["thread"]
            assert test["modelProvider"] == "pocket_mock"
            setup = request(client, "POST", "/api/auth/setup", passphrase=uuid4().hex)
            client.headers["X-CSRF-Token"] = setup["csrf_token"]
            api = "/api/codex/threads"
            features = request(client, "GET", "/api/codex/catalog")
            assert features["image_input"] and features["models"]
            created = request(client, "POST", api, project_id="", model=features["models"][0]["id"])
            tid = created["id"]
            path = api + "/" + tid
            send(client, path, "图 A", images=[png("red")])
            assert fixture.started.wait(12)
            assert any(c.get("type") == "input_image" for row in calls[0]
                       for c in row.get("content", []) if isinstance(c, dict))
            snap = wait_for_snapshot(client, path, lambda s: s.get("steer_turn_id"))
            send(client, path, "", mode="steer", images=[png("blue")], expected_turn_id=snap["steer_turn_id"])
            fixture.release.set()
            snap = wait_for_snapshot(client, path, lambda s: s["thread"]["status"] == "idle")
            assert "data:image" not in json.dumps(snap)
            photos = [p for i in snap["items"] if i["role"] == "user" for p in i.get("images", ())]
            assert len(photos) == 2, ("missing native photos", len(photos))
            assert snap["queue"] == []
            print("PASS native image input, picture-only steering, no queue or data URI in phone snapshots")
            for photo, channel in zip(photos, (0, 2)):
                url = path + "/images/" + photo["handle"]
                preview = client.get(url)
                assert preview.status_code == 200 and preview.headers["content-type"] == "image/webp"
                response = client.get(url + "?original=true")
                assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
                im = Image.open(io.BytesIO(response.content)).convert("RGB")
                assert im.getpixel((0, 0))[channel] > 200
                assert client.get(api + "/" + test["id"] + "/images/" + photo["handle"]).status_code == 404
            print("PASS two thumbnail and original pairs, color and thread binding")
        finally:
            fixture.release.set()
            await peer.close()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions are required for this smoke test.")
    with isolated() as (home, project), mock(home) as server:
        asyncio.run(run(server, project))
