"""AgyPocket FastAPI gateway entrypoint."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import os
import socket
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import Receive, Scope, Send

from app.agy.approvals import ApprovalDecision, approval_manager
from app.agy.bridge_client import bridge_client
from app.agy.live_watcher import live_coordinator
from app.agy.local_sync import IndexUnavailable, align_local_sessions, pull_local_sessions
from app.agy.media import FORCE_ATTACHMENT_EXTENSIONS, resolve_allowed_media_path
from app.agy.models_catalog import model_catalog_service
from app.agy.permissions import list_permission_specs
from app.agy.projects import list_antigravity_projects, set_bound_project_id
from app.agy.runner import get_agy_cli_status
from app.agy.sessions import session_store
from app.agy.telemetry import read_conversation_telemetry
from app.codex import routes as codex_routes
from app.agents import routes as agent_routes
from app.agents import registry as agent_registry
from app.codex.service import Service as CodexService
from app.codex.transport import TransportError
from app.config import (
    PROJECT_ROOT,
    ApprovalPolicy,
    ConnectionMode,
    MessageDispatchMode,
    PermissionTier,
    clear_backend_runtime,
    get_or_create_hook_secret,
    load_auth_store,
    load_settings,
    publish_backend_runtime,
    save_auth_store,
    save_settings,
)
from app.desktop.input_ctrl import (
    emergency_esc,
    ensure_dpi_awareness,
    perform_mouse_action,
    send_hotkey,
    type_unicode_text,
)
from app.desktop.power import get_system_telemetry, set_prevent_sleep
from app.desktop.screen import capture_screen_frame, list_monitors, save_scratch_screenshot
from app.desktop.uia import scan_controls
from app.plugins.registry import plugin_registry
from app.security.auth import (
    SESSION_TTL_SECONDS,
    authenticated_token,
    PairingTokenStore,
    clear_desktop_session,
    clear_session_cookies,
    hash_passphrase,
    is_direct_loopback,
    issue_session_cookies,
    require_authenticated_request,
    revoke_all_sessions,
    verify_passphrase,
    revoke_device,
    verify_ws_authenticated,
)
from app.security.ratelimit import AuthRateLimiter, extract_client_ip
from app.security.totp import begin_totp_setup, disable_totp, enable_totp, verify_totp_code
from app.tunnel.manager import tunnel_manager

class _RedactLinkTokens(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                re.sub(r"([?&](?:t|token)=)[^&\s]+", r"\1[redacted]", arg)
                if isinstance(arg, str) else arg for arg in record.args
            )
        return True


for _logger in ("uvicorn.access", "uvicorn.error"):
    logging.getLogger(_logger).addFilter(_RedactLinkTokens())

WS_HEARTBEAT_SECONDS = 20
pairing_store = PairingTokenStore()
desktop_pairing_store = PairingTokenStore(ttl_seconds=30)
auth_rate_limiter = AuthRateLimiter(max_failures=5, window_seconds=600, lockout_seconds=900)
FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_dpi_awareness()
    settings = load_settings()
    set_prevent_sleep(settings.prevent_sleep)
    publish_backend_runtime(settings.port)
    if not session_store.list_sessions():
        session_store.create_session(title="主工作台")
    _app.state.codex = CodexService(settings)
    _app.state.codex_limits = {}
    _app.state.agent_limits = {}
    async def prune_agent_history():
        from app.codex import phone_files, phone_images

        while True:
            try:
                await asyncio.to_thread(agent_registry.prune)
                await asyncio.to_thread(phone_images.prune)
                await asyncio.to_thread(phone_files.prune)
            except OSError:
                pass
            await asyncio.sleep(3600)

    cleaner = asyncio.create_task(prune_agent_history())
    try:
        yield
    finally:
        cleaner.cancel()
        await asyncio.gather(cleaner, return_exceptions=True)
        clear_desktop_session()
        desktop_pairing_store.clear_temporary()
        await _app.state.codex.close()
        await live_coordinator.stop_all()
        clear_backend_runtime()
        set_prevent_sleep(False)
        await tunnel_manager.stop()


class _SyncCompression(GZipMiddleware):
    """Only compress desktop sync JSON. Leave interactive streams and media alone."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/api/sync/local/"):
            await super().__call__(scope, receive, send)
        else:
            await self.app(scope, receive, send)


app = FastAPI(title="AgyPocket", version="3.0.0-beta.1", lifespan=lifespan)
app.add_middleware(_SyncCompression, minimum_size=4096, compresslevel=3)
app.include_router(codex_routes.api)
app.include_router(codex_routes.ws)
app.include_router(agent_routes.api)
app.add_exception_handler(TransportError, codex_routes.transport_error)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=()"
    token = getattr(request.state, "auth_token", "")
    if token and response.status_code < 400 and request.url.path not in {"/api/auth/logout", "/api/auth/revoke-all", "/api/auth/renew"}:
        issue_session_cookies(response, request, load_auth_store(), token)
    if request.url.path.startswith(("/api/auth/", "/api/codex/", "/api/agents", "/api/sync/local/")) or request.url.path == "/pair":
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class SetupAuthReq(BaseModel):
    passphrase: str = Field(min_length=6, max_length=128)


class LoginReq(BaseModel):
    passphrase: str = Field(min_length=1, max_length=128)
    totp_code: str = ""


class TotpCodeReq(BaseModel):
    passphrase: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=6, max_length=12)


class SettingsPatchReq(BaseModel):
    default_permission_mode: PermissionTier | None = None
    approval_policy: ApprovalPolicy | None = None
    approval_timeout_seconds: int | None = Field(default=None, ge=15, le=115)
    default_project_id: str | None = None
    workspace_dir: str | None = None
    device_name: str | None = None
    connection_mode: ConnectionMode | None = None
    model: str | None = None
    prevent_sleep: bool | None = None
    screen_fps: int | None = Field(default=None, ge=1, le=10)
    screen_quality: int | None = Field(default=None, ge=20, le=95)
    screen_scale: float | None = Field(default=None, ge=0.25, le=1.0)
    tunnel_mode: Literal["quick", "named", "external"] | None = None
    named_tunnel_token: str | None = None
    external_public_url: str | None = None
    cloudflared_path: str | None = None
    message_dispatch_mode: MessageDispatchMode | None = None


class CreateSessionReq(BaseModel):
    title: str | None = None
    workspace_dir: str | None = None
    permission_mode: PermissionTier | None = None
    model: str | None = None
    project_id: str | None = None


class UpdateSessionReq(BaseModel):
    title: str | None = None
    workspace_dir: str | None = None
    permission_mode: PermissionTier | None = None
    model: str | None = None
    active_model: str | None = None
    project_id: str | None = None


class ForkModelReq(BaseModel):
    model: str = Field(min_length=1)
    prompt: str = ""


class QueueMessageReq(BaseModel):
    prompt: str = Field(min_length=1)
    model: str = ""
    project_id: str = ""
    attach_screenshot: bool = False
    queue_id: str = ""


class DefaultProjectReq(BaseModel):
    project_id: str = Field(min_length=1)


class ApprovalDecideReq(BaseModel):
    decision: ApprovalDecision
    reason: str = ""


class PluginActionReq(BaseModel):
    action_id: str
    payload: dict[str, Any] = Field(default_factory=dict)


class DesktopActionReq(BaseModel):
    kind: Literal["mouse", "text", "hotkey"]
    action: str = "click"
    x: int = 0
    y: int = 0
    delta: int = 0
    count: int = Field(default=1, ge=1, le=20)
    interval_ms: int = Field(default=55, ge=20, le=500)
    to_x: int | None = None
    to_y: int | None = None
    text: str = ""
    hotkey: str = ""


class ClickControlReq(BaseModel):
    x: int
    y: int
    action: Literal["click", "double_click", "right_click"] = "click"


class AlignLocalReq(BaseModel):
    client_fingerprints: dict[str, str] = Field(default_factory=dict)


class PullLocalReq(BaseModel):
    conversation_ids: list[str] | None = None
    client_fingerprints: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Internal Hook Guard (Loopback + Local Secret ONLY)
# ---------------------------------------------------------------------------

def require_internal_hook(request: Request) -> None:
    if not is_direct_loopback(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Internal hook endpoint is loopback-only")
    supplied = request.headers.get("X-AgyPocket-Hook-Secret", "")
    expected = get_or_create_hook_secret()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid hook secret")


# ---------------------------------------------------------------------------
# Health & Auth
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health() -> dict[str, Any]:
    settings = load_settings()
    return {
        "ok": True,
        "service": "agypocket",
        "version": app.version,
        "pid": os.getpid(),
        "instance_id": os.environ.get("AGYPOCKET_INSTANCE_ID", ""),
        "device_name": settings.device_name,
        "connection_mode": settings.connection_mode,
    }


@app.get("/api/auth/status")
def auth_status(request: Request, response: Response) -> dict[str, Any]:
    store = load_auth_store()
    settings = load_settings()
    needs_setup = not bool(store.passphrase_hash)
    token = authenticated_token(request, store)
    authenticated = bool(token)
    csrf = issue_session_cookies(response, request, store, token) if token else None
    return {
        "authenticated": authenticated,
        "device_token": token or None,
        "codex_cache_scope": hashlib.sha256(("cache:" + token).encode()).hexdigest()[:32]
        if token and settings.codex_enabled else None,
        "csrf_token": csrf,
        "expires_in": SESSION_TTL_SECONDS if token else 0,
        "needs_setup": needs_setup,
        "totp_enabled": store.totp_enabled,
        "is_loopback": is_direct_loopback(request),
        "device_name": settings.device_name,
        "connection_mode": settings.connection_mode,
    }


@app.post("/api/auth/setup")
def auth_setup(req: SetupAuthReq, request: Request, response: Response) -> dict[str, Any]:
    if not is_direct_loopback(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Initial setup is only allowed locally")
    store = load_auth_store()
    if store.passphrase_hash:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Passphrase already configured")
    salt_hex, hash_hex = hash_passphrase(req.passphrase)
    store.passphrase_salt = salt_hex
    store.passphrase_hash = hash_hex
    save_auth_store(store)
    csrf = issue_session_cookies(response, request, store)
    return {"ok": True, "csrf_token": csrf, "device_token": request.state.device_token, "expires_in": SESSION_TTL_SECONDS}


@app.post("/api/auth/login")
def auth_login(req: LoginReq, request: Request, response: Response) -> dict[str, Any]:
    client_ip = extract_client_ip(request)
    rate = auth_rate_limiter.check(client_ip)
    if not rate.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"尝试次数过多，请 {rate.retry_after_seconds} 秒后再试",
            headers={"Retry-After": str(rate.retry_after_seconds)},
        )

    store = load_auth_store()
    if not store.passphrase_hash:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Passphrase not configured yet")

    if not verify_passphrase(req.passphrase, store):
        fail_state = auth_rate_limiter.record_failure(client_ip)
        if not fail_state.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"口令错误次数过多，已锁定 {fail_state.retry_after_seconds} 秒",
                headers={"Retry-After": str(fail_state.retry_after_seconds)},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"访问口令错误（剩余 {fail_state.remaining_attempts} 次机会）",
        )

    if store.totp_enabled:
        if not req.totp_code.strip():
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="TOTP_REQUIRED",
            )
        if not verify_totp_code(store.totp_secret, req.totp_code):
            fail_state = auth_rate_limiter.record_failure(client_ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"6 位动态验证码错误（剩余 {fail_state.remaining_attempts} 次机会）",
            )

    auth_rate_limiter.reset(client_ip)
    csrf = issue_session_cookies(response, request, store)
    return {"ok": True, "csrf_token": csrf, "device_token": request.state.device_token, "expires_in": SESSION_TTL_SECONDS}


@app.post("/api/auth/renew")
def renew_session(request: Request, response: Response, store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return auth_status(request, response)


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response) -> dict[str, Any]:
    token = authenticated_token(request, load_auth_store())
    if token:
        require_authenticated_request(request)
        revoke_device(token)
    clear_session_cookies(response, request)
    return {"ok": True}


def _require_management_access(request: Request) -> None:
    # The desktop launcher administers its gateway over a private pipe. Scope
    # flags are set by the local host, never inferred from HTTP client headers.
    if is_direct_loopback(request):
        if request.scope.get("agypocket.pipe") is True:
            return
        if request.scope.get("agypocket.desktop") is not True and os.environ.get("AGYPOCKET_DESKTOP") != "1":
            return  # Legacy local script launcher.
    require_authenticated_request(request)


@app.post("/api/auth/revoke-all")
def auth_revoke_all(request: Request, response: Response) -> dict[str, Any]:
    _require_management_access(request)
    revoke_all_sessions()
    pairing_store.clear_temporary()
    desktop_pairing_store.clear_temporary()
    clear_session_cookies(response, request)
    return {"ok": True, "message": "已注销所有已登录设备"}


@app.post("/api/auth/pair-token")
def create_pair_token(request: Request, reset: bool = False) -> dict[str, Any]:
    _require_management_access(request)
    store = load_auth_store()
    if not store.passphrase_hash:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please configure passphrase first")
    settings = load_settings()
    token, expires_at = pairing_store.create(fixed=settings.connection_mode == "fixed", reset=reset)
    pair_path = f"/pair?t={token}"
    qr_path = f"/pair?t={token}&mode={settings.connection_mode}&name={quote(settings.device_name, safe='')}"
    return {
        "token": token,
        "expires_at": expires_at,
        "reusable": settings.connection_mode == "fixed",
        "pair_path": pair_path,
        "mode": settings.connection_mode,
        "device_name": settings.device_name,
        "qr_path": qr_path,
    }


@app.get("/pair")
def pair_with_token(request: Request, t: str = Query(default="")) -> Response:
    store = load_auth_store()
    desktop_ticket = t.startswith("desktop-")
    # Phone bookmarks may reuse an existing login. A workbench ticket must
    # always be validated and consumed, including on an already signed-in view.
    existing = "" if desktop_ticket else authenticated_token(request, store)
    if existing:
        redirect = RedirectResponse(url="/", status_code=302)
        issue_session_cookies(redirect, request, store, existing)
        return redirect
    client_ip = extract_client_ip(request)
    rate = auth_rate_limiter.check(client_ip)
    if not rate.allowed:
        return HTMLResponse(
            content=f"<h3>验证锁定中</h3><p>请 {rate.retry_after_seconds} 秒后再试。</p>",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    if not store.passphrase_hash:
        return HTMLResponse(content="<h3>请先在电脑端完成初始化口令设置</h3>", status_code=400)
    # Desktop tickets are issued solely over the native child's private pipe.
    # Never accept them through a LAN address or forwarded tunnel request.
    if desktop_ticket:
        valid = is_direct_loopback(request) and desktop_pairing_store.consume(t[8:])
    else:
        valid = pairing_store.consume(t, fixed=load_settings().connection_mode == "fixed")
    if not valid:
        auth_rate_limiter.record_failure(client_ip)
        return HTMLResponse(
            content=(
                "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
                "<body style='background:#0a0c12;color:#e5e7eb;font-family:sans-serif;padding:2rem;text-align:center'>"
                "<h2>配对码已过期或已使用</h2>"
                "<p>请使用电脑端最新配对码，或访问首页输入访问口令。</p>"
                "<a href='/' style='color:#60a5fa'>前往口令登录页 →</a>"
                "</body></html>"
            ),
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    auth_rate_limiter.reset(client_ip)
    redirect = RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    issue_session_cookies(redirect, request, store, desktop=desktop_ticket)
    return redirect


@app.post("/api/auth/totp/setup")
def totp_setup(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return begin_totp_setup()


@app.post("/api/auth/totp/enable")
def totp_enable(req: TotpCodeReq, store=Depends(require_authenticated_request)) -> dict[str, Any]:
    if not verify_passphrase(req.passphrase, store):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="访问口令不正确")
    try:
        enable_totp(req.code)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"ok": True, "totp_enabled": True}


@app.post("/api/auth/totp/disable")
def totp_disable(req: TotpCodeReq, store=Depends(require_authenticated_request)) -> dict[str, Any]:
    if not verify_passphrase(req.passphrase, store):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="访问口令不正确")
    try:
        disable_totp(req.code)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"ok": True, "totp_enabled": False}


# ---------------------------------------------------------------------------
# Settings, Projects, Models, Bridge & Approvals
# ---------------------------------------------------------------------------

@app.get("/api/settings")
async def get_settings(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    settings = load_settings()
    data = settings.model_dump()
    data["named_tunnel_configured"] = bool(settings.named_tunnel_token.strip())
    data.pop("named_tunnel_token", None)
    return {
        "settings": data,
        "permission_tiers": list_permission_specs(),
        "agy": get_agy_cli_status(),
        "bridge": await bridge_client.get_status(),
        "projects": list_antigravity_projects(),
    }


@app.patch("/api/settings")
async def update_settings(req: SettingsPatchReq, _store=Depends(require_authenticated_request)) -> dict[str, Any]:
    settings = load_settings()
    updates = req.model_dump(exclude_none=True)
    if "workspace_dir" in updates:
        ws_raw = updates["workspace_dir"].strip()
        if ws_raw:
            cand = Path(ws_raw)
            if not cand.is_dir():
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="指定的工作区目录在电脑上不存在")
            updates["workspace_dir"] = str(cand)
        else:
            updates["workspace_dir"] = ""
    if "device_name" in updates:
        updates["device_name"] = updates["device_name"].strip() or socket.gethostname() or "My-PC"
    if "cloudflared_path" in updates:
        updates["cloudflared_path"] = updates["cloudflared_path"].strip()
    if "external_public_url" in updates:
        ext_url = updates["external_public_url"].strip().rstrip("/")
        if ext_url and not (ext_url.startswith("http://") or ext_url.startswith("https://")):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="外部穿透地址必须以 http:// 或 https:// 开头",
            )
        updates["external_public_url"] = ext_url
    updated = settings.model_copy(update=updates)
    save_settings(updated)
    if updates.get("approval_policy") == "desktop_only":
        await app.state.codex.approvals.clear()
    if "prevent_sleep" in updates:
        set_prevent_sleep(updated.prevent_sleep)
    out = updated.model_dump()
    out["named_tunnel_configured"] = bool(updated.named_tunnel_token.strip())
    out.pop("named_tunnel_token", None)
    return {"ok": True, "settings": out}


@app.get("/api/agy/status")
def agy_status(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return get_agy_cli_status()


@app.get("/api/projects")
def get_projects(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return list_antigravity_projects()


@app.post("/api/projects/default")
def set_default_project(
    req: DefaultProjectReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    try:
        res = set_bound_project_id(req.project_id)
        settings = load_settings()
        listing = list_antigravity_projects()
        match = next((p for p in listing["projects"] if p["id"] == req.project_id), None)
        updates: dict[str, Any] = {"default_project_id": req.project_id}
        if match and match.get("primary_folder") and Path(match["primary_folder"]).is_dir():
            updates["workspace_dir"] = match["primary_folder"]
        save_settings(settings.model_copy(update=updates))
        return res
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/api/models")
async def get_models(
    refresh: bool = Query(default=False),
    session_id: str = "",
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    catalog = await model_catalog_service.get_catalog(force_refresh=refresh)
    settings = load_settings()
    sess = session_store.get_session(session_id) if session_id else None
    current = (sess.active_model or sess.model or settings.model) if sess else settings.model
    for key, raw in (("default", settings.model), ("current", current)):
        slug = model_catalog_service.resolve_model_slug(raw) or raw
        catalog[key + "_model_id"] = slug
        catalog[key + "_model_name"] = model_catalog_service.resolve_display_label(slug)
    return catalog


@app.get("/api/bridge/status")
async def get_bridge_status(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return await bridge_client.get_status()


@app.get("/api/approvals/pending")
def get_pending_approvals(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return {"pending": approval_manager.list_pending()}


@app.post("/api/approvals/{approval_id}/decide")
async def decide_approval(
    approval_id: str,
    req: ApprovalDecideReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    ok = await approval_manager.resolve(approval_id, req.decision, reason=req.reason)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="审批请求已失效或已处理")
    return {"ok": True, "approval_id": approval_id, "decision": req.decision}


# ---------------------------------------------------------------------------
# Internal Loopback Hook Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/internal/hook/pre-tool")
async def internal_hook_pre_tool(
    request: Request,
    _auth=Depends(require_internal_hook),
) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception:
        return {"decision": "allow"}
    if not isinstance(payload, dict):
        return {"decision": "allow"}

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "").strip()
    tool_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    conv_id = str(payload.get("conversationId") or "").strip()
    model_name = str(payload.get("modelName") or "").strip()
    step_idx_raw = payload.get("stepIdx")
    step_idx = int(step_idx_raw) if isinstance(step_idx_raw, int) else None

    if conv_id and live_coordinator.should_pause_conversation(conv_id):
        return {
            "decision": "deny",
            "reason": "用户已从 AgyPocket 手机端暂停当前任务，请立即停止后续工具调用。",
        }

    if conv_id:
        await live_coordinator.handle_hook_event("PreToolUse", payload)

    settings = load_settings()
    if not approval_manager.should_intercept(tool_name, settings.approval_policy):
        return {"decision": "allow"}

    return await approval_manager.request_approval(
        conversation_id=conv_id,
        tool_name=tool_name,
        tool_args=tool_args,
        model_name=model_name,
        step_idx=step_idx,
        timeout_seconds=settings.approval_timeout_seconds,
    )


@app.post("/api/internal/hook/event")
async def internal_hook_event(
    request: Request,
    _auth=Depends(require_internal_hook),
) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        return {"ok": True}
    if isinstance(body, dict):
        event_type = str(body.get("event") or "").strip()
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        if event_type == "PreInvocation":
            return await live_coordinator.handle_pre_invocation_hook(payload)
        if event_type:
            await live_coordinator.handle_hook_event(event_type, payload)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Sessions & Local Sync
# ---------------------------------------------------------------------------

@app.get("/api/sessions")
def list_sessions(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    sessions = session_store.list_sessions()
    for item in sessions:
        sid = str(item.get("id") or "")
        paused = live_coordinator.is_paused(sid)
        if paused and item.get("app_status") == "running":
            item["app_status"] = "idle"
        item["running"] = item.get("app_status") == "running" and not paused
        item["paused"] = paused
        item["sync_seq"] = live_coordinator.get_sync_seq(sid)
        item["queued_count"] = len(live_coordinator.get_queue(sid))
    return {"sessions": sessions}


@app.post("/api/sessions")
def create_session(req: CreateSessionReq, _store=Depends(require_authenticated_request)) -> dict[str, Any]:
    if req.workspace_dir and not Path(req.workspace_dir).is_dir():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="工作区目录不存在")
    sess = session_store.create_session(
        title=req.title,
        workspace_dir=req.workspace_dir,
        permission_mode=req.permission_mode,
        model=req.model,
        project_id=req.project_id,
    )
    return {"session": sess.model_dump()}


@app.get("/api/sessions/{session_id}")
def get_session(session_id: str, _store=Depends(require_authenticated_request)) -> dict[str, Any]:
    sess = session_store.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    paused = live_coordinator.is_paused(session_id)
    effective_status = "idle" if (paused and sess.app_status == "running") else sess.app_status
    telemetry = read_conversation_telemetry(sess.agy_conversation_id) if sess.agy_conversation_id else None
    sess_dict = sess.model_dump()
    sess_dict["app_status"] = effective_status
    return {
        "session": sess_dict,
        "running": effective_status == "running" and not paused,
        "paused": paused,
        "app_status": effective_status,
        "sync_seq": live_coordinator.get_sync_seq(session_id),
        "queued_messages": live_coordinator.get_queue(session_id),
        "telemetry": telemetry,
    }


@app.post("/api/sessions/{session_id}/pause")
async def pause_session(session_id: str, _store=Depends(require_authenticated_request)) -> dict[str, Any]:
    sess = session_store.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    return await live_coordinator.request_pause(session_id)


@app.post("/api/sessions/{session_id}/queue")
async def enqueue_session_message(
    session_id: str,
    req: QueueMessageReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    sess = session_store.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    screenshot_path = None
    if req.attach_screenshot:
        saved = save_scratch_screenshot()
        if saved is not None:
            screenshot_path = str(saved)
    return await live_coordinator.queue_message(
        session_id=session_id,
        prompt=req.prompt,
        model_id=req.model,
        project_id=req.project_id,
        attach_screenshot_path=screenshot_path,
        queue_id=req.queue_id,
    )


@app.post("/api/sessions/{session_id}/queue/{queue_id}/send")
async def send_session_queued_now(
    session_id: str,
    queue_id: str,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    sess = session_store.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    res = await live_coordinator.send_queued_now(session_id, queue_id)
    if not res.get("ok"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="待发送消息不存在或已发送")
    return res


@app.delete("/api/sessions/{session_id}/queue/{queue_id}")
async def cancel_session_queued(
    session_id: str,
    queue_id: str,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    sess = session_store.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    return await live_coordinator.cancel_queued_message(session_id, queue_id)


@app.get("/api/sessions/{session_id}/telemetry")
def get_session_telemetry(session_id: str, _store=Depends(require_authenticated_request)) -> dict[str, Any]:
    sess = session_store.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    telemetry = read_conversation_telemetry(sess.agy_conversation_id) if sess.agy_conversation_id else None
    return {"telemetry": telemetry}


@app.post("/api/sessions/{session_id}/fork-model")
async def fork_session_model(
    session_id: str,
    req: ForkModelReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    try:
        created = await live_coordinator.fork_with_model(
            session_id=session_id,
            new_model_id=req.model,
            user_prompt=req.prompt,
        )
        return {"session": created.model_dump()}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@app.patch("/api/sessions/{session_id}")
def patch_session(
    session_id: str,
    req: UpdateSessionReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    updates = req.model_dump(exclude_none=True)
    if "workspace_dir" in updates and not Path(updates["workspace_dir"]).is_dir():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="工作区目录不存在")
    sess = session_store.update_session(session_id, **updates)
    if not sess:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    return {"session": sess.model_dump()}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str, _store=Depends(require_authenticated_request)) -> dict[str, Any]:
    if live_coordinator.is_running(session_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="请先停止当前会话的任务后再删除")
    ok = session_store.delete_session(session_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    if not session_store.list_sessions():
        session_store.create_session(title="主工作台")
    return {"ok": True}


@app.exception_handler(IndexUnavailable)
async def index_unavailable(_request: Request, _exc: IndexUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": "桌面会话索引暂不可读，请稍后重试。"})


@app.post("/api/sync/local/align")
def sync_local_align(
    req: AlignLocalReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    return align_local_sessions(client_fingerprints=req.client_fingerprints)


@app.post("/api/sync/local/pull")
def sync_local_pull(
    req: PullLocalReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    return pull_local_sessions(
        conversation_ids=req.conversation_ids,
        client_fingerprints=req.client_fingerprints,
    )


@app.get("/api/media")
def get_local_media(
    request: Request,
    path: str = Query(min_length=1),
    download: bool = Query(default=False),
) -> Response:
    store = load_auth_store()
    if not store.passphrase_hash or not authenticated_token(request, store, allow_query=True):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session")
    try:
        if path.startswith("codex-image-"):
            if not load_settings().codex_enabled:
                raise PermissionError("本机已关闭 Codex。")
            resolved = request.app.state.codex.media.resolve(path)
        else:
            resolved = resolve_allowed_media_path(path)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)) from exc

    mime, _ = mimetypes.guess_type(str(resolved))
    media_type = mime or "application/octet-stream"
    headers = {"Cache-Control": "private, max-age=3600"}
    if path.startswith("codex-image-"):
        headers["Cache-Control"] = "private, no-store"
    if download or resolved.suffix.lower() in FORCE_ATTACHMENT_EXTENSIONS:
        encoded_name = quote(resolved.name, safe="")
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded_name}"

    return FileResponse(resolved, media_type=media_type, headers=headers)


# ---------------------------------------------------------------------------
# Plugins & Cards
# ---------------------------------------------------------------------------

@app.get("/api/plugins/contributions")
def plugin_contributions(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return plugin_registry.get_contributions(agent_running=live_coordinator.any_running())


@app.post("/api/plugins/{plugin_id}/action")
async def plugin_action(
    plugin_id: str,
    req: PluginActionReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    return await plugin_registry.dispatch_action(plugin_id, req.action_id, req.payload)


# ---------------------------------------------------------------------------
# Desktop Remote Control & Telemetry
# ---------------------------------------------------------------------------

@app.get("/api/desktop/telemetry")
def desktop_telemetry(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return get_system_telemetry()


@app.get("/api/desktop/monitors")
def desktop_monitors(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    return {"monitors": list_monitors()}


@app.get("/api/desktop/snapshot")
def desktop_snapshot(
    monitor_index: int = Query(default=1, ge=1, le=8),
    preset: str = Query(default="hd"),
    _store=Depends(require_authenticated_request),
) -> Response:
    frame = capture_screen_frame(monitor_index=monitor_index, preset=preset)
    if frame.screen_locked or not frame.jpeg_bytes:
        return JSONResponse(
            status_code=status.HTTP_423_LOCKED,
            content={"screen_locked": True, "detail": "Windows 当前处于锁屏或受保护桌面，无法抓取屏幕画面"},
        )
    return Response(
        content=frame.jpeg_bytes,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "no-store",
            "X-Screen-Width": str(frame.monitor_width),
            "X-Screen-Height": str(frame.monitor_height),
            "X-Image-Width": str(frame.width),
            "X-Image-Height": str(frame.height),
        },
    )


@app.get("/api/desktop/controls")
async def desktop_controls(
    monitor_index: int = Query(default=1, ge=1, le=8),
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    return await scan_controls(monitor_index=monitor_index)


@app.post("/api/desktop/click-control")
def desktop_click_control(
    req: ClickControlReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    perform_mouse_action(req.action, req.x, req.y)
    return {"ok": True, "action": req.action, "x": req.x, "y": req.y}


@app.post("/api/desktop/action")
def desktop_action(
    req: DesktopActionReq,
    _store=Depends(require_authenticated_request),
) -> dict[str, Any]:
    if req.kind == "mouse":
        perform_mouse_action(
            req.action,
            req.x,
            req.y,
            req.delta,
            count=req.count,
            interval_ms=req.interval_ms,
            to_x=req.to_x,
            to_y=req.to_y,
        )
    elif req.kind == "text":
        type_unicode_text(req.text)
    elif req.kind == "hotkey":
        try:
            send_hotkey(req.hotkey)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/desktop/emergency-esc")
def desktop_emergency_esc(_store=Depends(require_authenticated_request)) -> dict[str, Any]:
    emergency_esc()
    return {"ok": True, "message": "已发送系统级 Esc 急停按键"}


# ---------------------------------------------------------------------------
# Cloudflare Tunnel Controls
# ---------------------------------------------------------------------------

@app.get("/api/tunnel/status")
def tunnel_status(request: Request) -> dict[str, Any]:
    _require_management_access(request)
    return tunnel_manager.get_status()


@app.post("/api/tunnel/start")
async def tunnel_start(request: Request) -> dict[str, Any]:
    _require_management_access(request)
    return await tunnel_manager.start()


@app.post("/api/tunnel/restart")
async def tunnel_restart(request: Request) -> dict[str, Any]:
    _require_management_access(request)
    return await tunnel_manager.restart()


@app.post("/api/tunnel/kill")
async def tunnel_kill(request: Request) -> dict[str, Any]:
    _require_management_access(request)
    return await tunnel_manager.stop()


# ---------------------------------------------------------------------------
# WebSockets: /ws/chat & /ws/desktop
# ---------------------------------------------------------------------------

@app.websocket("/ws/chat")
async def ws_chat(websocket: WebSocket) -> None:
    if not verify_ws_authenticated(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    client_id = f"ws-{uuid.uuid4().hex[:8]}"
    send_lock = asyncio.Lock()
    active_tasks: set[asyncio.Task[Any]] = set()

    async def safe_send(payload: dict[str, Any]) -> None:
        async with send_lock:
            try:
                await websocket.send_json(payload)
            except Exception:
                pass

    async def send_snapshot() -> None:
        sessions = await asyncio.to_thread(session_store.list_sessions)
        for session in sessions:
            sid = str(session.get("id") or "")
            paused = live_coordinator.is_paused(sid)
            if paused and session.get("app_status") == "running":
                session["app_status"] = "idle"
            session["running"] = session.get("app_status") == "running" and not paused
            session["paused"] = paused
            session["sync_seq"] = live_coordinator.get_sync_seq(sid)
            session["queued_count"] = len(live_coordinator.get_queue(sid))
        await safe_send({"type": "session_snapshot", "sessions": sessions,
                         "running": any(item["running"] for item in sessions)})

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(WS_HEARTBEAT_SECONDS)
            if not verify_ws_authenticated(websocket):
                await websocket.close(code=4401)
                return
            await safe_send({"type": "ping"})
            await send_snapshot()

    heartbeat_task = asyncio.create_task(heartbeat())
    approval_manager.register_ws(client_id, safe_send)
    try:
        await send_snapshot()
        # Push any pending remote approvals immediately upon connect when non-empty
        pending = approval_manager.list_pending()
        if pending:
            await safe_send({"type": "pending_approvals", "approvals": pending})

        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "ping":
                await safe_send({"type": "pong"})
            elif mtype == "pong":
                continue
            elif mtype == "hello":
                await send_snapshot()
                bridge_st = await bridge_client.get_status()
                await safe_send({"type": "bridge_status", "bridge": bridge_st})
            elif mtype in {"abort", "pause"}:
                sid = str(msg.get("session_id") or "")
                if sid:
                    await live_coordinator.request_pause(sid)
            elif mtype == "watch_session":
                sid = str(msg.get("session_id") or "")
                sess = session_store.get_session(sid) if sid else None
                if sess:
                    paused = live_coordinator.is_paused(sid)
                    effective_status = "idle" if (paused and sess.app_status == "running") else sess.app_status
                    sess_dict = sess.model_dump()
                    sess_dict["app_status"] = effective_status
                    await safe_send({
                        "type": "session_synced",
                        "session_id": sid,
                        "session": sess_dict,
                        "app_status": effective_status,
                        "running": effective_status == "running" and not paused,
                        "paused": paused,
                        "sync_seq": live_coordinator.get_sync_seq(sid),
                        "queued_messages": live_coordinator.get_queue(sid),
                    })
                    if sess.agy_conversation_id and not paused:
                        live_coordinator.ensure_watching(sess.id, sess.agy_conversation_id)
            elif mtype == "queue_message":
                sid = str(msg.get("session_id") or "")
                prompt = str(msg.get("prompt") or "").strip()
                model_id = str(msg.get("model") or "").strip()
                project_id = str(msg.get("project_id") or "").strip()
                attach_screen = bool(msg.get("attach_screenshot", False))
                qid = str(msg.get("queue_id") or "").strip()
                if not sid or not prompt:
                    continue
                screenshot_path = None
                if attach_screen:
                    saved = save_scratch_screenshot()
                    if saved is not None:
                        screenshot_path = str(saved)
                await live_coordinator.queue_message(
                    session_id=sid,
                    prompt=prompt,
                    model_id=model_id,
                    project_id=project_id,
                    attach_screenshot_path=screenshot_path,
                    queue_id=qid,
                )
            elif mtype == "send_queued_now":
                sid = str(msg.get("session_id") or "")
                qid = str(msg.get("queue_id") or "")
                if sid and qid:
                    task = asyncio.create_task(live_coordinator.send_queued_now(sid, qid))
                    active_tasks.add(task)
                    task.add_done_callback(active_tasks.discard)
            elif mtype == "cancel_queued":
                sid = str(msg.get("session_id") or "")
                qid = str(msg.get("queue_id") or "")
                if sid and qid:
                    await live_coordinator.cancel_queued_message(sid, qid)
            elif mtype == "approval_decide":
                aid = str(msg.get("approval_id") or "")
                dec = str(msg.get("decision") or "allow")
                if aid and dec in {"auto_approve", "deny", "allow"}:
                    await approval_manager.resolve(aid, dec)  # type: ignore[arg-type]
            elif mtype == "send_prompt":
                sid = str(msg.get("session_id") or "")
                prompt = str(msg.get("prompt") or "").strip()
                model_id = str(msg.get("model") or "").strip()
                project_id = str(msg.get("project_id") or "").strip()
                attach_screen = bool(msg.get("attach_screenshot", False))
                inject_live = bool(msg.get("inject_live", False))
                if not prompt:
                    continue
                screenshot_path = None
                if attach_screen:
                    saved = save_scratch_screenshot()
                    if saved is not None:
                        screenshot_path = str(saved)
                task = asyncio.create_task(
                    live_coordinator.send_prompt(
                        session_id=sid,
                        prompt=prompt,
                        model_id=model_id,
                        project_id=project_id,
                        attach_screenshot_path=screenshot_path,
                        inject_live=inject_live,
                    )
                )
                active_tasks.add(task)
                task.add_done_callback(active_tasks.discard)
            elif mtype == "fork_with_model":
                sid = str(msg.get("session_id") or "")
                model_id = str(msg.get("model") or "").strip()
                prompt = str(msg.get("prompt") or "").strip()
                if sid and model_id:
                    try:
                        await live_coordinator.fork_with_model(
                            session_id=sid,
                            new_model_id=model_id,
                            user_prompt=prompt,
                        )
                    except Exception as exc:
                        await safe_send({"type": "run_error", "session_id": sid, "message": str(exc)})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        approval_manager.unregister_ws(client_id)
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)


@app.websocket("/ws/desktop")
async def ws_desktop(websocket: WebSocket) -> None:
    if not verify_ws_authenticated(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()

    settings = load_settings()
    raw_preset = str(websocket.query_params.get("preset") or "balanced").strip().lower()
    initial_preset = raw_preset if raw_preset in {"fast", "balanced", "hd"} else "balanced"
    state = {
        "preset": initial_preset,
        "fps": settings.screen_fps,
        "monitor_index": 1,
        "paused": False,
    }
    stop_event = asyncio.Event()

    async def receiver() -> None:
        try:
            while not stop_event.is_set():
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                mtype = msg.get("type")
                if mtype == "config":
                    if msg.get("preset") in {"fast", "balanced", "hd"}:
                        state["preset"] = msg["preset"]
                    if isinstance(msg.get("fps"), int):
                        state["fps"] = max(1, min(8, msg["fps"]))
                    if isinstance(msg.get("monitor_index"), int):
                        state["monitor_index"] = max(1, min(8, msg["monitor_index"]))
                    if "paused" in msg:
                        state["paused"] = bool(msg["paused"])
                elif mtype == "mouse":
                    perform_mouse_action(
                        str(msg.get("action") or "click"),
                        int(msg.get("x") or 0),
                        int(msg.get("y") or 0),
                        int(msg.get("delta") or 0),
                        count=int(msg.get("count") or 1),
                        interval_ms=int(msg.get("interval_ms") or 55),
                        to_x=int(msg["to_x"]) if msg.get("to_x") is not None else None,
                        to_y=int(msg["to_y"]) if msg.get("to_y") is not None else None,
                    )
                elif mtype == "text":
                    type_unicode_text(str(msg.get("text") or ""))
                elif mtype == "hotkey":
                    try:
                        send_hotkey(str(msg.get("hotkey") or ""))
                    except ValueError:
                        pass
                elif mtype == "esc":
                    emergency_esc()
        except WebSocketDisconnect:
            stop_event.set()
        except Exception:
            stop_event.set()

    async def streamer() -> None:
        loop = asyncio.get_running_loop()
        tick = 0
        try:
            while not stop_event.is_set():
                if state["paused"]:
                    await asyncio.sleep(0.25)
                    continue
                frame = await loop.run_in_executor(
                    None,
                    capture_screen_frame,
                    state["monitor_index"],
                    state["preset"],
                )
                meta = {
                    "type": "frame_meta",
                    "width": frame.width,
                    "height": frame.height,
                    "monitor_left": frame.monitor_left,
                    "monitor_top": frame.monitor_top,
                    "monitor_width": frame.monitor_width,
                    "monitor_height": frame.monitor_height,
                    "screen_locked": frame.screen_locked,
                }
                await websocket.send_json(meta)
                if not frame.screen_locked and frame.jpeg_bytes:
                    await websocket.send_bytes(frame.jpeg_bytes)

                if tick % max(1, state["fps"] * 2) == 0:
                    telemetry = await loop.run_in_executor(None, get_system_telemetry)
                    await websocket.send_json({"type": "telemetry", "data": telemetry})
                tick += 1
                await asyncio.sleep(1.0 / max(1, state["fps"]))
        except Exception:
            stop_event.set()

    await asyncio.gather(receiver(), streamer())


# ---------------------------------------------------------------------------
# Static PWA Hosting
# ---------------------------------------------------------------------------

if (FRONTEND_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="assets")


@app.get("/{full_path:path}")
def serve_spa(full_path: str) -> Response:
    if full_path.startswith("api/") or full_path.startswith("ws/"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    candidate = (FRONTEND_DIST / full_path).resolve()
    if FRONTEND_DIST.is_dir() and candidate.is_file() and str(candidate).startswith(str(FRONTEND_DIST.resolve())):
        if full_path == "manifest.json":
            return FileResponse(
                candidate,
                media_type="application/manifest+json",
                headers={"Cache-Control": "no-cache"},
            )
        if full_path == "sw.js":
            return FileResponse(
                candidate,
                media_type="application/javascript",
                headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
            )
        return FileResponse(candidate)
    index_file = FRONTEND_DIST / "index.html"
    if index_file.is_file():
        return FileResponse(index_file)
    return HTMLResponse(
        content="<h3>AgyPocket 后端已就绪</h3><p>前端静态资源尚未构建（请先在 frontend 目录执行 npm run build）。</p>",
        status_code=200,
    )
