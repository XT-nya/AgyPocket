"""Catalog tests use only synthetic RPC replies and a temporary Windows/Unix home."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.codex.catalog import Catalog, local_path, visible
from app.codex.transport import TransportError


def thread(tid, cwd="", **extra):
    return {"id": tid, "source": "vscode", "originator": "Codex Desktop",
            "cwd": str(cwd), "status": {"type": "notLoaded"}, **extra}


def project(pid, *roots):
    return {"id": pid, "name": "相同名称", "roots": [{"path": str(p)} for p in roots]}


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    rpc = AsyncMock()
    rpc.experimental = True
    rpc.pages = {("project/list", None): {"data": []}, ("thread/list", None): {"data": []}}

    def respond(method, params):
        value = rpc.pages[method, params.get("cursor")]
        if isinstance(value, Exception):
            raise value
        return value

    rpc.call.side_effect = respond
    return Catalog(rpc)


def test_native_project_id_beats_cwd_and_duplicate_names_do_not_merge(catalog, tmp_path):
    a, b, shared = (tmp_path / name for name in ("a", "b", "shared"))
    catalog.rpc.pages["project/list", None] = {
        "data": [project("first", a, shared)], "nextCursor": "projects-next",
    }
    catalog.rpc.pages["project/list", "projects-next"] = {
        "data": [project("second", b, shared, b / "secondary")],
    }
    asyncio.run(catalog.refresh())
    assert catalog.native == {"first", "second"}
    assert catalog.project(thread("t", b, projectId="first")) == ("first", "相同名称")
    assert catalog.project(thread("s", b / "secondary")) == ("second", "相同名称")
    assert catalog.project(thread("a", a)) == ("first", "相同名称")
    assert catalog.project(thread("ambiguous", shared)) == ("", "无项目")
    assert catalog.projects["second"]["cwd"] == str(b)


def test_cwd_fallback_is_stable_and_separates_equal_basenames(catalog, tmp_path):
    a = tmp_path / "a" / "repo"
    b = tmp_path / "b" / "repo"
    first = catalog.project(thread("1", a))
    assert first[0].startswith("cwd-") and first[1] == "repo"
    assert catalog.project(thread("2", a / "src" / "..")) == first
    assert catalog.project(thread("3", b))[0] != first[0]
    if os.name == "nt":
        assert catalog.project(thread("4", "\\\\?\\" + str(a).upper())) == first
    assert catalog.projects[first[0]]["cwd"] == str(a)
    assert not catalog.native


def test_standalone_and_untrusted_paths_do_not_create_projects(catalog, tmp_path):
    root = tmp_path / "Documents" / "Codex"
    for cwd in ("", tmp_path, root, root / "pocket-test", "relative", "//server/share",
                r"\\server\share", r"\\?\UNC\server\share"):
        assert catalog.project(thread("t", cwd)) == ("", "无项目")
    assert catalog.projects == {}
    assert local_path("//server/share") == ""
    assert catalog.project(thread("t", root.with_name("CodexSamples")))[0].startswith("cwd-")


@pytest.mark.parametrize("overrides", [
    {"parentThreadId": "parent"}, {"attachedToThreadId": "parent"}, {"ephemeral": True},
    {"originator": "other-client"}, {"source": "cli", "originator": None},
    {"source": "exec"}, {"source": {"subAgent": "review"}}, {"source": {"custom": "other"}},
])
def test_excludes_children_ephemeral_and_unrelated_sources(overrides):
    assert not visible(thread("hidden", **overrides))


def test_thread_pages_keep_visible_desktop_and_phone_metadata_only(catalog, tmp_path):
    desktop = thread("a", tmp_path / "repo", name="", preview="  标题 \n  的内容  ",
                     reasoningEffort="persistent", model="m", updatedAt=42, path="private", turns=["private"])
    phone = thread("b", source="appServer", originator="AgyPocket")
    catalog.rpc.pages["thread/list", None] = {
        "data": [desktop, thread("child", parentThreadId="a")], "nextCursor": "older",
    }
    catalog.rpc.pages["thread/list", "older"] = {
        "data": [phone, thread("other", originator="another-client")],
    }
    asyncio.run(catalog.refresh())
    assert list(catalog.threads) == ["a", "b"]
    assert "private" not in str(catalog.threads)
    row = catalog.summary(catalog.threads["a"], "running", 8)
    assert row["title"] == "标题 的内容" and row["effort"] == "persistent"
    assert row["status"] == "running" and row["sync_seq"] == 8 and row["updated_at"] == 42
    requests = [args[1] for args, _ in catalog.rpc.call.call_args_list if args[0] == "thread/list"]
    assert [p["cursor"] for p in requests] == [None, "older"]
    assert all(p["currentAccountOnly"] and p["useStateDbOnly"] and not p["archived"] for p in requests)


def test_read_rechecks_thread_identity_and_source_and_rejects_unknown_ids(catalog):
    catalog.rpc.pages["thread/list", None] = {"data": [thread("a")]}
    with pytest.raises(HTTPException) as error:
        asyncio.run(catalog.raw_thread("missing"))
    assert error.value.status_code == 404
    assert not any(args[0] == "thread/read" for args, _ in catalog.rpc.call.call_args_list)
    for reply in (thread("b"), thread("a", attachedToThreadId="parent")):
        catalog.rpc.pages["thread/read", None] = {"thread": reply}
        with pytest.raises(HTTPException) as error:
            asyncio.run(catalog.raw_thread("a"))
        assert error.value.status_code == 404
    catalog.rpc.pages["thread/read", None] = {"thread": thread("a")}
    assert asyncio.run(catalog.raw_thread("a"))["id"] == "a"


def test_repeated_cursor_fails_and_preserves_cached_catalog(catalog):
    catalog.rpc.pages["thread/list", None] = {"data": [thread("before")]}
    asyncio.run(catalog.refresh())
    catalog.rpc.pages["thread/list", None] = {"data": [], "nextCursor": "repeat"}
    catalog.rpc.pages["thread/list", "repeat"] = {"data": [], "nextCursor": "repeat"}
    catalog.invalidate()
    with pytest.raises(TransportError):
        asyncio.run(catalog.refresh())
    assert list(catalog.threads) == ["before"]


def test_mobile_draft_survives_refresh_until_indexed_then_follows_desktop(catalog):
    draft = thread("new", source="appServer", originator="agypocket")
    catalog.remember(draft)
    catalog.drafts["new"] = catalog.threads["new"]
    asyncio.run(catalog.refresh())
    assert "new" in catalog.threads

    catalog.rpc.pages["thread/list", None] = {"data": [{**draft, "name": "indexed"}]}
    catalog.invalidate()
    asyncio.run(catalog.refresh())
    assert catalog.threads["new"]["name"] == "indexed"
    assert "new" not in catalog.drafts

    catalog.rpc.pages["thread/list", None] = {"data": []}
    catalog.invalidate()
    asyncio.run(catalog.refresh())
    assert "new" not in catalog.threads


def test_optional_project_api_falls_back_only_for_unsupported_method(catalog, tmp_path):
    catalog.rpc.pages["project/list", None] = TransportError("unsupported", -32601)
    catalog.rpc.pages["thread/list", None] = {"data": [thread("t", tmp_path / "repo")]}
    asyncio.run(catalog.refresh())
    assert catalog.project(catalog.threads["t"])[0].startswith("cwd-")
    catalog.invalidate()
    catalog.rpc.pages["project/list", None] = TransportError("disconnected", "disconnected")
    with pytest.raises(TransportError):
        asyncio.run(catalog.refresh())


def test_validate_model_specific_open_ended_efforts_and_cache(catalog):
    def model(slug, effort):
        return {"id": "entry-" + slug, "model": slug, "defaultReasoningEffort": effort,
                "supportedReasoningEfforts": [{"reasoningEffort": effort}]}

    catalog.rpc.pages["model/list", None] = {"data": [model("a", "minimal")], "nextCursor": "next"}
    catalog.rpc.pages["model/list", "next"] = {"data": [model("b", "persistent")]}
    asyncio.run(catalog.refresh(models=True))
    asyncio.run(catalog.refresh(models=True))
    assert sum(args[0] == "model/list" for args, _ in catalog.rpc.call.call_args_list) == 2
    catalog.validate("")
    catalog.validate("a")
    catalog.validate("b", "persistent")
    for slug, effort in (("a", "persistent"), ("b", "minimal"), ("entry-b", ""), ("", "minimal")):
        with pytest.raises(HTTPException) as error:
            catalog.validate(slug, effort)
        assert error.value.status_code == 422
