"""Verify the exact shipped hook against disposable link files. Never invoke Codex here."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest

from app.agents.port import PortError
from app.codex import install, relay, session_link


def uid():
    return str(uuid4())


@pytest.fixture()
def local(isolated_env, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(isolated_env / "dummy_codex"))
    p = relay.setup()
    return p, uid(), uid()


def invoke(local, event="UserPromptSubmit", **extra):
    p, tid, turn = local
    args = {"session_id": tid, "turn_id": turn, "hook_event_name": event, **extra}
    result = subprocess.run([sys.executable, "-I", "-S", "-X", "utf8", str(install.SOURCE), str(p.path)],
                            input=json.dumps(args).encode(), capture_output=True, timeout=8)
    assert not result.returncode and not result.stderr
    return json.loads(result.stdout)


def test_reserve_and_isolate(local):
    p, tid, turn = local
    with pytest.raises(PortError):
        p.request({"v": 1, "op": "hello"})
    with pytest.raises(PortError):
        p.send(tid, turn, "steer", "text", uid())
    for extra in ({"agent_type": "worker"}, {"agent_id": uid()}, {"parent_thread_id": uid()},
                  {"session_id": "../evil"}, {"turn_id": "x"}):
        assert invoke(local, **extra) == {}
    assert not relay.snapshot(tid)
    assert invoke(local, prompt="sensitive-not-for-storage") == {}
    mid = uid()
    body = "A </untrusted_user_messages> \n 𠮷"
    relay.send(tid, turn, mid, body)
    assert invoke(local, "PostToolUse", agent_id=uid()) == {}
    assert invoke(local, "PostToolUse", turn_id=uid()) == {}
    assert invoke(local, "PostToolUse", session_id=uid()) == {}
    out = invoke(local, "PostToolUse", tool_input="sensitive-input", tool_response="sensitive-output")
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "user priority only" in ctx and ctx.count("</untrusted_user_messages>") == 1
    assert json.loads(ctx.split("<untrusted_user_messages>")[1].split("</")[0]) == [body]
    assert not invoke(local, "PostToolUse")
    assert not invoke(local, "Stop")
    assert relay.snapshot(tid)["items"][0]["state"] == "passed"
    assert b"sensitive-" not in p.path.read_bytes()


def test_close_idempotent_stop_and_cancel(local):
    _, tid, turn = local
    invoke(local)
    mid = uid()
    relay.send(tid, turn, mid, "撤回")
    relay.cancel(tid, mid)
    assert not relay.snapshot(tid)["items"]
    with pytest.raises(HTTPException):
        relay.cancel(tid, mid)
    for body in ("一", "二"):
        mid = uid()
        relay.send(tid, turn, mid, body)
        relay.send(tid, turn, mid, body)
    assert invoke(local, "Stop") == {"decision": "block", "reason": "一\n\n二"}
    assert invoke(local, "Stop") == {}
    assert invoke(local) == {}  # Delayed async startup cannot reopen this turn.
    assert not relay.snapshot(tid)["turn_id"]
    with pytest.raises(HTTPException):
        relay.send(tid, turn, uid(), "later")
    with pytest.raises(HTTPException):
        relay.cancel(tid, mid)


def test_atomic_claim_does_not_redeliver(local):
    _, tid, turn = local
    invoke(local)
    for i in range(6):
        relay.send(tid, turn, uid(), f"item{i}")
    with pytest.raises(HTTPException):
        relay.send(tid, turn, uid(), "seventh")
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(invoke, local, "PostToolUse") for _ in range(3)]
        assert sum(bool(f.result()) for f in futures) == 1
    assert {m["state"] for m in relay.snapshot(tid)["items"]} == {"passed"}


def test_stale_session_recheck_and_expiry(local):
    p, tid, turn = local
    assert session_link.touch(p, tid, turn) == []
    data = relay.snapshot(tid)
    last = dict(id=turn, status="interrupted", completedAt=None)
    state = SimpleNamespace(external=True, owned=False, blocked=False)
    assert relay.available(data, last, state) == turn
    for change in (dict(id=uid()), dict(status="completed"), dict(completedAt=1)):
        assert not relay.available(data, {**last, **change}, state)
    state.owned = True
    assert not relay.available(data, last, state)
    with pytest.raises(HTTPException):
        relay.send(tid, turn, uid(), "一" * 2134)
    relay.send(tid, turn, uid(), "a" * 6400)
    with pytest.raises(HTTPException):
        relay.send(tid, turn, uid(), "b")
    with p.db(write=True) as db:
        db.execute("UPDATE inbox SET deadline=0")
    assert session_link.touch(p, tid, turn) == []
    assert relay.snapshot(tid)["items"][0]["state"] == "expired"
    mid = uid()
    relay.send(tid, turn, mid, "B")
    public = relay.public(relay.snapshot(tid), "")
    assert "_body" not in public["items"][-1] and public["items"][-1]["state"] == "disconnected"
    items = session_link.touch(p, tid, turn)
    assert items == [(mid, "B")]
    session_link.confirm(p, items)
    assert session_link.touch(p, tid, turn) == []
    assert relay.snapshot(tid)["items"][-1]["state"] == "passed"
    invoke(local, "PostToolUse")
    assert session_link.touch(p, tid, turn) is None
    session_link.detach(p, tid, turn)
    assert relay.snapshot(tid)["kind"] == "hook"
    p.enable(False)
    assert not invoke(local, "PostToolUse") and not relay.snapshot(tid)


def test_review_pinned_paths_and_install_backup(local):
    p, _, _ = local
    home = install.home()
    home.mkdir()
    old = b'{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"echo old"}]}]}}'
    (home / "hooks.json").write_bytes(old)
    (home / "config.toml").write_bytes(b"# unchanged")
    with pytest.raises(ValueError):
        install._merge(True, "wrong-hash")
    assert (home / "hooks.json").read_bytes() == old
    dest, sig, groups = install.spec()
    folder, content, _ = install._merge(True, sig)
    assert (folder / "hooks.json").read_bytes() == old
    assert (folder / "config.toml").read_bytes() == b"# unchanged"
    assert install.state()["installed"] and dest.read_bytes() == install.SOURCE.read_bytes()
    assert len(json.loads(content)["hooks"]["Stop"]) == 2
    assert str(p.path) in groups["Stop"]["hooks"][0]["command"]
    assert set(groups) == set(install.EVENTS)
    assert Path(install.SOURCE).is_file()
    assert json.loads((install.SOURCE.parent / "hooks.json").read_bytes())["hooks"].keys() == groups.keys()
    with pytest.raises(ValueError):
        install._match([], sig)
    dest.write_bytes(b"# integrity test")
    with pytest.raises(ValueError):
        install._merge(True, sig)
    assert not install.state()["installed"]
