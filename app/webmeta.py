"""请求元信息辅助：操作者、角色、来源 IP、User-Agent。"""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException, Request


def client_ip(request: Request) -> str:
    """优先取 Nginx 传入的 X-Real-IP，其次 X-Forwarded-For 首段。"""
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip[:64]
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first[:64]
    if request.client is not None and request.client.host:
        return request.client.host[:64]
    return "unknown"


def user_agent(request: Request) -> str:
    return (request.headers.get("user-agent") or "").strip()[:120]


def actor_for(request: Request) -> str:
    """当前登录用户作为操作者；不接受客户端自带的 X-Actor。"""
    user = getattr(request.state, "user", None) or "unknown"
    return f"user:{user}"[:64]


def current_role(request: Request) -> str:
    return getattr(request.state, "role", None) or ""


def current_username(request: Request) -> str:
    return getattr(request.state, "user", None) or ""


def require_role(request: Request, *roles: str) -> str:
    """API 角色硬校验：不满足时抛 403，detail 以 forbidden_role: 开头便于客户端识别。"""
    role = current_role(request)
    if role not in roles:
        wanted = " / ".join(roles)
        raise HTTPException(
            status_code=403,
            detail=f"forbidden_role: 当前角色为 {role or '未登录'}，该操作需要 {wanted}。",
        )
    return role


def has_role(request: Request, *roles: str) -> bool:
    return current_role(request) in roles
