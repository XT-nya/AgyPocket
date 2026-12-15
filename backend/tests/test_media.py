from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from app.agy import media
from app.config import load_settings, save_settings

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00\x02"
    b"\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _setup_auth_and_workspace(client: TestClient, ws_dir: Path) -> None:
    res = client.post("/api/auth/setup", json={"passphrase": "StrongPassword123"})
    assert res.status_code == 200
    settings = load_settings()
    save_settings(settings.model_copy(update={"workspace_dir": str(ws_dir)}))


def test_media_requires_authentication(client: TestClient, tmp_path: Path):
    target = tmp_path / "demo.png"
    target.write_bytes(PNG_1X1)
    assert client.post("/api/auth/setup", json={"passphrase": "StrongPassword123"}).status_code == 200
    client.cookies.clear()
    r = client.get("/api/media", params={"path": str(target)})
    assert r.status_code == 401


def test_media_serves_whitelisted_and_blocks_outside_or_sensitive(client: TestClient, isolated_env: Path, tmp_path: Path):
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True, exist_ok=True)

    _setup_auth_and_workspace(client, ws_dir)

    img = ws_dir / "截图_测试.png"
    img.write_bytes(PNG_1X1)
    svg = ws_dir / "diagram.svg"
    svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    env_file = ws_dir / ".env"
    env_file.write_text("SECRET=1", encoding="utf-8")
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("nope", encoding="utf-8")

    # 1. Valid Windows path inside workspace
    r_img = client.get("/api/media", params={"path": str(img)})
    assert r_img.status_code == 200
    assert r_img.headers["content-type"].startswith("image/png")
    assert r_img.headers.get("cache-control") == "private, max-age=3600"
    assert r_img.content == PNG_1X1

    # 2. Valid file:/// URI with URL-encoded Chinese filename + download=1
    file_uri = img.as_uri()
    r_dl = client.get("/api/media", params={"path": file_uri, "download": "1"})
    assert r_dl.status_code == 200
    disp = r_dl.headers.get("content-disposition", "")
    assert "attachment" in disp
    assert quote("截图_测试.png", safe="") in disp

    # 3. SVG must force attachment disposition
    r_svg = client.get("/api/media", params={"path": str(svg)})
    assert r_svg.status_code == 200
    assert "attachment" in r_svg.headers.get("content-disposition", "")

    # 4. Missing file inside whitelist -> 404
    r_missing = client.get("/api/media", params={"path": str(ws_dir / "missing.png")})
    assert r_missing.status_code == 404

    # 5. Path traversal, outside whitelist, relative path, and sensitive files -> 403
    traversal = str(ws_dir / ".." / "outside" / "secret.txt")
    for bad in [
        traversal,
        str(outside_file),
        "relative/demo.png",
        str(env_file),
        str(isolated_env / "auth.json"),
    ]:
        r_bad = client.get("/api/media", params={"path": bad})
        assert r_bad.status_code == 403, f"Expected 403 for {bad}, got {r_bad.status_code}"


def test_decode_local_path_handles_encoded_uri_and_line_fragment():
    path_str, frag = media.decode_local_path("file:///d%3A/Antigravity%20work/%E7%AC%94%E8%AE%B0.md#L10-L25")
    assert path_str.lower().endswith("笔记.md")
    assert frag == "#L10-L25"
    assert media.decode_local_path("https://example.com/a.png") == ("", "")


def test_load_agy_meme_v2_pack_and_serve_webp(client: TestClient, tmp_path: Path, monkeypatch):
    import json

    packs_root = tmp_path / "meme-packs"
    pack_dir = packs_root / "gemini-neko"
    img_dir = pack_dir / "memes" / "happy"
    img_dir.mkdir(parents=True, exist_ok=True)

    webp_bytes = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x00\x00\x00\x00"
    ok_img = img_dir / "all-checks-pass.webp"
    ok_img.write_bytes(webp_bytes)

    outside_img = tmp_path / "escape.webp"
    outside_img.write_bytes(webp_bytes)

    (pack_dir / "memes.json").write_text(
        json.dumps(
            {
                "manifest": {"id": "gemini-neko"},
                "memes": [
                    {
                        "path": "memes/happy/all-checks-pass.webp",
                        "file_name": "all-checks-pass.webp",
                        "caption": "测试全绿通过",
                    },
                    {
                        "path": "../../escape.webp",
                        "file_name": "escape.webp",
                        "caption": "越权图",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    sticker_map = media.load_sticker_map(
        assets_dir=tmp_path / "empty_v1_assets",
        data_dir=tmp_path / "empty_v1_data",
        packs_dirs=[packs_root],
    )
    assert sticker_map.get("测试全绿通过") == ok_img.resolve()
    assert sticker_map.get("all-checks-pass") == ok_img.resolve()
    assert "越权图" not in sticker_map

    rewritten = media.rewrite_markdown_media(
        "完成啦！\n[表情: 测试全绿通过]",
        allowed_roots=[packs_root],
        sticker_map=sticker_map,
    )
    assert f"![agy-meme · 测试全绿通过](/api/media?path={quote(str(ok_img.resolve()), safe='')})" in rewritten

    monkeypatch.setattr(media, "get_allowed_media_roots", lambda: [packs_root.resolve()])
    assert client.post("/api/auth/setup", json={"passphrase": "StrongPassword123"}).status_code == 200
    r = client.get("/api/media", params={"path": str(ok_img.resolve())})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/webp")
    assert r.content == webp_bytes


def test_encoded_markdown_and_transcript_media(client, tmp_path, monkeypatch):
    import base64
    import json
    from app.agy import local_sync

    ws = tmp_path / "工作 空间"
    ws.mkdir()
    _setup_auth_and_workspace(client, ws)
    img = ws / "截图.png"
    img.write_bytes(PNG_1X1)
    url = media.build_media_url(img.resolve())
    encoded = quote(str(img), safe="")
    for target in [img.name, img.as_uri(), str(img), encoded, url, str(img)[:1].lower() + str(img)[1:]]:
        for prefix in ["", "!"]:
            md = media.rewrite_markdown_media(f"{prefix}[截图]({target})", [ws], {})
            assert md == f"![截图]({url})"
    assert client.get(url).content == PNG_1X1
    monkeypatch.setattr(media, "PROJECT_ROOT", tmp_path)
    scratch = tmp_path / "config" / "scratch"
    scratch.mkdir(parents=True)
    shot = scratch / "预览.png"
    shot.write_bytes(PNG_1X1)
    assert client.get(media.build_media_url(shot)).content == PNG_1X1
    hidden = tmp_path / "config" / "hidden.png"
    hidden.write_bytes(PNG_1X1)
    assert client.get(media.build_media_url(hidden)).status_code == 403
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(map(json.dumps, [
        dict(type="USER_INPUT", content="图", media=[str(img)]),
        dict(type="PLANNER_RESPONSE", content="检查中"),
        dict(type="GENERIC", media=[dict(mime_type="image/png", data=base64.b64encode(PNG_1X1).decode())]),
        dict(type="PLANNER_RESPONSE", content="完成"),
    ])), encoding="utf8")
    user, reply = local_sync.parse_transcript_messages(path)
    assert user.media[0]["url"] == url
    assert reply.timeline[-2] == {"type": "media", "items": reply.media}
    item = reply.media[0]
    assert item["kind"] == "image" and item["mime"] == "image/png"
    assert client.get(item["url"]).content == PNG_1X1
    for ext, mime in [("jpg", "image/jpeg"), ("gif", "image/gif"), ("svg", "image/svg+xml")]:
        file = ws / f"图.{ext}"
        file.write_bytes(b"test")
        response = client.get(media.build_media_url(file))
        assert response.headers["content-type"].startswith(mime)
        assert response.headers["cache-control"] == "private, max-age=3600"

