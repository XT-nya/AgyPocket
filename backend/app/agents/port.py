"""AgyPocket agent port v1.

Standalone standard-library SDK. Invoke with a single JSON request on stdin or
import Port in a local adapter. Only the desktop gateway can create a link.
Never execute a message as code. An adapter calls its own supported Agent API.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import UUID

VERSION = 1
CAPS = ("send", "steer", "interrupt")
MAX_TEXT = 32_000
KEEP = 24 * 3600
STALE = 45

SCHEMA = """
CREATE TABLE link (id TEXT PRIMARY KEY, version INTEGER, name TEXT, enabled INTEGER,
                   allowed TEXT, supported TEXT, seen INTEGER);
CREATE TABLE live (thread TEXT, turn TEXT, kind TEXT, seen INTEGER, open INTEGER,
                   PRIMARY KEY(thread,turn));
CREATE TABLE sessions (thread TEXT PRIMARY KEY, title TEXT, project TEXT, turn TEXT, status TEXT, updated INTEGER);
CREATE TABLE inbox (mid TEXT PRIMARY KEY, thread TEXT, turn TEXT, action TEXT, body TEXT, state TEXT,
                    created INTEGER, changed INTEGER, deadline INTEGER, via TEXT);
CREATE INDEX inbox_thread ON inbox(thread,turn,state);
CREATE TABLE messages (thread TEXT, mid TEXT, role TEXT, body TEXT, stamp INTEGER, PRIMARY KEY(thread,mid));
"""


class PortError(ValueError):
    pass


def checked(value, limit=128, *, empty=False, multiline=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise PortError("invalid field length")
    if not multiline and any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PortError("invalid characters")
    if "\x00" in value:
        raise PortError("invalid characters")
    return value


def capabilities(values):
    if not isinstance(values, list) or any(c not in CAPS for c in values):
        raise PortError("unsupported capability")
    return [c for c in CAPS if c in values]


def now():
    return int(time.time())


def clean(db):
    stamp = now()
    db.execute("DELETE FROM live WHERE seen<?", (stamp - KEEP,))
    db.execute("UPDATE inbox SET state='expired',changed=? WHERE state='pending' AND deadline<=?", (stamp, stamp))
    db.execute("DELETE FROM inbox WHERE created<?", (stamp - KEEP,))
    db.execute("DELETE FROM messages WHERE stamp<?", (stamp - KEEP,))


class Port:
    def __init__(self, path):
        self.path = Path(path)

    @classmethod
    def create(cls, path, ident, name, allowed):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.is_symlink():
            raise PortError("invalid data folder")
        allowed = capabilities(allowed)
        name = checked(name, 48)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        port = cls(path)
        with port.db(write=True, setup=True) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO link VALUES(?,?,?,?,?,?,0)", (ident, VERSION, name, 1, json.dumps(allowed), "[]"))
        return port

    @contextmanager
    def db(self, *, write=False, setup=False, allow_disabled=False):
        if not self.path.is_absolute() or self.path.is_symlink() or not self.path.is_file():
            raise PortError("local link not found")
        mode = "rw" if write else "ro"
        db = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, timeout=.65, uri=True)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE")
            if not setup:
                row = db.execute("SELECT * FROM link").fetchone()
                if (not row or row["version"] != VERSION or row["id"] != self.path.stem
                        or (not row["enabled"] and not allow_disabled)):
                    raise PortError("link is disabled or incompatible")
            yield db
            if write:
                db.commit()
        finally:
            db.close()

    def info(self):
        with self.db(allow_disabled=True) as db:
            row = db.execute("SELECT * FROM link").fetchone()
            allowed = capabilities(json.loads(row["allowed"]))
            supported = capabilities(json.loads(row["supported"]))
            return dict(id=row["id"], name=row["name"], version=VERSION, enabled=bool(row["enabled"]),
                        online=bool(row["enabled"] and row["seen"] and 0 <= now() - row["seen"] <= STALE),
                        allowed=allowed, capabilities=[c for c in allowed if c in supported])

    def enable(self, value):
        with self.db(write=True, allow_disabled=True) as db:
            db.execute("UPDATE link SET enabled=?,seen=0,supported='[]'", (int(value),))
            db.execute("UPDATE sessions SET updated=0")
            if not value:
                db.execute("UPDATE inbox SET state='cancelled',body='',changed=? WHERE state='pending'", (now(),))
                db.execute("DELETE FROM live")
            clean(db)

    def edit(self, name, grants):
        grants = capabilities(grants)
        with self.db(write=True, allow_disabled=True) as db:
            old = json.loads(db.execute("SELECT allowed FROM link").fetchone()[0])
            db.execute("UPDATE link SET name=?, allowed=?", (checked(name, 48), json.dumps(grants)))
            if grants != old:
                db.execute("UPDATE link SET seen=0, supported='[]'")
                db.execute("UPDATE inbox SET state='cancelled',body='',changed=? WHERE state='pending'", (now(),))
            clean(db)

    def recall(self, thread, mid):
        with self.db(write=True) as db:
            clean(db)
            n = db.execute("UPDATE inbox SET state='cancelled',body='',changed=? "
                           "WHERE thread=? AND mid=? AND state='pending'", (now(), thread, mid)).rowcount
            if not n:
                raise PortError("already claimed")

    def request(self, data):
        if not isinstance(data, dict) or type(data.get("v")) is not int or data.get("v") != VERSION:
            raise PortError("expected protocol v1")
        if self.path.stem == "codex":
            raise PortError("reserved adapter")
        op = data.get("op")
        with self.db(write=True) as db:
            row = db.execute("SELECT * FROM link").fetchone()
            allowed = capabilities(json.loads(row["allowed"]))
            clock = now()
            if op == "hello":
                supported = capabilities(data.get("capabilities", []))
                granted = [c for c in supported if c in allowed]
                if not row["seen"] or not 0 <= clock - row["seen"] <= STALE:
                    db.execute("UPDATE sessions SET updated=0")
                    db.execute("UPDATE inbox SET state='expired',changed=? WHERE state='pending'", (clock,))
                db.executemany("UPDATE inbox SET state='cancelled',body='',changed=? "
                               "WHERE action=? AND state='pending'", [(clock, c) for c in CAPS if c not in granted])
                db.execute("UPDATE link SET supported=?, seen=?", (json.dumps(granted), clock))
                clean(db)
                return {"id": row["id"], "name": row["name"], "capabilities": granted}
            if not row["seen"] or not 0 <= clock - row["seen"] <= STALE:
                raise PortError("hello required")
            db.execute("UPDATE link SET seen=?", (clock,))
            if op == "poll":
                return self._poll(db, clock, data.get("thread"), set(allowed) & set(capabilities(json.loads(row["supported"]))))
            if op == "ack":
                key, ok = checked(data.get("id")), data.get("accepted")
                if type(ok) is not bool:
                    raise PortError("accepted must be boolean")
                state = "passed" if ok else "rejected"
                prior = db.execute("SELECT state FROM inbox WHERE mid=?", (key,)).fetchone()
                if not prior or prior["state"] not in ("taken", state):
                    raise PortError("unknown receipt")
                db.execute("UPDATE inbox SET state=?,changed=? WHERE mid=?", (state, clock, key))
                return {"state": state}
            tid = checked(data.get("thread"))
            if op == "session":
                title, project = checked(data.get("title"), 120), checked(data.get("project", ""), 120, empty=True)
                status = data.get("status")
                if status not in ("idle", "running", "error"):
                    raise PortError("invalid session status")
                turn = checked(data.get("turn")) if status == "running" else ""
                if not db.execute("SELECT 1 FROM sessions WHERE thread=?", (tid,)).fetchone():
                    if db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] >= 500:
                        raise PortError("session limit reached")
                db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?,?)", (tid, title, project, turn, status, clock))
                db.execute("UPDATE inbox SET state='expired',changed=? WHERE thread=? AND (turn<>? OR ?='error') "
                           "AND state='pending'", (clock, tid, turn, status))
                return {"thread": tid}
            if op != "message" or not db.execute("SELECT 1 FROM sessions WHERE thread=? AND updated>0", (tid,)).fetchone():
                raise PortError("unknown operation or session")
            role, key = data.get("role", "assistant"), checked(data.get("id"))
            if role not in ("assistant", "user", "notice"):
                raise PortError("invalid role")
            text = checked(data.get("text"), MAX_TEXT, multiline=True)
            changed = db.execute("INSERT INTO messages VALUES(?,?,?,?,?) ON CONFLICT(thread,mid) DO UPDATE "
                                 "SET body=excluded.body WHERE messages.role=excluded.role",
                                 (tid, key, role, text, time.time())).rowcount
            if not changed:
                raise PortError("message role changed")
            db.execute("UPDATE sessions SET updated=? WHERE thread=?", (clock, tid))
            db.execute("DELETE FROM messages WHERE thread=? AND rowid NOT IN "
                       "(SELECT rowid FROM messages WHERE thread=? ORDER BY rowid DESC LIMIT 150)", (tid, tid))
            return {"id": key}

    @staticmethod
    def _poll(db, clock, thread, granted):
        if thread is not None:
            checked(thread)
        row = db.execute(
            "SELECT i.mid,i.thread,i.turn,i.action,i.body FROM inbox i JOIN sessions s ON s.thread=i.thread "
            "WHERE i.state='pending' AND i.deadline>? AND i.turn=s.turn AND s.updated>0 "
            "AND ((i.action='send' AND s.status='idle') OR (i.action<>'send' AND s.status='running')) "
            "AND (? IS NULL OR i.thread=?) "
            "ORDER BY i.rowid LIMIT 1", (clock, thread, thread)).fetchone()
        if not row or row["action"] not in granted:
            return {"command": None}
        db.execute("UPDATE inbox SET state='taken',changed=? WHERE mid=?", (clock, row["mid"]))
        return {"command": {"id": row["mid"], "thread": row["thread"], "turn": row["turn"],
                            "action": row["action"], "text": row["body"]}}

    def send(self, thread, turn, action, body, mid):
        if self.path.stem == "codex":
            raise PortError("reserved adapter")
        checked(thread)
        checked(turn, empty=True)
        try:
            mid = str(UUID(str(mid)))
        except ValueError:
            raise PortError("invalid message id") from None
        if action not in CAPS:
            raise PortError("unsupported capability")
        if action == "interrupt":
            body = ""
        else:
            checked(body, MAX_TEXT, multiline=True)
        with self.db(write=True) as db:
            row = db.execute("SELECT * FROM link").fetchone()
            if action not in json.loads(row["allowed"]) or action not in json.loads(row["supported"]):
                raise PortError("capability not granted")
            clock = now()
            clean(db)
            prior = db.execute("SELECT * FROM inbox WHERE mid=?", (mid,)).fetchone()
            if prior:
                if (thread, turn, action, body) != tuple(prior[k] for k in ("thread", "turn", "action", "body")):
                    raise PortError("message id conflict")
                return mid
            if not row["seen"] or not 0 <= clock - row["seen"] <= STALE:
                raise PortError("agent offline")
            current = db.execute("SELECT turn,status FROM sessions WHERE thread=? AND updated>0", (thread,)).fetchone()
            if not current or turn != current["turn"] or current["status"] != ("idle" if action == "send" else "running"):
                raise PortError("turn changed")
            if db.execute("SELECT 1 FROM inbox WHERE thread=? AND turn=? AND action=? AND state IN ('pending','taken') "
                          "AND deadline>?", (thread, turn, action, clock)).fetchone():
                raise PortError("pending delivery")
            db.execute("INSERT INTO inbox VALUES(?,?,?,?,?,'pending',?,?,?,'adapter')",
                       (mid, thread, turn, action, body, time.time(), clock, clock + 90))
            return mid

    def view(self, tid=""):
        info = self.info()
        with self.db() as db:
            sessions = [dict(row) for row in db.execute("SELECT * FROM sessions ORDER BY updated DESC,thread LIMIT 500")]
            if not tid and sessions:
                tid = sessions[0]["thread"]
            stamp = now()
            rows = db.execute(
                "SELECT mid id, role, body text, stamp, 'published' state, 'message' action, 0 deadline, rowid seq "
                "FROM messages WHERE thread=? AND stamp>? UNION ALL "
                "SELECT mid,'user',body,created,state,action,deadline,rowid FROM inbox "
                "WHERE thread=? AND created>? ORDER BY stamp DESC, seq DESC LIMIT 100",
                (tid, stamp - KEEP, tid, stamp - KEEP))
            items = [dict(x) for x in rows]
            for m in items:
                if m["state"] == "pending" and m["deadline"] <= stamp:
                    m["state"] = "expired"
                if m["state"] == "taken" and m["deadline"] <= stamp:
                    m["state"] = "uncertain"
            return {**info, "sessions": sessions, "selected": tid, "items": items[::-1]}


def cli():
    try:
        if len(sys.argv) != 2:
            raise PortError("pass exactly one absolute link path")
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise PortError("request too large")
        answer = Port(sys.argv[1]).request(json.loads(raw))
        print(json.dumps({"ok": True, "v": VERSION, **answer}, ensure_ascii=True))
    except PortError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    except Exception:
        print('{"ok":false,"error":"link unavailable or invalid request"}')
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli())
