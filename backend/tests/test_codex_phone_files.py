"""Focused multipart send and history test without connecting to a user's desktop."""
import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

from app.codex import phone_files
from app.codex.service import State


def test_mobile_document_and_active_turn(client, isolated_env):
    service = client.app.state.codex
    tid, turn = str(uuid4()), str(uuid4())
    target = "/api/codex/threads/" + tid + "/send-files"
    auth = client.post("/api/auth/setup", json={"passphrase": uuid4().hex}).json()
    client.headers["X-CSRF-Token"] = auth["csrf_token"]
    service.catalog.raw_thread = AsyncMock(return_value={"id": tid})
    service.catalog.refresh = AsyncMock()
    service.catalog.threads[tid] = {"id": tid}
    service.states[tid] = State(owned=True, active=turn)
    service.rpc.call = AsyncMock(return_value={})
    sample = "日期,金额\n周一,12".encode()

    def upload(name, expected=turn):
        msg = {"text": "检查表格", "mode": "steer", "request_id": str(uuid4()),
               "expected_turn_id": expected, "files": [{"name": name, "size": len(sample)}]}
        return client.post(target, files=[
            ("message", ("message.json", json.dumps(msg).encode(), "application/json")),
            ("file", ("attachment", sample, "application/octet-stream")),
        ])

    assert upload("../bad.csv").status_code == 422
    assert upload("表 (1).csv", str(uuid4())).status_code == 409
    assert not list((isolated_env / "agents" / "phone-files").glob("*"))
    assert upload("表 (1).csv").status_code == 200
    method, params = service.rpc.call.await_args.args
    assert method == "turn/steer" and params["expectedTurnId"] == turn
    text = params["input"][0]["text"]
    record = json.loads(text.splitlines()[-1])[0]
    assert Path(record["path"]).read_bytes() == sample
    item = {"text": text}
    phone_files.present(tid, item)
    assert item["text"] == "检查表格" and item["attachments"][0]["name"] == "表 (1).csv"
    assert "path" not in item["attachments"][0]
    phone_files.remove(tid, params["clientUserMessageId"])
    assert not Path(record["path"]).exists()
