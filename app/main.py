from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from .api import (
    audit,
    config as config_api,
    health,
    incidents,
    notifications,
    replay as replay_api,
    runbooks as runbooks_api,
    webhooks,
)
from .audit import append_audit, verify_audit_chain
from .auth import safe_next
from .config import get_settings
from .db import SessionLocal, get_db
from .models import (
    Alert,
    AuditLog,
    EvidenceExport,
    Incident,
    IncidentEvent,
    IncidentPostmortem,
    RunbookRun,
)
from .runbooks import RunbookLoadError, evaluate_preconditions, get_runbooks
from .services.change_window import (
    OVERRIDE_MODE_LABELS,
    OVERRIDE_MODES,
    ChangeWindowError,
    clear_override,
    evaluate_change_window,
    list_overrides,
    set_override,
)
from .services.incident_actions import (
    IncidentNotFound,
    TransitionConflict,
    acknowledge_incident,
    normalize_note,
    resolve_incident,
)
from .services.postmortem import (
    FIELD_LABELS,
    PostmortemError,
    missing_fields,
    missing_labels,
    postmortem_to_dict,
    upsert_postmortem,
)
from .services.replay import build_replay
from .services.runbook_workflow import (
    HISTORY_STATUSES,
    RISK_LABELS,
    RISK_TONES,
    STATUS_APPROVED,
    STATUS_EXECUTION_REQUESTED,
    STATUS_EXECUTING,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_LABELS,
    STATUS_PENDING_APPROVAL,
    STATUS_PLANNED,
    STATUS_REJECTED,
    STATUS_ROLLED_BACK,
    STATUS_SUCCEEDED,
    STATUS_TONES,
    STATUS_VERIFYING,
    RunbookError,
    approve_run,
    evaluate_for_incident,
    execute_run,
    expire_stale_runs,
    plan_run,
    reject_run,
    request_approval,
    run_to_dict,
)
from .services.users import (
    ROLE_ADMIN,
    ROLE_APPROVER,
    ROLE_REQUESTER,
    Principal,
    authenticate,
    login_is_configured,
    permissions_for,
    resolve_session,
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
NO_PERMISSIONS = {"operate": False, "plan": False, "approve": False, "override": False}

AUDIT_ACTION_LABELS = {
    "auth.login": "登录控制台",
    "auth.logout": "退出控制台",
    "incident.created": "事故建档",
    "incident.acknowledged": "确认接手",
    "incident.resolved": "标记恢复",
    "alert.resolved": "告警恢复",
    "runbook.planned": "生成处置计划",
    "approval.requested": "提交审批",
    "approval.approved": "审批通过",
    "approval.rejected": "审批驳回",
    "runbook.execution_requested": "请求执行",
    "runbook.execution_started": "执行器开始执行",
    "runbook.execution_succeeded": "执行完成并通过验证",
    "runbook.execution_failed": "执行失败",
    "runbook.rollback_started": "开始回滚止损",
    "runbook.execution_rolled_back": "已自动回滚止损",
    "runbook.expired": "计划过期",
    "config.change_window_override": "设置冻结覆盖",
    "config.change_window_clear": "清除冻结覆盖",
    "postmortem.updated": "更新复盘",
    "evidence.exported": "导出证据包",
}
EVENT_TYPE_LABELS = {
    "incident_created": "事故建档",
    "alert_received": "收到告警",
    "incident_acknowledged": "确认接手",
    "incident_resolved": "事故恢复",
    "alert_resolved": "告警恢复",
    "runbook_planned": "生成处置计划",
    "runbook_approval_requested": "提交四眼审批",
    "runbook_approval_recorded": "审批通过",
    "runbook_approved": "四眼审批通过",
    "runbook_rejected": "审批驳回",
    "runbook_execution_requested": "请求执行",
    "runbook_execution_started": "开始执行",
    "runbook_execution_succeeded": "执行完成",
    "runbook_execution_failed": "执行失败",
    "runbook_rollback_started": "开始回滚止损",
    "runbook_rollback_succeeded": "回滚止损完成",
    "runbook_rollback_failed": "回滚止损失败",
    "runbook_execution_rolled_back": "已回滚止损",
    "runbook_expired": "计划过期",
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
    "plan_created": {
        "tone": "ok",
        "title": "已生成处置计划",
        "text": "dry-run 计划已写入事故时间线与审计链，尚未执行任何变更；下一步提交四眼审批。",
    },
    "approval_requested": {
        "tone": "ok",
        "title": "已提交四眼审批",
        "text": "审批窗口已开启；需两名审批人独立通过，申请人不能自审。",
    },
    "break_glass": {
        "tone": "warn",
        "title": "已提交 break-glass 审批",
        "text": "当前处于交易时段冻结，本次申请已记录 break-glass 理由，仍需两名审批人独立通过。",
    },
    "approval_recorded": {
        "tone": "ok",
        "title": "审批已记录",
        "text": "还差一票，达到法定人数后计划才会获准执行。",
    },
    "runbook_approved": {
        "tone": "ok",
        "title": "四眼审批通过",
        "text": "计划已获准执行，请在执行窗口内发起执行请求。",
    },
    "runbook_rejected": {
        "tone": "warn",
        "title": "处置计划已驳回",
        "text": "本次计划不会执行；可在事故页重新生成计划后再次发起审批。",
    },
    "execution_requested": {
        "tone": "ok",
        "title": "执行请求已记录",
        "text": "计划进入待执行队列；执行器将按已审批计划执行并回写验证结果，本页会自动刷新执行进度。",
    },
    "override_saved": {
        "tone": "ok",
        "title": "冻结覆盖已保存",
        "text": "新的冻结策略已生效，并写入审计链。",
    },
    "override_cleared": {
        "tone": "ok",
        "title": "冻结覆盖已清除",
        "text": "该日期已恢复按交易时段自动判断。",
    },
    "override_missing": {
        "tone": "warn",
        "title": "未找到覆盖记录",
        "text": "该日期当前没有人工覆盖，无需清除。",
    },
    "already_requested": {
        "tone": "warn",
        "title": "已提交过审批",
        "text": "该计划正在等待审批，无需重复提交。",
    },
    "invalid_state": {
        "tone": "err",
        "title": "当前状态不允许该操作",
        "text": "请刷新页面查看计划的最新状态。",
    },
    "approval_expired": {
        "tone": "err",
        "title": "审批窗口已过期",
        "text": "本次计划已过期，请回到事故页重新生成计划并重新发起审批。",
    },
    "not_pending_approval": {
        "tone": "warn",
        "title": "计划不在待审批状态",
        "text": "可能已被其他审批人处理或已过期，请刷新页面查看最新状态。",
    },
    "self_approval_forbidden": {
        "tone": "err",
        "title": "不能审批自己发起的计划",
        "text": "四眼审批要求申请人与审批人相互独立，请由另一位审批人处理。",
    },
    "duplicate_approval": {
        "tone": "warn",
        "title": "你已对该计划投过票",
        "text": "每位审批人只能投一票，请等待其他审批人处理。",
    },
    "approval_required": {
        "tone": "warn",
        "title": "尚未获得审批",
        "text": "计划必须通过四眼审批后才能请求执行。",
    },
    "freeze_blocked": {
        "tone": "err",
        "title": "当前处于交易时段冻结",
        "text": "destructive 操作在冻结窗口内被阻止；如需在冻结期执行，请在提交审批时填写 break-glass 理由。",
    },
    "break_glass_reason_required": {
        "tone": "err",
        "title": "缺少 break-glass 理由",
        "text": "交易时段冻结内提交 destructive 计划的审批，必须写明紧急理由。",
    },
    "runbook_changed": {
        "tone": "err",
        "title": "Runbook 已发生变更",
        "text": "磁盘上的定义与计划快照不一致，请回到事故页重新生成计划。",
    },
    "runbook_unavailable": {
        "tone": "err",
        "title": "Runbook 暂不可用",
        "text": "Runbook 文件缺失或校验失败，请联系管理员检查。",
    },
    "runbook_not_found": {
        "tone": "err",
        "title": "未找到 Runbook",
        "text": "该预案可能已被移除，请回到预案库确认。",
    },
    "precondition_failed": {
        "tone": "err",
        "title": "前置条件未满足",
        "text": "当前事故不满足该预案的前置条件，无法生成计划。",
    },
    "incident_not_found": {
        "tone": "err",
        "title": "事故不存在",
        "text": "事故记录可能已被移除。",
    },
    "forbidden_role": {
        "tone": "err",
        "title": "当前角色无权执行该操作",
        "text": "请使用具备对应权限的账号（值班员 / 审批人 / 管理员）。",
    },
    "override_invalid": {
        "tone": "err",
        "title": "冻结覆盖参数不合法",
        "text": "请检查日期与模式后重试。",
    },
    "postmortem_saved": {
        "tone": "ok",
        "title": "复盘已保存",
        "text": "人工复盘字段已写入复盘记录，并追加 postmortem.updated 审计；缺项会在 Markdown 与证据包中标记为「待补充」。",
    },
    "postmortem_invalid": {
        "tone": "err",
        "title": "复盘保存失败",
        "text": "字段内容不合法（例如超出长度限制），请检查后重试。",
    },
}


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("DutyFlow starting: env=%s app=%s", settings.environment, settings.app_name)
    if not login_is_configured(SessionLocal()):
        logger.warning("console login has no active accounts; run scripts/seed_users.py or configure ADMIN_USERNAME/ADMIN_PASSWORD_HASH")
    yield


app = FastAPI(
    title="DutyFlow",
    version="0.6.0",
    description="面向金融值班的可执行 Runbook 与应急审计平台（M5：事故回放、复盘生成与证据包导出）",
    lifespan=lifespan,
)

app.include_router(health.router)
app.include_router(webhooks.router)
app.include_router(incidents.router)
app.include_router(notifications.router)
app.include_router(audit.router)
app.include_router(runbooks_api.router)
app.include_router(config_api.router)
app.include_router(replay_api.router)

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


def _fmt_iso(value: Any, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if not value:
        return "—"
    raw = str(value).strip()
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    return moment.strftime(fmt)


templates.env.filters["iso_dt"] = lambda value: _fmt_iso(value, "%Y-%m-%d %H:%M:%S")
templates.env.filters["iso_time"] = lambda value: _fmt_iso(value, "%H:%M:%S")
templates.env.filters["iso_date"] = lambda value: _fmt_iso(value, "%Y-%m-%d")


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


def _principal(request: Request) -> Optional[Principal]:
    return getattr(request.state, "principal", None)


def _perms(request: Request) -> Dict[str, bool]:
    principal = _principal(request)
    if principal is None:
        return dict(NO_PERMISSIONS)
    return permissions_for(principal.role)


def _resolve_session(request: Request) -> Optional[Principal]:
    """Return the authenticated principal or None. Fails closed on store/DB errors."""
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return None
    db = SessionLocal()
    try:
        return resolve_session(db, sid)
    except Exception:  # never let a store hiccup turn into an authenticated request
        logger.exception("session resolution failed")
        return None
    finally:
        db.close()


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
    request.state.role = ""
    request.state.display_name = ""
    request.state.principal = None
    if not _is_public(path):
        principal = _resolve_session(request)
        if principal is None:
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
        request.state.user = principal.username
        request.state.role = principal.role
        request.state.display_name = principal.display_name
        request.state.principal = principal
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
def login_page(request: Request, next: str = "/", db: Session = Depends(get_db)):
    target = safe_next(next)
    if _resolve_session(request) is not None:
        return RedirectResponse(url=target, status_code=303)
    config_error = None
    if not login_is_configured(db):
        config_error = (
            "尚未创建任何可登录账号：请先执行 python3 scripts/seed_users.py（或配置 "
            "ADMIN_USERNAME / ADMIN_PASSWORD_HASH）后重启应用。"
        )
    return _render_login(request, config_error=config_error, next_path=target)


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

    if not login_is_configured(db):
        logger.error("login rejected: no active console account is configured")
        return _render_login(
            request,
            error="登录暂不可用：尚未创建控制台账号，请联系管理员执行 seed_users.py 或检查 ADMIN 配置。",
            config_error="登录未配置",
            username=username[:128],
            next_path=target,
            status_code=503,
        )

    principal = None
    fingerprint = ""
    if username and len(username) <= 128 and len(password) <= 256:
        try:
            found = authenticate(db, username, password)
        except Exception:
            logger.exception("login failed: account lookup error")
            found = None
        if found is not None:
            principal, fingerprint = found
    if principal is None:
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
        sid = get_session_store().create(principal.username, fingerprint, ttl)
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
            actor=principal.actor,
            payload={
                "username": principal.username,
                "role": principal.role,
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
    # /logout 在公开白名单里（未登录访问也只回 303），中间件不会解析会话；
    # 这里在 revoke 之前主动解析一次，才能把退出行为写入审计链。
    principal = _principal(request) or _resolve_session(request)
    if sid:
        try:
            get_session_store().revoke(sid)
        except Exception:
            logger.exception("logout: session revoke failed")
    if principal is not None:
        try:
            append_audit(
                db,
                action="auth.logout",
                actor=principal.actor,
                payload={
                    "username": principal.username,
                    "role": principal.role,
                    "ip": _client_ip(request),
                },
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
# Console context / helpers
# ---------------------------------------------------------------------------


def _console_context(request: Request, db: Optional[Session] = None) -> dict:
    principal = _principal(request)
    now = utcnow()
    weekday = "一二三四五六日"[now.weekday()]
    perms = permissions_for(principal.role) if principal is not None else dict(NO_PERMISSIONS)
    context = {
        "user": principal.username if principal is not None else None,
        "display_name": principal.display_name if principal is not None else "",
        "role": principal.role if principal is not None else "",
        "role_label": principal.role_label if principal is not None else "",
        "permissions": perms,
        "app_name": settings.app_name,
        "environment": settings.environment,
        "active_nav": "console",
        "now": now,
        "today_label": f"{now.year} 年 {now.month} 月 {now.day} 日 · 周{weekday}",
        "pending_approvals_count": 0,
        "change_window": None,
        "quorum": settings.approval_quorum,
        "ttl_minutes": settings.approval_ttl_seconds // 60,
    }
    if db is not None:
        try:
            expire_stale_runs(db)
            context["pending_approvals_count"] = int(
                db.execute(
                    select(func.count(RunbookRun.id)).where(
                        RunbookRun.status == STATUS_PENDING_APPROVAL
                    )
                ).scalar_one()
            )
            context["change_window"] = evaluate_change_window(db)
        except Exception:
            logger.exception("failed to build console context")
    return context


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


def _notice(code: str) -> Optional[dict]:
    if not code:
        return None
    return NOTICE_MESSAGES.get(code)


def _can_for(principal: Optional[Principal], run: Dict[str, Any]) -> Dict[str, bool]:
    """页面按钮可见性：与 /api/v1/runbook-runs 的 can 语义保持一致。"""
    perms = permissions_for(principal.role) if principal is not None else dict(NO_PERMISSIONS)
    actor = principal.actor if principal is not None else ""
    is_owner = actor in (run.get("requested_by"), run.get("created_by"))
    voted = any(item.get("approver") == actor for item in (run.get("approvals") or []))
    status = run.get("status")
    return {
        "request_approval": bool(perms.get("plan") and status == STATUS_PLANNED),
        "approve": bool(
            perms.get("approve") and status == STATUS_PENDING_APPROVAL and not is_owner and not voted
        ),
        "reject": bool(
            perms.get("approve") and status == STATUS_PENDING_APPROVAL and not is_owner and not voted
        ),
        "execute": bool(perms.get("operate") and status == STATUS_APPROVED),
    }


def _run_view(db: Session, principal: Optional[Principal], run: RunbookRun) -> Dict[str, Any]:
    data = run_to_dict(db, run)
    actor = principal.actor if principal is not None else ""
    data["can"] = _can_for(principal, data)
    data["is_owner"] = actor in (run.requested_by, run.created_by)
    data["voted"] = any(item.get("approver") == actor for item in data.get("approvals") or [])
    return data


def _clean_reason(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    cleaned = str(value).strip()
    return cleaned[:300] if cleaned else None


def _run_error_redirect(run_id: int, exc: RunbookError) -> RedirectResponse:
    if exc.code == "runbook_run_not_found":
        raise HTTPException(status_code=404, detail="runbook run not found")
    logger.warning("runbook workflow rejected: %s", exc.detail())
    return RedirectResponse(url=f"/runbook-runs/{run_id}?notice={exc.code}", status_code=303)


# ---------------------------------------------------------------------------
# Incident actions
# ---------------------------------------------------------------------------


async def _handle_incident_action(
    incident_id: int, request: Request, db: Session, action: str
) -> RedirectResponse:
    """控制台表单处置入口：确认接手 / 标记恢复，处理完 303 回详情页。"""
    principal = _principal(request)
    if principal is None or not _perms(request).get("operate"):
        return RedirectResponse(
            url=f"/incidents/{incident_id}?notice=forbidden_role", status_code=303
        )
    form = await _read_form(request)
    note = normalize_note((form or {}).get("note"))
    fn = acknowledge_incident if action == "acknowledge" else resolve_incident
    try:
        fn(db, incident_id, actor=principal.actor, note=note, ip=_client_ip(request))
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


# ---------------------------------------------------------------------------
# M5 replay / postmortem / evidence pages
# ---------------------------------------------------------------------------


@app.get("/replay", response_class=HTMLResponse)
def replay_index_page(request: Request, notice: str = "", db: Session = Depends(get_db)):
    """复盘台账：事故列表 + 复盘进度 + 最近证据包导出。"""
    incidents = list(
        db.execute(
            select(Incident).order_by(Incident.created_at.desc(), Incident.id.desc()).limit(60)
        )
        .scalars()
        .all()
    )
    pm_map = {
        row.incident_id: row
        for row in db.execute(select(IncidentPostmortem)).scalars().all()
    }
    export_rows = list(
        db.execute(select(EvidenceExport).order_by(EvidenceExport.id.desc()).limit(400))
        .scalars()
        .all()
    )
    latest_export = {}
    export_count = {}
    for row in export_rows:
        export_count[row.incident_id] = export_count.get(row.incident_id, 0) + 1
        if row.incident_id not in latest_export:
            latest_export[row.incident_id] = row
    rows = []
    done = 0
    partial = 0
    for inc in incidents:
        data = postmortem_to_dict(pm_map.get(inc.id))
        miss = missing_fields(data)
        if data["has_record"] and not miss:
            state, label, tone = "done", "已完成", "ok"
            done += 1
        elif data["has_record"]:
            state, label, tone = "partial", "待补充 " + str(len(miss)) + " 项", "warn"
            partial += 1
        else:
            state, label, tone = "missing", "未填写", "neutral"
        rows.append(
            {
                "incident": inc,
                "postmortem_state": state,
                "postmortem_label": label,
                "postmortem_tone": tone,
                "missing_labels": missing_labels(data),
                "export": latest_export.get(inc.id),
                "export_count": export_count.get(inc.id, 0),
                "duration_label": _format_duration(inc.created_at, inc.resolved_at),
            }
        )
    audit_valid, audit_entries, broken_at, broken_reason = verify_audit_chain(db)
    context = _console_context(request, db)
    context.update(
        {
            "active_nav": "replay",
            "rows": rows,
            "incident_total": len(rows),
            "postmortem_done": done,
            "postmortem_partial": partial,
            "postmortem_missing": len(rows) - done - partial,
            "exports_total": sum(export_count.values()),
            "audit_valid": audit_valid,
            "audit_entries": audit_entries,
            "broken_at": broken_at,
            "notice": _notice(notice),
        }
    )
    return templates.TemplateResponse(request=request, name="replay_index.html", context=context)


@app.get("/incidents/{incident_id}/replay", response_class=HTMLResponse)
def replay_page(
    incident_id: int,
    request: Request,
    notice: str = "",
    db: Session = Depends(get_db),
):
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="incident not found")
    expire_stale_runs(db)
    replay = build_replay(db, incident)
    context = _console_context(request, db)
    context.update(
        {
            "active_nav": "replay",
            "incident": incident,
            "replay": replay,
            "can_edit_postmortem": bool(_perms(request).get("operate")),
            "field_labels": FIELD_LABELS,
            "notice": _notice(notice),
        }
    )
    return templates.TemplateResponse(request=request, name="replay.html", context=context)


@app.post("/incidents/{incident_id}/postmortem")
async def incident_postmortem_submit(
    incident_id: int, request: Request, db: Session = Depends(get_db)
):
    """控制台复盘表单保存入口（值班员/管理员）；成功或失败都 303 回放页。"""
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="incident not found")
    principal = _principal(request)
    if principal is None or not _perms(request).get("operate"):
        return RedirectResponse(
            url=f"/incidents/{incident_id}/replay?notice=forbidden_role#postmortem",
            status_code=303,
        )
    form = await _read_form(request)
    values = {}
    for key in ("impact_note", "root_cause", "response_review", "action_items", "owner"):
        if key in form:
            values[key] = form.get(key, "")
    try:
        upsert_postmortem(
            db,
            incident_id,
            values=values,
            actor=principal.actor,
            ip=_client_ip(request),
        )
    except PostmortemError:
        logger.warning("postmortem save rejected for incident %s", incident_id)
        return RedirectResponse(
            url=f"/incidents/{incident_id}/replay?notice=postmortem_invalid#postmortem",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/incidents/{incident_id}/replay?notice=postmortem_saved#postmortem",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# Console pages
# ---------------------------------------------------------------------------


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
    context = _console_context(request, db)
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
    # M3: 可选处置预案与既有处置计划
    runbook_error: Optional[str] = None
    incident_runbooks = []
    try:
        runbooks = get_runbooks()
    except RunbookLoadError as exc:
        runbooks = {}
        runbook_error = str(exc)
    for runbook in runbooks.values():
        results = evaluate_for_incident(db, incident, runbook)
        data = runbook.to_dict()
        incident_runbooks.append(
            {
                "runbook": data,
                "preconditions": [item.to_dict() for item in results],
                "all_passed": all(item.passed for item in results),
                "risk_label": RISK_LABELS.get(data["risk"], data["risk"]),
                "risk_tone": RISK_TONES.get(data["risk"], "neutral"),
            }
        )
    run_rows = list(
        db.execute(
            select(RunbookRun)
            .where(RunbookRun.incident_id == incident_id)
            .order_by(RunbookRun.id.desc())
        )
        .scalars()
        .all()
    )
    principal = _principal(request)
    incident_runs = [_run_view(db, principal, item) for item in run_rows]
    context = _console_context(request, db)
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
            "notice": _notice(notice),
            "runbooks": incident_runbooks,
            "runbook_error": runbook_error,
            "incident_runs": incident_runs,
            "can_plan": bool(_perms(request).get("plan")),
        }
    )
    return templates.TemplateResponse(request=request, name="incident.html", context=context)


@app.get("/runbooks", response_class=HTMLResponse)
def runbooks_page(request: Request, notice: str = "", db: Session = Depends(get_db)):
    runbook_error: Optional[str] = None
    runbook_items = []
    try:
        for runbook in get_runbooks().values():
            data = runbook.to_dict()
            data["risk_label"] = RISK_LABELS.get(data["risk"], data["risk"])
            data["risk_tone"] = RISK_TONES.get(data["risk"], "neutral")
            data["pretty_json"] = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
            runbook_items.append(data)
    except RunbookLoadError as exc:
        runbook_error = str(exc)
    recent = list(
        db.execute(select(RunbookRun).order_by(RunbookRun.id.desc()).limit(12)).scalars().all()
    )
    principal = _principal(request)
    recent_runs = [_run_view(db, principal, run) for run in recent]
    context = _console_context(request, db)
    context.update(
        {
            "active_nav": "runbooks",
            "runbooks": runbook_items,
            "runbook_error": runbook_error,
            "recent_runs": recent_runs,
            "notice": _notice(notice),
        }
    )
    return templates.TemplateResponse(request=request, name="runbooks.html", context=context)


@app.get("/runbook-runs/{run_id}", response_class=HTMLResponse)
def runbook_run_page(
    run_id: int, request: Request, notice: str = "", db: Session = Depends(get_db)
):
    expire_stale_runs(db)
    run = db.get(RunbookRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="runbook run not found")
    principal = _principal(request)
    data = _run_view(db, principal, run)
    full = run_to_dict(db, run, include_snapshot=True)
    data["snapshot"] = full.get("snapshot")
    data["snapshot_pretty"] = (
        json.dumps(data["snapshot"], ensure_ascii=False, indent=2, sort_keys=True)
        if data.get("snapshot")
        else ""
    )
    data["can"] = _can_for(principal, data)
    incident = db.get(Incident, run.incident_id)
    all_events = list(
        db.execute(
            select(IncidentEvent)
            .where(IncidentEvent.incident_id == run.incident_id)
            .order_by(IncidentEvent.id.asc())
        )
        .scalars()
        .all()
    )
    related_events = [
        item
        for item in all_events
        if item.event_type.startswith("runbook_")
        and isinstance(item.payload_json, dict)
        and item.payload_json.get("run_no") == run.run_no
    ]
    all_audit = list(
        db.execute(
            select(AuditLog)
            .where(AuditLog.incident_id == run.incident_id)
            .order_by(AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    related_audit = [
        item
        for item in all_audit
        if isinstance(item.payload_json, dict) and item.payload_json.get("run_no") == run.run_no
    ]
    audit_valid, audit_entries, broken_at, broken_reason = verify_audit_chain(db)
    context = _console_context(request, db)
    context.update(
        {
            "active_nav": "runbooks",
            "incident": incident,
            "run": data,
            "can": data["can"],
            "is_owner": data["is_owner"],
            "voted": data["voted"],
            "related_events": related_events,
            "related_audit": related_audit,
            "audit_valid": audit_valid,
            "audit_entries": audit_entries,
            "broken_at": broken_at,
            "broken_reason": broken_reason,
            "audit_action_labels": AUDIT_ACTION_LABELS,
            "event_type_labels": EVENT_TYPE_LABELS,
            "notice": _notice(notice),
            "watch_url": f"/api/v1/runbook-runs/{run.id}" if data.get("execution_active") else "",
            "watch_interval": 3000,
        }
    )
    return templates.TemplateResponse(request=request, name="runbook_run.html", context=context)


@app.get("/approvals", response_class=HTMLResponse)
def approvals_page(request: Request, notice: str = "", db: Session = Depends(get_db)):
    principal = _principal(request)
    all_runs = list(
        db.execute(select(RunbookRun).order_by(RunbookRun.id.desc()).limit(200)).scalars().all()
    )
    rows = [_run_view(db, principal, run) for run in all_runs]
    pending = [row for row in rows if row["status"] == STATUS_PENDING_APPROVAL]
    approved = [row for row in rows if row["status"] == STATUS_APPROVED]
    queued = [
        row
        for row in rows
        if row["status"] in (STATUS_EXECUTION_REQUESTED, STATUS_EXECUTING, STATUS_VERIFYING)
    ]
    closed = [
        row
        for row in rows
        if row["status"]
        in (STATUS_REJECTED, STATUS_EXPIRED, STATUS_SUCCEEDED, STATUS_FAILED, STATUS_ROLLED_BACK)
    ]
    history = [row for row in rows if row["status"] in HISTORY_STATUSES][:12]
    overrides = list_overrides(db, days=14)
    context = _console_context(request, db)
    context.update(
        {
            "active_nav": "approvals",
            "pending_runs": pending,
            "approved_runs": approved,
            "queued_runs": queued,
            "closed_runs": closed,
            "history_runs": history,
            "overrides": overrides,
            "override_modes": OVERRIDE_MODES,
            "override_mode_labels": OVERRIDE_MODE_LABELS,
            "today_cst": (context.get("change_window").effective_date if context.get("change_window") else utcnow().strftime("%Y-%m-%d")),
            "notice": _notice(notice),
        }
    )
    return templates.TemplateResponse(request=request, name="approvals.html", context=context)


# ---------------------------------------------------------------------------
# Runbook / approval form actions (progressive enhancement over API)
# ---------------------------------------------------------------------------


@app.post("/incidents/{incident_id}/runbooks/{runbook_name}/plan")
async def runbook_plan_submit(
    incident_id: int, runbook_name: str, request: Request, db: Session = Depends(get_db)
):
    principal = _principal(request)
    if principal is None or not _perms(request).get("plan"):
        return RedirectResponse(
            url=f"/incidents/{incident_id}?notice=forbidden_role", status_code=303
        )
    try:
        run = plan_run(
            db,
            incident_id=incident_id,
            runbook_name=runbook_name,
            actor=principal.actor,
            ip=_client_ip(request),
        )
    except RunbookError as exc:
        if exc.code == "incident_not_found":
            raise HTTPException(status_code=404, detail="incident not found") from exc
        logger.warning("plan_run rejected: %s", exc.detail())
        return RedirectResponse(
            url=f"/incidents/{incident_id}?notice={exc.code}", status_code=303
        )
    return RedirectResponse(
        url=f"/runbook-runs/{run.id}?notice=plan_created", status_code=303
    )


@app.post("/runbook-runs/{run_id}/request-approval")
async def runbook_request_approval_submit(
    run_id: int, request: Request, db: Session = Depends(get_db)
):
    principal = _principal(request)
    if principal is None or not _perms(request).get("plan"):
        return RedirectResponse(
            url=f"/runbook-runs/{run_id}?notice=forbidden_role", status_code=303
        )
    form = await _read_form(request) or {}
    try:
        run = request_approval(
            db,
            run_id=run_id,
            actor=principal.actor,
            note=normalize_note(form.get("note")),
            break_glass_reason=_clean_reason(form.get("break_glass_reason")),
            ip=_client_ip(request),
        )
    except RunbookError as exc:
        return _run_error_redirect(run_id, exc)
    notice = "break_glass" if run.break_glass else "approval_requested"
    return RedirectResponse(
        url=f"/runbook-runs/{run.id}?notice={notice}", status_code=303
    )


@app.post("/runbook-runs/{run_id}/approve")
async def runbook_approve_submit(
    run_id: int, request: Request, db: Session = Depends(get_db)
):
    principal = _principal(request)
    if principal is None or not _perms(request).get("approve"):
        return RedirectResponse(
            url=f"/runbook-runs/{run_id}?notice=forbidden_role", status_code=303
        )
    form = await _read_form(request) or {}
    try:
        run = approve_run(
            db,
            run_id=run_id,
            actor=principal.actor,
            note=normalize_note(form.get("note")),
            ip=_client_ip(request),
        )
    except RunbookError as exc:
        return _run_error_redirect(run_id, exc)
    notice = "runbook_approved" if run.status == STATUS_APPROVED else "approval_recorded"
    return RedirectResponse(
        url=f"/runbook-runs/{run.id}?notice={notice}", status_code=303
    )


@app.post("/runbook-runs/{run_id}/reject")
async def runbook_reject_submit(
    run_id: int, request: Request, db: Session = Depends(get_db)
):
    principal = _principal(request)
    if principal is None or not _perms(request).get("approve"):
        return RedirectResponse(
            url=f"/runbook-runs/{run_id}?notice=forbidden_role", status_code=303
        )
    form = await _read_form(request) or {}
    try:
        run = reject_run(
            db,
            run_id=run_id,
            actor=principal.actor,
            note=normalize_note(form.get("note")),
            ip=_client_ip(request),
        )
    except RunbookError as exc:
        return _run_error_redirect(run_id, exc)
    return RedirectResponse(
        url=f"/runbook-runs/{run.id}?notice=runbook_rejected", status_code=303
    )


@app.post("/runbook-runs/{run_id}/execute")
async def runbook_execute_submit(
    run_id: int, request: Request, db: Session = Depends(get_db)
):
    principal = _principal(request)
    if principal is None or not _perms(request).get("operate"):
        return RedirectResponse(
            url=f"/runbook-runs/{run_id}?notice=forbidden_role", status_code=303
        )
    form = await _read_form(request) or {}
    try:
        run = execute_run(
            db,
            run_id=run_id,
            actor=principal.actor,
            note=normalize_note(form.get("note")),
            ip=_client_ip(request),
        )
    except RunbookError as exc:
        return _run_error_redirect(run_id, exc)
    return RedirectResponse(
        url=f"/runbook-runs/{run.id}?notice=execution_requested", status_code=303
    )


@app.post("/runbooks/change-window/override")
async def change_window_override_submit(request: Request, db: Session = Depends(get_db)):
    principal = _principal(request)
    if principal is None or not _perms(request).get("override"):
        return RedirectResponse(url="/approvals?notice=forbidden_role", status_code=303)
    form = await _read_form(request) or {}
    try:
        set_override(
            db,
            effective_date=(form.get("effective_date") or "").strip(),
            mode=(form.get("mode") or "").strip(),
            note=form.get("note"),
            actor=principal.actor,
            ip=_client_ip(request),
        )
    except ChangeWindowError as exc:
        logger.warning("change window override rejected: %s", exc)
        return RedirectResponse(url="/approvals?notice=override_invalid", status_code=303)
    except Exception:
        db.rollback()
        logger.exception("change window override failed")
        return RedirectResponse(url="/approvals?notice=override_invalid", status_code=303)
    return RedirectResponse(url="/approvals?notice=override_saved", status_code=303)


@app.post("/runbooks/change-window/clear")
async def change_window_clear_submit(request: Request, db: Session = Depends(get_db)):
    principal = _principal(request)
    if principal is None or not _perms(request).get("override"):
        return RedirectResponse(url="/approvals?notice=forbidden_role", status_code=303)
    form = await _read_form(request) or {}
    try:
        cleared = clear_override(
            db,
            effective_date=(form.get("effective_date") or "").strip(),
            actor=principal.actor,
            ip=_client_ip(request),
        )
    except ChangeWindowError as exc:
        logger.warning("change window clear rejected: %s", exc)
        return RedirectResponse(url="/approvals?notice=override_invalid", status_code=303)
    except Exception:
        db.rollback()
        logger.exception("change window clear failed")
        return RedirectResponse(url="/approvals?notice=override_invalid", status_code=303)
    notice = "override_cleared" if cleared else "override_missing"
    return RedirectResponse(url=f"/approvals?notice={notice}", status_code=303)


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
