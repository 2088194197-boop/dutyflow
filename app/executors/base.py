"""M4 执行器公共类型与默认组合。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional


class ExecutorError(RuntimeError):
    """执行器可预期的失败（越界、目标不存在、等待超时等），会写入步骤错误并触发回滚。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class ScopeError(ExecutorError):
    """目标超出 Runbook DSL 白名单：执行器侧再校验一次，防止绕过计划直接调用。"""

    def __init__(self, message: str):
        super().__init__("out_of_scope", message)


@dataclass
class Executors:
    """执行动作所需的三类后端；测试可注入 Fake 实现。"""

    k8s: Any
    nginx: Any
    http: Callable[..., dict]


_executors: Optional[Executors] = None


def get_executors() -> Executors:
    """懒加载真实执行器；只有 worker 进程会真正连接 K8s API。"""
    global _executors
    if _executors is None:
        from .httpcheck import http_check
        from .k8s import K8sBackend
        from .nginx import NginxMaintenanceBackend

        _executors = Executors(
            k8s=K8sBackend(),
            nginx=NginxMaintenanceBackend(),
            http=http_check,
        )
    return _executors


def reset_executors() -> None:
    global _executors
    _executors = None
