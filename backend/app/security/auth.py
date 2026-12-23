"""Authentication, scrypt passphrase hashing, signed cookies, CSRF, and one-time QR pairing."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, WebSocket, status
from starlette.requests import HTTPConnection

from app.config import AuthStoreModel, load_auth_store, save_auth_store, get_data_dir

SESSION_COOKIE_NAME = "agypocket_session"
CSRF_COOKIE_NAME = "agypocket_csrf"
SESSION_TTL_SECONDS = 30 * 24 * 3600
PAIR_TOKEN_TTL_SECONDS = 120


# Separate persisted registry keeps compatibility with the existing AuthStoreModel.
_STATE_LOCK = threading.RLock()

# The native workbench has one local login for this gateway lifetime. Reserve a
# prefix outside the mobile token_urlsafe alphabet and outside legacy migration.
_DESKTOP_PREFIX = "v2_desktop~"
_desktop_session: tuple[str, int] | None = None  # id and expiry, guarded by _STATE_LOCK


def clear_desktop_session() -> None:
    global _desktop_session
    with _STATE_LOCK:
        _desktop_session = None


def _read_state() -> dict:
    path = get_data_dir() / "device_sessions.json"
    if not path.exists():
        return {"sessions": {}, "fixed_pairs": {}}
    # A corrupt registry must fail closed without rotating the signing secret.
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("sessions", {})
    data.setdefault("fixed_pairs", {})
    return data


def _write_state(data: dict) -> None:
    path = get_data_dir() / "device_sessions.json"
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def extract_device_token(connection, *, allow_query: bool = False) -> str:
    bearer = connection.headers.get("authorization", "")
    if bearer.lower().startswith("bearer "):
        return bearer[7:].strip()
    header = connection.headers.get("x-agy-token", "").strip()
    if header:
        return header
    if allow_query:
        return connection.query_params.get("token", "").strip()
    return ""


def authenticated_token(connection: HTTPConnection, store: AuthStoreModel, *, allow_query: bool = False) -> str:
    if not store.passphrase_hash:
        return ""
    for token in (extract_device_token(connection, allow_query=allow_query),
                  connection.cookies.get(SESSION_COOKIE_NAME, "")):
        if token.startswith(_DESKTOP_PREFIX) and not is_direct_loopback(connection):
            continue
        if verify_session_token(token, store):
            return token
    return ""


def hash_passphrase(passphrase: str, salt: bytes | None = None) -> tuple[str, str]:
    if not passphrase:
        raise ValueError("Passphrase cannot be empty")
    salt_bytes = salt if salt is not None else secrets.token_bytes(16)
    derived = hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt_bytes,
        n=16384,
        r=8,
        p=1,
        dklen=32,
    )
    return salt_bytes.hex(), derived.hex()


def verify_passphrase(passphrase: str, store: AuthStoreModel) -> bool:
    if not store.passphrase_salt or not store.passphrase_hash or not passphrase:
        return False
    try:
        salt_bytes = bytes.fromhex(store.passphrase_salt)
        _, candidate_hex = hash_passphrase(passphrase, salt=salt_bytes)
        return hmac.compare_digest(candidate_hex, store.passphrase_hash)
    except Exception:
        return False


def _extract_host_name(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        if end != -1:
            return raw[1:end]
    return raw.split(":", 1)[0]


def is_direct_loopback(request: HTTPConnection) -> bool:
    """True only when invoked directly on loopback without any proxy/tunnel headers or external Host."""
    client_host = request.client.host if request.client else ""
    if client_host not in {"127.0.0.1", "::1", "localhost"}:
        return False
    lower_headers = {k.lower() for k in request.headers.keys()}
    proxy_headers = {
        "cf-connecting-ip",
        "cf-ray",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-real-ip",
        "forwarded",
    }
    if lower_headers & proxy_headers:
        return False
    host_name = _extract_host_name(request.headers.get("host", ""))
    if host_name and host_name not in {"127.0.0.1", "localhost", "::1", "testserver"}:
        return False
    return True


def is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").lower()
    if proto == "https":
        return True
    return request.url.scheme == "https"


def _sign_payload(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def create_session_token(store: AuthStoreModel, now: int | None = None, *, desktop: bool = False) -> str:
    global _desktop_session
    ts = now if now is not None else int(time.time())
    session_id = (_DESKTOP_PREFIX if desktop else "v2_") + secrets.token_urlsafe(16)
    payload = f"{session_id}.{ts}.{store.session_version}"
    sig = _sign_payload(store.session_secret, payload)
    token = f"{payload}.{sig}"
    with _STATE_LOCK:
        if desktop:
            _desktop_session = (session_id, ts + SESSION_TTL_SECONDS)
            return token
        data = _read_state()
        data["sessions"] = {k: v for k, v in data["sessions"].items() if v["expires_at"] > ts}
        data["sessions"][session_id] = {"expires_at": ts + SESSION_TTL_SECONDS, "version": store.session_version}
        _write_state(data)
    return token


def verify_session_token(token: str, store: AuthStoreModel, now: int | None = None) -> bool:
    global _desktop_session
    if not token or not token.isascii() or not store.session_secret:
        return False
    parts = token.split(".")
    if len(parts) != 4:
        return False
    session_id, ts_str, ver_str, sig = parts
    if not session_id:
        return False
    try:
        issued_at = int(ts_str)
        version = int(ver_str)
    except ValueError:
        return False
    if version != store.session_version:
        return False
    current_ts = now if now is not None else int(time.time())
    if issued_at > current_ts + 60:
        return False
    payload = f"{session_id}.{ts_str}.{ver_str}"
    expected_sig = _sign_payload(store.session_secret, payload)
    if not hmac.compare_digest(sig, expected_sig):
        return False
    with _STATE_LOCK:
        if session_id.startswith(_DESKTOP_PREFIX):
            if not _desktop_session or _desktop_session[0] != session_id or _desktop_session[1] <= current_ts:
                return False
            _desktop_session = (session_id, current_ts + SESSION_TTL_SECONDS)
            return True
        data = _read_state()
        entry = data["sessions"].get(session_id)
        # Migrate valid cookies issued by versions before the registry existed.
        if entry is None:
            if session_id.startswith("v2_") or current_ts - issued_at > 7 * 86400:
                return False
            entry = {"expires_at": issued_at + SESSION_TTL_SECONDS, "version": version}
        if entry.get("version") != version or entry["expires_at"] <= current_ts:
            return False
        if entry["expires_at"] - current_ts < SESSION_TTL_SECONDS - 3600 or session_id not in data["sessions"]:
            entry["expires_at"] = current_ts + SESSION_TTL_SECONDS
            data["sessions"][session_id] = entry
            _write_state(data)
    return True


def issue_session_cookies(
    response: Response, request: Request, store: AuthStoreModel, token: str = "", *, desktop: bool = False,
) -> str:
    secure = is_https_request(request)
    session_token = token or create_session_token(store, desktop=desktop)
    max_age = None if session_token.startswith(_DESKTOP_PREFIX) else SESSION_TTL_SECONDS
    request.state.device_token = session_token
    csrf_token = request.cookies.get(CSRF_COOKIE_NAME) or secrets.token_urlsafe(24)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        secure=secure,
        samesite="lax",
        path="/",
    )
    return csrf_token


def revoke_device(token: str) -> None:
    with _STATE_LOCK:
        if token.startswith(_DESKTOP_PREFIX):
            if _desktop_session and _desktop_session[0] == token.split(".", 1)[0]:
                clear_desktop_session()
            return
        data = _read_state()
        entry = data["sessions"].get(token.split(".")[0])
        if entry:
            entry["version"] = -1
            _write_state(data)


def clear_session_cookies(response: Response, request: Request) -> None:
    secure = is_https_request(request)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", secure=secure, samesite="lax")
    response.delete_cookie(CSRF_COOKIE_NAME, path="/", secure=secure, samesite="lax")


def revoke_all_sessions() -> AuthStoreModel:
    store = load_auth_store()
    store.session_secret = secrets.token_hex(32)
    store.session_version += 1
    save_auth_store(store)
    with _STATE_LOCK:
        clear_desktop_session()
        _write_state({"sessions": {}, "fixed_pairs": {}})
    return store


@dataclass
class PairingEntry:
    token_hash: str
    expires_at: float


class PairingTokenStore:
    """Temporary one-time codes and persistent, explicitly rotatable fixed links."""

    def __init__(self, ttl_seconds: int = PAIR_TOKEN_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._entries: dict[str, PairingEntry] = {}
        self._lock = threading.Lock()

    def clear_temporary(self) -> None:
        with self._lock:
            self._entries.clear()

    @staticmethod
    def _fixed_token(pair: dict, store: AuthStoreModel) -> str:
        return _sign_payload(store.session_secret, "fixed-pair:" + pair["nonce"])

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _prune(self, now: float) -> None:
        expired = [k for k, v in self._entries.items() if v.expires_at <= now]
        for k in expired:
            del self._entries[k]

    def create(self, now: float | None = None, *, fixed: bool = False, reset: bool = False) -> tuple[str, int]:
        if fixed:
            with _STATE_LOCK:
                data = _read_state()
                store = load_auth_store()
                version = store.session_version
                pair = data["fixed_pairs"]
                if reset or not pair.get("nonce") or pair.get("version") != version:
                    pair = {"nonce": secrets.token_urlsafe(32), "version": version}
                    data["fixed_pairs"] = pair
                    _write_state(data)
                return self._fixed_token(pair, store), 0
        ts = now if now is not None else time.time()
        raw_token = secrets.token_urlsafe(32)
        digest = self._hash_token(raw_token)
        expires_at = ts + self.ttl_seconds
        with self._lock:
            self._prune(ts)
            self._entries[digest] = PairingEntry(token_hash=digest, expires_at=expires_at)
        return raw_token, int(expires_at)

    def consume(self, token: str, now: float | None = None, *, fixed: bool = False) -> bool:
        if not token or not token.isascii():
            return False
        ts = now if now is not None else time.time()
        if fixed:
            with _STATE_LOCK:
                pair = _read_state()["fixed_pairs"]
                store = load_auth_store()
                return bool(pair.get("nonce") and pair.get("version") == store.session_version
                            and hmac.compare_digest(self._fixed_token(pair, store), token))
        candidate = self._hash_token(token)
        with self._lock:
            self._prune(ts)
            matched_key: str | None = None
            for key in list(self._entries.keys()):
                if hmac.compare_digest(key, candidate):
                    matched_key = key
            if matched_key is not None:
                entry = self._entries.pop(matched_key)
                return entry.expires_at > ts
        return False


def require_authenticated_request(request: Request) -> AuthStoreModel:
    store = load_auth_store()
    if not store.passphrase_hash:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Auth setup required")
    token = authenticated_token(request, store)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session")
    request.state.auth_token = token
    # A valid cookie plus an unrelated or non-local header still requires CSRF.
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and extract_device_token(request) != token:
        csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
        csrf_header = request.headers.get("X-CSRF-Token", "")
        if not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF verification failed")
    return store


def verify_ws_authenticated(websocket: WebSocket) -> bool:
    store = load_auth_store()
    if not store.passphrase_hash:
        return False
    if not authenticated_token(websocket, store, allow_query=True):
        return False
    origin = websocket.headers.get("origin", "")
    if origin:
        origin_host = (urlparse(origin).hostname or "").lower()
        target_host_raw = websocket.headers.get("x-forwarded-host") or websocket.headers.get("host") or ""
        target_host = _extract_host_name(target_host_raw)
        if target_host and origin_host != target_host:
            return False
    return True
