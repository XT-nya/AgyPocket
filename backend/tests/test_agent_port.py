"""Real SQLite, standalone Python SDK and authenticated gateway on isolated profiles."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.agents import admin, port, registry
from app.agents.port import PortError

CAPS = list(port.CAPS)


@pytest.fixture
def link(isolated_env):
    key = registry.save("", "回声 Echo", CAPS)
    return registry.link(key)


def ask(p, op, **params):
    return p.request(dict(v=1, op=op, **params))


def active(p, **extra):
    ask(p, "hello", capabilities=CAPS)
    ask(p, "session", thread="one", title="A", project="项目", status="running", turn="A", **extra)


def test_link_credentials_and_registration(link):
    info = link.info()
    assert not info["online"] and info["capabilities"] == []
    assert registry.listing() == [info]
    assert "sqlite3" not in json.dumps(info)
    for name in ("", "..", "Codex", "回声 echo", "../B", "A\nB", "x" * 49):
        with pytest.raises(PortError):
            registry.save("", name, [])
    for bad in ("codex", "../other", "abcd", None, "f" * 33):
        with pytest.raises(PortError):
            registry.link(bad)
    with pytest.raises(PortError):
        link.request({"v": True, "op": "hello"})
    with pytest.raises(PortError):
        ask(link, "poll")
    with pytest.raises(PortError):
        ask(link, "hello", capabilities=["shell"])
    assert ask(link, "hello", capabilities=["steer", "steer"])["capabilities"] == ["steer"]
    with pytest.raises(PortError):
        ask(link, "session", thread="A", title="A", status="running")
    with pytest.raises(PortError):
        link.send("one", "", "send", "oops", uuid4())


def test_ack_replay_stale_and_rename(link):
    active(link)
    first = link.send("one", "A", "steer", "a\nb", uuid4())
    assert link.send("one", "A", "steer", "a\nb", first) == first
    for args in (("one", "A", "steer", "other", first), ("one", "B", "steer", "b", uuid4()),
                 ("one", "A", "send", "b", uuid4()), ("other", "A", "steer", "b", uuid4())):
        with pytest.raises(PortError):
            link.send(*args)
    assert ask(link, "poll", thread="other")["command"] is None
    assert ask(link, "poll")["command"] == dict(action="steer", id=first, thread="one", text="a\nb", turn="A")
    assert ask(link, "poll")["command"] is None
    with pytest.raises(PortError):
        link.recall("one", first)
    with pytest.raises(PortError):
        link.send("one", "A", "steer", "b", uuid4())
    with pytest.raises(PortError):
        ask(link, "ack", id=first, accepted=1)
    for _ in range(2):
        assert ask(link, "ack", id=first, accepted=True)["state"] == "passed"
    with pytest.raises(PortError):
        ask(link, "ack", id=first, accepted=False)
    link.send("one", "A", "steer", "b", uuid4())
    ask(link, "session", thread="one", title="A", status="running", turn="B")
    assert ask(link, "poll")["command"] is None
    assert link.view()["items"][-1]["state"] == "expired"
    key = link.info()["id"]
    registry.save(key, "重命名", CAPS)
    assert link.info()["online"]
    assert link.info()["name"] == "重命名"
    link.send("one", "B", "interrupt", "unused", uuid4())
    stop = ask(link, "poll")["command"]
    assert stop["text"] == ""
    assert ask(link, "ack", id=stop["id"], accepted=False)["state"] == "rejected"


def test_disable_change_grants_and_capability_drop(link):
    active(link)
    link.send("one", "A", "steer", "private", uuid4())
    ask(link, "hello", capabilities=["send"])
    assert ask(link, "poll")["command"] is None
    assert link.view()["items"][0]["text"] == ""
    active(link)
    link.send("one", "A", "steer", "private", uuid4())
    registry.save(link.info()["id"], "test", ["send"])
    assert not link.info()["online"]
    assert ask(link, "hello", capabilities=CAPS)["capabilities"] == ["send"]
    assert ask(link, "poll")["command"] is None
    ask(link, "session", thread="one", title="A", status="idle")
    link.send("one", "", "send", "private", uuid4())
    link.enable(False)
    assert not registry.listing()
    assert len(registry.listing(include_disabled=True)) == 1
    with pytest.raises(PortError):
        ask(link, "hello", capabilities=CAPS)
    link.enable(True)
    assert link.info()["capabilities"] == []
    ask(link, "hello", capabilities=CAPS)
    assert not ask(link, "poll")["command"]
    with pytest.raises(PortError):
        link.send("one", "", "send", "stale", uuid4())
    assert all(not m["text"] for m in link.view()["items"])


def test_message_upsert_isolation_and_error(link):
    active(link)
    for text in ["first", "完整答复"]:
        ask(link, "message", thread="one", id="a", role="assistant", text=text)
    for role in ["system", "user"]:
        with pytest.raises(PortError):
            ask(link, "message", thread="one", id="a", role=role, text="new")
    assert [m["text"] for m in link.view("one")["items"]] == ["完整答复"]
    ask(link, "session", thread="two", title="B", status="idle")
    assert not link.view("two")["items"]
    link.send("two", "", "send", "x", uuid4())
    ask(link, "session", thread="two", title="B", status="error")
    assert not ask(link, "poll")["command"]
    with pytest.raises(PortError):
        link.send("two", "", "send", "x", uuid4())


def test_expiration_offline_and_sweep(link, monkeypatch):
    active(link)
    link.send("one", "A", "steer", "a", uuid4())
    ask(link, "poll")
    link.send("one", "A", "interrupt", "", uuid4())
    ask(link, "message", thread="one", id="k", text="content")
    clock = port.now()
    monkeypatch.setattr(port, "now", lambda: clock + 91)
    assert not link.info()["online"]
    with pytest.raises(PortError):
        ask(link, "poll")
    ask(link, "hello", capabilities=CAPS)
    assert ask(link, "poll")["command"] is None
    assert [x["state"] for x in link.view()["items"] if x["action"] != "message"] == ["uncertain", "expired"]
    monkeypatch.setattr(port, "now", lambda: clock + 86401)
    registry.prune()
    with link.db() as db:
        assert not db.execute("SELECT * FROM inbox").fetchall()
        assert not db.execute("SELECT * FROM messages").fetchall()


def test_desktop_private_enrollment(isolated_env, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(isolated_env / "fake_home"))
    data = asyncio.run(admin.run(dict(op="agents_save", id="", name="test", allowed=["steer"])))
    prompt = data["agent_prompt"]
    assert "PROTOCOL.md" in prompt and "port.py" in prompt
    assert data["agent_id"] + ".sqlite3" in prompt
    assert "steer（运行中追加）" in prompt and "send（空闲发送）" not in prompt
    assert "http://" not in prompt and "https://" not in prompt
    with pytest.raises(PortError):
        asyncio.run(admin.run(dict(op="agents_codex", enable=True, reviewed=False)))
    assert not (isolated_env / "fake_home" / "hooks.json").exists()


def test_standalone_json_cli(link):
    def cli(blob):
        return subprocess.run([sys.executable, "-I", "-S", "-X", "utf8", str(Path(port.__file__)), str(link.path)],
                              input=blob, capture_output=True, timeout=8)
    out = cli(b'{"v":1,"op":"hello","capabilities":[]}')
    assert out.returncode == 0 and json.loads(out.stdout)["ok"]
    bad = cli(b'{"bad":')
    assert bad.returncode and not json.loads(bad.stdout)["ok"]
    assert not bad.stderr and str(link.path).encode() not in bad.stdout


def test_phone_permissions_and_recall(client, link):
    active(link)
    info = link.info()
    base = "/api/agents"
    target = base + "/" + info["id"]
    route = target + "/commands"
    data = dict(request_id=str(uuid4()), thread="one", turn="A", action="steer", text="hello")
    csrf = {"X-CSRF-Token": client.post("/api/auth/setup", json={"passphrase": uuid4().hex}).json()["csrf_token"]}
    anon = TestClient(client.app)
    assert anon.get(base).status_code == anon.get(target).status_code == 401
    assert anon.post(route, json=data).status_code == 401
    assert client.post(route, json=data).status_code == 403
    assert client.get(base).json()["agents"] == [info]
    assert "no-store" in client.get(target).headers["cache-control"]
    assert client.post(route, json={**data, "op": "agents_enable"}, headers=csrf).status_code == 422
    assert client.post(route, json={**data, "turn": "another"}, headers=csrf).status_code == 409
    assert client.post(route, json=data, headers=csrf).status_code == 200
    assert client.get(target).json()["items"][0]["text"] == "hello"
    assert client.get(base + "/codex").status_code == 404
    assert client.post(base, headers=csrf, json={"op": "agents_save"}).status_code in (404, 405)
    url = route + "/" + data["request_id"] + "?thread=one"
    assert client.delete(url).status_code == 403
    assert client.delete(url, headers=csrf).status_code == 200
    assert ask(link, "poll")["command"] is None
    assert client.get(target).json()["items"][0]["text"] == ""
    link.enable(False)
    assert client.get(target).status_code == 404
    assert not client.get(base).json()["agents"]
