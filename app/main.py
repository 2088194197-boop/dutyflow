from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from .api import audit, health, incidents, notifications, webhooks
from .audit import append_audit, verify_audit_chain
from .auth import (
    auth_config_issue,
    password_fingerprint,
    safe_next,
    verify_password,
)
from .config import get_settings
from .db import get_db
from .models import Alert, AuditLog, Incident, IncidentEvent
from .services.incident_actions import (
    IncidentNotFound,
    TransitionConflict,
    acknowledge_incident,
    normalize_note,
    resolve_incident,
)
from .sessions import (
    SESSION_COOKIE,
    SessionStoreError,
    get_session_store,
)
from .timeutil import utcnow

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

PUBLIC_EXACT_PATHS = {
    "/login",
    "/logout",
    "/healthz",
    "/readyz",
    "/favicon.ico",
    "/docs",
    "/redoc",
    "/openapi.json",
}
PUBLIC_PREFIXES = ("/api/v1/webhooks/", "/static/")
FORM_MAX_BYTES = 16 * 1024

AUDIT_ACTION_LABELS = {
    "auth.login": "登录控制台",
    "auth.logout": "退出控制台",
    "incident.created": "事故建档",
    "incident.acknowledged": "确认接手",
    "incident.resolved": "标记恢复",
    "alert.resolved": "告警恢复",
}
EVENT_TYPE_LABELS = {
    "incident_created": "事故建档",
    "alert_received": "收到告警",
    "incident_acknowledged": "确认接手",
    "incident_resolved": "事故恢复",
    "alert_resolved": "告警恢复",
}
NOTICE_MESSAGES = {
    "acked": {
        "tone": "ok",
        "title": "已确认接手",
        "text": "事故已进入处理中，首次响应时间与操作者已写入时间线和审计链。",
    },
    "resolved": {
        "tone": "ok",
        "title": "已标记恢复",
        "text": "事故已闭环，恢复时间与全程用时已写入时间线、审计链，并发送通知事件。",
    },
    "already_acknowledged": {
        "tone": "warn",
        "title": "事故已被确认接手",
        "text": "当前状态是处理中，无需重复确认；可以直接标记恢复。",
    },
    "already_resolved": {
        "tone": "warn",
        "title": "事故已闭环",
        "text": "该事故已标记恢复，不能再次确认或恢复。",
    },
}


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("DutyFlow starting: env=%s app=%s", settings.environment, settings.app_name)
    issue = auth_config_issue(settings)
    if issue:
        logger.warning("console login is not available: %s", issue)
    yield


app = FastAPI(
    title="DutyFlow",
    version="0.3.0",
    description="面向金融值班的可执行 Runbook 与应急审计平台（M2：真实告警闭环与值班状态机）",
    lifespan=lifespan,
)

app.include_router(health.router)
app.include_router(webhooks.router)
app.include_router(incidents.router)
app.include_router(notifications.router)
app.include_router(audit.router)

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["dt"] = lambda value: (
    "—" if value is None else value.strftime("%Y-%m-%d %H:%M:%S")
)
templates.env.filters["dt_iso"] = lambda value: (
    "" if value is None else value.strftime("%Y-%m-%dT%H:%M:%SZ")
)
templates.env.filters["dt_short"] = lambda value: (
    "—" if value is None else value.strftime("%m-%d %H:%M")
)
templates.env.filters["dt_time"] = lambda value: (
    "—" if value is None else value.strftime("%H:%M:%S")
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_public(path: str) -> bool:
    return path in PUBLIC_EXACT_PATHS or path.startswith(PUBLIC_PREFIXES)


def _client_ip(request: Request) -> str:
    raw = (
        request.headers.get("x-real-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0]
        or (request.client.host if request.client else "")
        or ""
    )
    return raw.strip()[:64] or "unknown"


def _user_agent(request: Request) -> str:
    return (request.headers.get("user-agent") or "")[:120]


def _resolve_session(request: Request) -> Optional[str]:
    """Return the authenticated username or None. Fails closed on store errors."""
    issue = auth_config_issue(settings)
    if issue:
        return None
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return None
    expected_user = settings.admin_username
    expected_fp = password_fingerprint(settings.admin_password_hash)
    try:
        return get_session_store().resolve(sid, expected_user, expected_fp)
    except Exception:  # never let a store hiccup turn into an authenticated request
        logger.exception("session resolution failed")
        return None


def _client_hint(request: Request) -> str:
    """Browsers navigating to a protected page should land on the login form."""
    if request.url.path.startswith("/api/"):
        return "api"
    accept = request.headers.get("accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return "api"
    return "page"


def _apply_security_headers(request: Request, response: Response) -> None:
    path = request.url.path
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if not (path.startswith("/docs") or path.startswith("/redoc")):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; font-src 'self'; connect-src 'self'"
        )
    if path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=3600"
    else:
        response.headers["Cache-Control"] = "no-store"


@app.middleware("http")
async def auth_and_security_middleware(request: Request, call_next):
    path = request.url.path
    request.state.user = None
    if not _is_public(path):
        user = _resolve_session(request)
        if user is None:
            target = path
            if request.url.query:
                target += "?" + request.url.query
            if _client_hint(request) == "api":
                response = JSONResponse(
                    status_code=401,
                    content={"detail": "authentication required"},
                )
            else:
                destination = "/login"
                if target != "/":
                    destination += "?next=" + quote(target, safe="")
                response = RedirectResponse(url=destination, status_code=303)
            _apply_security_headers(request, response)
            return response
        request.state.user = user
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("unhandled error while serving %s", path)
        response = JSONResponse(status_code=500, content={"detail": "internal server error"})
    _apply_security_headers(request, response)
    return response


# ---------------------------------------------------------------------------
# Login / logout
# ---------------------------------------------------------------------------


def _render_login(
    request: Request,
    *,
    error: Optional[str] = None,
    config_error: Optional[str] = None,
    username: str = "",
    next_path: str = "/",
    status_code: int = 200,
):
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "error": error,
            "config_error": config_error,
            "username": username,
            "next_path": next_path,
            "app_name": settings.app_name,
            "environment": settings.environment,
            "year": utcnow().year,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


async def _read_form(request: Request) -> Optional[dict]:
    content_type = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" not in content_type:
        return None
    try:
        body = await request.body()
    except Exception:
        return None
    if len(body) > FORM_MAX_BYTES:
        raise HTTPException(status_code=413, detail="form too large")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return {key: values[-1] for key, values in parse_qs(text, keep_blank_values=True).items()}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    target = safe_next(next)
    if _resolve_session(request) is not None:
        return RedirectResponse(url=target, status_code=303)
    return _render_login(
        request,
        config_error=auth_config_issue(settings),
        next_path=target,
    )


@app.post("/login")
async def login_submit(request: Request, db: Session = Depends(get_db)):
    form = await _read_form(request)
    if form is None:
        return _render_login(
            request,
            error="请求格式不正确，请刷新登录页后重试。",
            next_path="/",
            status_code=400,
        )
    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    target = safe_next(form.get("next") or request.query_params.get("next"))

    issue = auth_config_issue(settings)
    if issue is not None:
        logger.error("login rejected: %s", issue)
        return _render_login(
            request,
            error="登录暂不可用：管理员凭据尚未配置，请联系部署者检查 ADMIN_USERNAME / ADMIN_PASSWORD_HASH。",
            config_error=issue,
            username=username[:128],
            next_path=target,
            status_code=503,
        )

    expected_user = settings.admin_username
    expected_hash = settings.admin_password_hash
    valid = (
        bool(username)
        and len(username) <= 128
        and len(password) <= 256
        and username == expected_user
        and verify_password(password, expected_hash)
    )
    if not valid:
        logger.warning("login failed for username=%r ip=%s", username[:64], _client_ip(request))
        return _render_login(
            request,
            error="账号或密码不正确，请重新输入。",
            username=username[:128],
            next_path=target,
            status_code=401,
        )

    ttl = settings.session_ttl_seconds
    try:
        sid = get_session_store().create(
            expected_user, password_fingerprint(expected_hash), ttl
        )
    except SessionStoreError:
        logger.exception("login failed: session store unavailable")
        return _render_login(
            request,
            error="会话服务暂不可用，请稍后重试。",
            username=username,
            next_path=target,
            status_code=503,
        )
    except Exception:
        logger.exception("login failed: unexpected session store error")
        return _render_login(
            request,
            error="会话服务暂不可用，请稍后重试。",
            username=username,
            next_path=target,
            status_code=503,
        )

    try:
        append_audit(
            db,
            action="auth.login",
            actor=f"user:{expected_user}"[:64],
            payload={
                "username": expected_user,
                "ip": _client_ip(request),
                "user_agent": _user_agent(request),
            },
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("login failed: audit append failed")
        try:
            get_session_store().revoke(sid)
        except Exception:
            logger.exception("failed to revoke session after audit failure")
        return _render_login(
            request,
            error="登录审计写入失败，本次登录已取消，请稍后重试。",
            username=username,
            next_path=target,
            status_code=503,
        )

    response = RedirectResponse(url=target, status_code=303)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=sid,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    return response


@app.get("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    sid = request.cookies.get(SESSION_COOKIE)
    user = _resolve_session(request)
    if sid:
        try:
            get_session_store().revoke(sid)
        except Exception:
            logger.exception("logout: session revoke failed")
    if user is not None:
        try:
            append_audit(
                db,
                action="auth.logout",
                actor=f"user:{user}"[:64],
                payload={"username": user, "ip": _client_ip(request)},
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("logout: audit append failed")
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(key=SESSION_COOKIE, path="/")
    return response


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return RedirectResponse(url="/static/favicon.svg", status_code=307)


# ---------------------------------------------------------------------------
# Console pages
# ---------------------------------------------------------------------------


def _console_context(request: Request) -> dict:
    now = utcnow()
    weekday = "一二三四五六日"[now.weekday()]
    return {
        "user": getattr(request.state, "user", None),
        "app_name": settings.app_name,
        "environment": settings.environment,
        "active_nav": "console",
        "now": now,
        "today_label": f"{now.year} 年 {now.month} 月 {now.day} 日 · 周{weekday}",
    }


def _format_duration(start, end) -> str:
    """Human-readable duration between two naive UTC datetimes."""
    if start is None:
        return "—"
    finish = end or utcnow()
    seconds = max(0, int((finish - start).total_seconds()))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, _ = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 小时" if hours else f"{days} 天"


async def _handle_incident_action(
    incident_id: int, request: Request, db: Session, action: str
) -> RedirectResponse:
    """控制台表单处置入口：确认接手 / 标记恢复，处理完 303 回详情页。"""
    form = await _read_form(request)
    note = normalize_note((form or {}).get("note"))
    user = getattr(request.state, "user", None) or "unknown"
    actor = f"user:{user}"[:64]
    fn = acknowledge_incident if action == "acknowledge" else resolve_incident
    try:
        fn(db, incident_id, actor=actor, note=note, ip=_client_ip(request))
    except IncidentNotFound as exc:
        raise HTTPException(status_code=404, detail="incident not found") from exc
    except TransitionConflict as exc:
        return RedirectResponse(
            url=f"/incidents/{incident_id}?notice={exc.code}", status_code=303
        )
    notice = "acked" if action == "acknowledge" else "resolved"
    return RedirectResponse(
        url=f"/incidents/{incident_id}?notice={notice}", status_code=303
    )


@app.post("/incidents/{incident_id}/acknowledge")
async def incident_acknowledge_submit(
    incident_id: int, request: Request, db: Session = Depends(get_db)
):
    return await _handle_incident_action(incident_id, request, db, "acknowledge")


@app.post("/incidents/{incident_id}/resolve")
async def incident_resolve_submit(
    incident_id: int, request: Request, db: Session = Depends(get_db)
):
    return await _handle_incident_action(incident_id, request, db, "resolve")


@app.get("/", response_class=HTMLResponse)
def console(request: Request, db: Session = Depends(get_db)):
    rows = list(
        db.execute(
            select(Incident).order_by(Incident.created_at.desc(), Incident.id.desc()).limit(100)
        )
        .scalars()
        .all()
    )
    status_rows = db.execute(
        select(Incident.status, func.count(Incident.id)).group_by(Incident.status)
    ).all()
    severity_rows = db.execute(
        select(Incident.severity, func.count(Incident.id)).group_by(Incident.severity)
    ).all()
    service_rows = db.execute(
        select(Incident.service, func.count(Incident.id))
        .where(Incident.service.is_not(None))
        .group_by(Incident.service)
        .order_by(func.count(Incident.id).desc(), Incident.service.asc())
        .limit(6)
    ).all()
    status_counts = {str(key): int(count) for key, count in status_rows}
    severity_counts = {str(key): int(count) for key, count in severity_rows}
    service_counts = [(str(key), int(count)) for key, count in service_rows]
    total = sum(status_counts.values())
    audit_valid, audit_entries, broken_at, broken_reason = verify_audit_chain(db)
    recent_audit = list(
        db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(6)).scalars().all()
    )
    latest_audit = (
        db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(1))
        .scalars()
        .first()
    )
    context = _console_context(request)
    context.update(
        {
            "incidents": rows,
            "status_counts": status_counts,
            "severity_counts": severity_counts,
            "service_counts": service_counts,
            "total": total,
            "audit_valid": audit_valid,
            "audit_entries": audit_entries,
            "broken_at": broken_at,
            "broken_reason": broken_reason,
            "recent_audit": recent_audit,
            "audit_action_labels": AUDIT_ACTION_LABELS,
            "latest_audit": latest_audit,
        }
    )
    return templates.TemplateResponse(request=request, name="index.html", context=context)


@app.get("/incidents/{incident_id}", response_class=HTMLResponse)
def incident_page(
    incident_id: int,
    request: Request,
    notice: str = "",
    db: Session = Depends(get_db),
):
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="incident not found")
    alerts = list(
        db.execute(
            select(Alert).where(Alert.incident_id == incident_id).order_by(Alert.id.asc())
        )
        .scalars()
        .all()
    )
    events = list(
        db.execute(
            select(IncidentEvent)
            .where(IncidentEvent.incident_id == incident_id)
            .order_by(IncidentEvent.id.asc())
        )
        .scalars()
        .all()
    )
    audit_rows = list(
        db.execute(
            select(AuditLog)
            .where(AuditLog.incident_id == incident_id)
            .order_by(AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    audit_valid, audit_entries, broken_at, broken_reason = verify_audit_chain(db)
    latest_audit = (
        db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(1))
        .scalars()
        .first()
    )
    duration_label = _format_duration(incident.created_at, incident.resolved_at)
    lifecycle_label = (
        f"已恢复 · 用时 {duration_label}"
        if incident.resolved_at is not None
        else f"持续中 · 已 {duration_label}"
    )
    context = _console_context(request)
    context.update(
        {
            "active_nav": "console",
            "incident": incident,
            "alerts": alerts,
            "events": events,
            "audit_rows": audit_rows,
            "audit_valid": audit_valid,
            "audit_entries": audit_entries,
            "broken_at": broken_at,
            "broken_reason": broken_reason,
            "audit_action_labels": AUDIT_ACTION_LABELS,
            "event_type_labels": EVENT_TYPE_LABELS,
            "latest_audit": latest_audit,
            "duration_label": duration_label,
            "lifecycle_label": lifecycle_label,
            "notice": NOTICE_MESSAGES.get(notice),
        }
    )
    return templates.TemplateResponse(request=request, name="incident.html", context=context)


@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    accept = request.headers.get("accept", "")
    if exc.status_code == 404 and "text/html" in accept and not request.url.path.startswith("/api/"):
        try:
            context = _console_context(request)
            context.update(
                {
                    "code": "404",
                    "title": "页面不存在",
                    "message": "你访问的路径没有对应的页面，可能是链接写错了，或者记录已被移除。",
                }
            )
            return templates.TemplateResponse(
                request=request,
                name="error.html",
                context=context,
                status_code=404,
            )
        except Exception:
            logger.exception("failed to render 404 page")
    return await http_exception_handler(request, exc)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
