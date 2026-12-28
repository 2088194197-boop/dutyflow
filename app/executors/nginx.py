"""Nginx 维护页执行器：只做一件事——通过 ConfigMap 切换 market-entry 的 mode。

为什么不是直接改 Nginx：market-entry 的 Nginx 配置与维护页放在 ConfigMap（market-entry-conf）里，
sidecar reloader 每 2 秒对比 ConfigMap 并热加载；执行器只 patch ConfigMap 的 mode 与 maintenance.html，
不 exec 进容器、不重启 Pod，因此动作可审计、可回滚、也可以在本地/测试里替换成 Fake。
"""
from __future__ import annotations

import html
from typing import Any, Dict, Optional

from ..config import get_settings
from ..runbooks import ALLOWED_UPSTREAMS
from .base import ExecutorError, ScopeError, api_error_detail

DEFAULT_MAINTENANCE_MESSAGE = "系统维护中，请稍后再试"


def render_maintenance_page(message: str) -> str:
    """生成自包含的 503 维护页（无外链资源），由 Nginx 在维护模式下直接返回。"""
    text = html.escape((message or DEFAULT_MAINTENANCE_MESSAGE).strip()[:120] or DEFAULT_MAINTENANCE_MESSAGE)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>服务维护中 · DutyFlow</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  html, body {{ height: 100%; margin: 0; }}
  body {{
    display: flex; align-items: center; justify-content: center; padding: 24px;
    background: #0c1915; color: #f2eee5;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background-image:
      radial-gradient(900px 520px at 85% 10%, rgba(180, 101, 47, .18), transparent 60%),
      linear-gradient(rgba(255,255,255,.025) 1px, transparent 1px),
      linear-gradient(90deg, rgba(255,255,255,.025) 1px, transparent 1px);
    background-size: auto, 44px 44px, 44px 44px;
  }}
  .card {{
    width: min(560px, 100%); padding: 38px 38px 30px;
    background: #fbf9f4; color: #1b2a26;
    border: 1px solid rgba(180, 101, 47, .35); border-radius: 12px;
    box-shadow: 0 30px 80px rgba(0, 0, 0, .45);
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; margin-bottom: 30px; }}
  .mark {{ width: 30px; height: 30px; border-radius: 8px; background: #10211b; color: #f2eee5;
    display: inline-flex; align-items: center; justify-content: center; font-weight: 700; font-size: 15px; }}
  .brand strong {{ font-size: 16px; letter-spacing: .2px; }}
  .brand span {{ display: block; margin-top: 2px; font-size: 9px; letter-spacing: .26em; color: #6c7a73; }}
  .code {{ display: flex; align-items: baseline; gap: 14px; margin-bottom: 8px; }}
  .code b {{ font-size: 46px; line-height: 1; font-weight: 650; letter-spacing: -.02em; font-variant-numeric: tabular-nums; }}
  .code i {{ font-style: normal; font-size: 10px; letter-spacing: .18em; color: #b4652f; text-transform: uppercase; }}
  h1 {{ margin: 14px 0 10px; font-size: 24px; line-height: 1.3; letter-spacing: -.01em; }}
  .msg {{ margin: 0 0 22px; font-size: 15px; line-height: 1.7; color: #3c4a44; }}
  .rule {{ height: 1px; background: #ded8cb; margin: 22px 0 16px; }}
  .hint {{ margin: 0; font-size: 12px; line-height: 1.75; color: #6c7a73; }}
  .hint code {{ font-family: ui-monospace, "Cascadia Mono", Consolas, monospace; font-size: 11px; color: #1b2a26; }}
  .foot {{ display: flex; justify-content: space-between; gap: 12px; margin-top: 26px; padding-top: 14px;
    border-top: 1px solid #ece6da; font-size: 10px; letter-spacing: .08em; color: #6c7a73; }}
  @media (max-width: 480px) {{ .card {{ padding: 28px 22px 22px; }} .foot {{ flex-direction: column; gap: 4px; }} }}
</style>
</head>
<body>
  <main class="card" role="main">
    <div class="brand"><span class="mark">D</span><div><strong>DutyFlow</strong><span>OPS LEDGER</span></div></div>
    <div class="code"><b>503</b><i>Service Unavailable</i></div>
    <h1>行情服务维护中</h1>
    <p class="msg">{text}</p>
    <div class="rule"></div>
    <p class="hint">值班员已把行情查询入口切到维护页，避免继续返回错误或超时结果。后端恢复并通过验证后，维护页会自动关闭；本次切换动作已写入 DutyFlow 审计链。</p>
    <div class="foot"><span>ALERT → INCIDENT → RUNBOOK → EXECUTION → EVIDENCE</span><span>DutyFlow M4 · 自动止损维护页</span></div>
  </main>
</body>
</html>
"""


class NginxMaintenanceBackend:
    """通过 patch ConfigMap 切换入口模式；reloader sidecar 看到变化后热加载 Nginx。"""

    def __init__(
        self,
        *,
        namespace: Optional[str] = None,
        configmap: Optional[str] = None,
        timeout: Optional[float] = None,
        core_api: Any = None,
    ):
        settings = get_settings()
        self.namespace = namespace or settings.nginx_namespace
        self.configmap = configmap or settings.nginx_configmap
        self.timeout = float(timeout or settings.k8s_request_timeout_seconds)
        self._core = core_api

    def _core_api(self):
        if self._core is None:
            from kubernetes import client, config

            try:
                config.load_incluster_config()
            except Exception:
                config.load_kube_config()
            self._core = client.CoreV1Api()
        return self._core

    def _validate(self, upstream: str) -> str:
        upstream = str(upstream or "").strip()
        if upstream not in ALLOWED_UPSTREAMS:
            raise ScopeError(f"nginx upstream {upstream!r} is outside the allowed scope")
        return upstream

    def _patch(self, data: Dict[str, str]) -> None:
        try:
            self._core_api().patch_namespaced_config_map(
                self.configmap,
                self.namespace,
                {"data": data},
                _request_timeout=self.timeout,
            )
        except Exception as exc:
            status = getattr(exc, "status", None)
            detail = api_error_detail(exc)
            suffix = f"：{detail}" if detail else ""
            if status in (401, 403):
                raise ExecutorError(
                    "k8s_forbidden",
                    f"切换 Nginx 维护页失败：执行器 RBAC 权限不足（{status}）{suffix}",
                ) from exc
            raise ExecutorError(
                "nginx_patch_failed",
                f"切换 Nginx 维护页失败：{status or 'error'} {getattr(exc, 'reason', exc)}{suffix}",
            ) from exc

    def enable_maintenance(self, upstream: str, message: str = "") -> Dict[str, Any]:
        upstream = self._validate(upstream)
        text = (message or DEFAULT_MAINTENANCE_MESSAGE).strip()[:120] or DEFAULT_MAINTENANCE_MESSAGE
        self._patch({"mode": "maintenance", "maintenance.html": render_maintenance_page(text)})
        return {
            "action": "nginx.enable_maintenance",
            "upstream": upstream,
            "mode": "maintenance",
            "message": text,
            "configmap": f"{self.namespace}/{self.configmap}",
            "expected_status": 503,
        }

    def disable_maintenance(self, upstream: str) -> Dict[str, Any]:
        upstream = self._validate(upstream)
        self._patch({"mode": "normal"})
        return {
            "action": "nginx.disable_maintenance",
            "upstream": upstream,
            "mode": "normal",
            "configmap": f"{self.namespace}/{self.configmap}",
            "expected_status": 200,
        }
