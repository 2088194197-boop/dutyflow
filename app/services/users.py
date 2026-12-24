"""控制台账号与角色判定（M3）。

账号来源有两种：
1. 数据库 users 表（seed_users.py 创建）：oncall=requester、approver1/approver2=approver；
2. 环境变量 ADMIN_USERNAME / ADMIN_PASSWORD_HASH（opsadmin，role=admin，作为引导管理员与兜底）。

会话记录里保存 (username, password_fp)；每次请求按「当前」账号的密码哈希重新计算指纹并比对：
改密、禁用账号（is_active=0）或删除账号后，旧会话立即失效，无需额外会话表。
"""
from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from typing import Any, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import MIN_PASSWORD_LENGTH, hash_password, password_fingerprint, verify_password
from ..config import get_settings
from ..models import User
from ..sessions import get_session_store
from ..timeutil import utcnow

logger = logging.getLogger(__name__)

ROLE_REQUESTER = "requester"
ROLE_APPROVER = "approver"
ROLE_ADMIN = "admin"
ALLOWED_ROLES = (ROLE_REQUESTER, ROLE_APPROVER, ROLE_ADMIN)
ROLE_LABELS = {
    ROLE_REQUESTER: "值班员",
    ROLE_APPROVER: "审批人",
    ROLE_ADMIN: "管理员",
}
ENV_ADMIN_DISPLAY_NAME = "平台管理员"
USERNAME_MAX_LEN = 64


@dataclass(frozen=True)
class Principal:
    username: str
    display_name: str
    role: str
    source: str  # "db" | "env"

    @property
    def actor(self) -> str:
        return f"user:{self.username}"[:64]

    @property
    def role_label(self) -> str:
        return ROLE_LABELS.get(self.role, self.role)


def normalize_username(value: Optional[str]) -> str:
    return (value or "").strip()


def normalize_display_name(value: Optional[str], fallback: str = "") -> str:
    return ((value or "").strip() or fallback)[:128]


def permissions_for(role: Optional[str]) -> dict:
    """页面与表单共用的一套权限视图；API 用 require_role 做硬校验。"""
    return {
        "operate": role in (ROLE_REQUESTER, ROLE_ADMIN),
        "plan": role in (ROLE_REQUESTER, ROLE_ADMIN),
        "approve": role in (ROLE_APPROVER, ROLE_ADMIN),
        "override": role == ROLE_ADMIN,
    }


def get_db_user(db: Session, username: str) -> Optional[User]:
    if not username:
        return None
    return (
        db.execute(select(User).where(User.username == username))
        .scalars()
        .first()
    )


def env_admin_available(settings: Any) -> bool:
    return bool(settings.admin_username and settings.admin_password_hash)


def env_admin_principal() -> Optional[Principal]:
    settings = get_settings()
    if not env_admin_available(settings):
        return None
    return Principal(
        username=settings.admin_username,
        display_name=ENV_ADMIN_DISPLAY_NAME,
        role=ROLE_ADMIN,
        source="env",
    )


def principal_for_username(db: Session, username: str) -> Optional[Tuple[Principal, str]]:
    """按当前账号状态返回 (Principal, 当前密码指纹)；禁用/删除/无密码哈希返回 None。"""
    user = get_db_user(db, username)
    if user is not None:
        if not user.is_active or not user.password_hash:
            return None
        principal = Principal(
            username=user.username,
            display_name=user.display_name or user.username,
            role=user.role,
            source="db",
        )
        return principal, password_fingerprint(user.password_hash)
    settings = get_settings()
    if username == settings.admin_username and settings.admin_password_hash:
        principal = Principal(
            username=settings.admin_username,
            display_name=ENV_ADMIN_DISPLAY_NAME,
            role=ROLE_ADMIN,
            source="env",
        )
        return principal, password_fingerprint(settings.admin_password_hash)
    return None


def authenticate(db: Session, username: str, password: str) -> Optional[Tuple[Principal, str]]:
    """校验账号密码：先查数据库账号，再回落到环境管理员。失败统一返回 None。"""
    username = normalize_username(username)
    if not username or not password:
        return None
    user = get_db_user(db, username)
    if user is not None:
        if not user.is_active or not user.password_hash:
            return None
        if not verify_password(password, user.password_hash):
            return None
        principal = Principal(
            username=user.username,
            display_name=user.display_name or user.username,
            role=user.role,
            source="db",
        )
        return principal, password_fingerprint(user.password_hash)
    settings = get_settings()
    if not username or len(username) > 128 or len(password) > 256:
        return None
    if (
        settings.admin_username
        and username == settings.admin_username
        and settings.admin_password_hash
        and verify_password(password, settings.admin_password_hash)
    ):
        principal = Principal(
            username=settings.admin_username,
            display_name=ENV_ADMIN_DISPLAY_NAME,
            role=ROLE_ADMIN,
            source="env",
        )
        return principal, password_fingerprint(settings.admin_password_hash)
    return None


def login_is_configured(db: Session) -> bool:
    """至少存在一个可用入口：环境管理员已配置，或数据库里有启用账号。"""
    settings = get_settings()
    if env_admin_available(settings):
        return True
    try:
        active = (
            db.execute(select(User.id).where(User.is_active.is_(True)).limit(1))
            .scalars()
            .first()
        )
    except Exception:
        logger.warning("login_is_configured: users table not ready yet", exc_info=True)
        return False
    return active is not None


def resolve_session(db: Session, sid: Optional[str]) -> Optional[Principal]:
    """从会话 Cookie 解析当前 Principal；任何异常都按未登录处理（fail closed）。"""
    if not sid:
        return None
    try:
        record = get_session_store().resolve(sid)
    except Exception:
        logger.exception("session resolution failed")
        return None
    if record is None:
        return None
    username, stored_fp = record
    info = principal_for_username(db, username)
    if info is None:
        return None
    principal, current_fp = info
    if not hmac.compare_digest(stored_fp, current_fp):
        return None
    return principal


def create_user(
    db: Session,
    *,
    username: str,
    password: str,
    role: str = ROLE_REQUESTER,
    display_name: Optional[str] = None,
    password_iterations: Optional[int] = None,
) -> User:
    """创建或重置一个数据库账号（seed_users.py 与测试使用）。调用方负责 commit。"""
    username = normalize_username(username)
    if not username or len(username) > USERNAME_MAX_LEN:
        raise ValueError(f"username must be 1..{USERNAME_MAX_LEN} characters")
    if any(ch.isspace() for ch in username):
        raise ValueError("username must not contain whitespace")
    if role not in ALLOWED_ROLES:
        raise ValueError(f"role must be one of {', '.join(ALLOWED_ROLES)}")
    if not password or len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    now = utcnow()
    existing = get_db_user(db, username)
    kwargs = {}
    if password_iterations is not None:
        kwargs["iterations"] = password_iterations
    password_hash = hash_password(password, **kwargs)
    if existing is not None:
        existing.password_hash = password_hash
        existing.role = role
        existing.display_name = normalize_display_name(display_name, username)
        existing.is_active = True
        existing.updated_at = now
        return existing
    user = User(
        username=username,
        display_name=normalize_display_name(display_name, username),
        role=role,
        password_hash=password_hash,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    return user
