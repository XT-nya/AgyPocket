import re
import secrets
from pathlib import Path

import pytest
from PIL import Image

from app.agy import media as agy
from app.codex.media import MediaRegistry
from app.config import load_settings, save_settings


@pytest.fixture()
def space(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGYPOCKET_DATA_DIR", str(tmp_path / "isolated"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    workspace = tmp_path / "项目 A"
    workspace.mkdir()
    return {"id": "one", "cwd": str(workspace)}


def _png(path: Path) -> Path:
    path.parent.mkdir(exist_ok=True, parents=True)
    Image.new("RGB", (3, 3)).save(path, format="PNG")
    return path


def _handle(registry, thread, target):
    [item] = registry.rewrite(thread, [{"role": "assistant", "text": f"![图]({target})"}])
    return re.fullmatch(r"!\[图\]\(/api/media\?path=(codex-image-[-_a-zA-Z0-9]{32})\)", item["text"])[1]


def test_thread_specific_stable_opaque_handles(space, tmp_path):
    registry = MediaRegistry()
    local = _png(Path(space["cwd"]) / "子目录" / "截图 2.png")
    attachment = _png(tmp_path / ".codex" / "attachments" / "图.png")
    a = _handle(registry, space, local.as_uri())
    assert registry.resolve(a) == local
    assert _handle(registry, space, "子目录/截图%202.png") == a
    assert _handle(registry, space, f"<{local}>") == a
    assert _handle(registry, {**space, "id": "two"}, local) != a
    assert registry.resolve(_handle(registry, space, attachment)) == attachment
    with pytest.raises(PermissionError):
        registry.resolve(str(local))
    with pytest.raises(PermissionError):
        MediaRegistry().resolve(a)


def test_only_assistant_markdown_images_are_granted(space):
    registry = MediaRegistry()
    image = _png(Path(space["cwd"]) / "example.png")
    link = f"![例]({image})"
    items = [
        {"role": "user", "text": link},
        {"role": "tool", "text": link},
        {"role": "assistant", "text": f"代码示例 `{link}`\n~~~\n{link}\n~~~"},
        {"role": "assistant", "text": "![x](https://example.org/a.png)"},
        {"role": "assistant", "text": link},
    ]
    output = registry.rewrite(space, items)
    assert output[:-1] == items[:-1]
    assert output[-1]["text"].startswith("![例](/api/media?path=codex-image-")
    assert items[-1]["text"] == link


def test_deny_out_of_scope_and_private_files(space, tmp_path):
    workspace = Path(space["cwd"])
    files = [
        _png(workspace / name)
        for name in ("pair_qr.png", ".env.png", ".gemini/image.png", ".git/a.png", ".codex/image.png",
                     ".venv/a.png", "key.pem", "active.svg", "x.html", "data.sqlite", ".ssh/p.png")
    ]
    files.append(_png(tmp_path / "other" / "outside.png"))
    files.append(_png(tmp_path / ".codex" / "private.png"))
    fake = workspace / "fake.png"
    fake.write_text("not an image")
    files.extend([fake, "../other/outside.png", "file://untrusted/share/image.png",
                  r"\\untrusted\share\image.png", "//untrusted/share/file.png", "secret.txt:img.png"])
    records = [{"role": "assistant", "text": f"![图]({path})"} for path in files]
    assert MediaRegistry().rewrite(space, records) == records


def test_recheck_size_identity_denylist_and_lru(space, monkeypatch):
    registry = MediaRegistry(capacity=2)
    workspace = Path(space["cwd"])
    a, b, c = [_png(workspace / f"{k}.png") for k in "abc"]
    first = _handle(registry, space, a)
    second = _handle(registry, space, b)
    assert _handle(registry, space, a) == first
    third = _handle(registry, space, c)
    with pytest.raises(PermissionError):
        registry.resolve(second)
    a.write_bytes(a.read_bytes() + b"\x00")
    with pytest.raises(PermissionError):
        registry.resolve(first)
    assert registry.resolve(third) == c
    with monkeypatch.context() as patch:
        patch.setattr(agy, "MAX_MEDIA_BYTES", 1)
        with pytest.raises(PermissionError):
            registry.resolve(third)
    with monkeypatch.context() as patch:
        patch.setattr(agy, "is_denied_sensitive_path", lambda path: True)
        with pytest.raises(PermissionError):
            registry.resolve(third)
    c.unlink()
    with pytest.raises(PermissionError):
        registry.resolve(third)


def test_hard_link_does_not_grant_access(space, tmp_path):
    local = Path(space["cwd"]) / "image.png"
    local.hardlink_to(_png(tmp_path / "pair_qr.png"))
    records = [{"role": "assistant", "text": "![图](image.png)"}]
    assert MediaRegistry().rewrite(space, records) == records


def test_codex_media_needs_login_and_grant_and_does_not_expand_agy(client, space, monkeypatch):
    monkeypatch.setattr(agy, "get_allowed_media_roots", lambda: [])
    image = _png(Path(space["cwd"]) / "image.png")
    handle = _handle(client.app.state.codex.media, space, image)
    url = f"/api/media?path={handle}"
    assert client.get(url).status_code == 401
    assert client.post("/api/auth/setup", json={"passphrase": secrets.token_urlsafe(16)}).status_code == 200
    assert client.get("/api/media", params={"path": str(image)}).status_code == 403
    assert client.get(url + "invalid").status_code == 403
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert "no-store" in response.headers["cache-control"]
    assert response.content == image.read_bytes()
    save_settings(load_settings().model_copy(update={"codex_enabled": False}))
    assert client.get(url).status_code == 403
