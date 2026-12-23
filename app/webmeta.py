"""请求元信息辅助：操作者、来源 IP、User-Agent。"""
from __future__ import annotations

from fastapi import Request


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

