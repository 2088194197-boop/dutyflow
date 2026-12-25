"""Runbook DSL（M3 创作点）：把「处置动作」写成可校验、可审批、可回放的声明式预案。

安全边界（全部在加载时做静态校验，不依赖运行期自觉）：
- 动作白名单：k8s.get_rollout / k8s.rollout_undo / nginx.enable_maintenance /
  nginx.disable_maintenance / http.check；
- 目标白名单：namespace 只能是 dutyflow；deployment/upstream 只能是 market-query-svc；
  http.check 只能访问本地演示服务与平台自身；
- destructive 预案必须同时声明 verification（执行后验证）与 rollback（失败回退）；
- 每个步骤 id 在 steps + verification + rollback 内全局唯一；
- 快照 SHA-256 在申请时写入 runbook_runs.snapshot_sha256，审批通过前若文件被改动，
  审批与执行会因「快照与当前文件不一致」被拒绝（见 runbook_workflow）。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUNBOOKS_DIR = PROJECT_ROOT / "runbooks"

ALLOWED_ACTIONS = (
    "k8s.get_rollout",
    "k8s.rollout_undo",
    "nginx.enable_maintenance",
    "nginx.disable_maintenance",
    "http.check",
)
MUTATING_ACTIONS = ("k8s.rollout_undo", "nginx.enable_maintenance", "nginx.disable_maintenance")
ALLOWED_K8S_NAMESPACE = "dutyflow"
ALLOWED_DEPLOYMENTS = ("market-query-svc",)
ALLOWED_UPSTREAMS = ("market-query-svc",)
ALLOWED_HTTP_PREFIXES = (
    "http://market-entry/",
    "http://market-query-svc:9102/",
    "http://127.0.0.1:9102/",
    "http://app:8000/",
    "http://127.0.0.1:8000/",
)
ACTION_LABELS = {
    "k8s.get_rollout": "读取 K8s 部署状态",
    "k8s.rollout_undo": "K8s 回滚到上一版本",
    "nginx.enable_maintenance": "Nginx 打开维护页",
    "nginx.disable_maintenance": "Nginx 关闭维护页",
    "http.check": "HTTP 健康检查",
}
RISK_LEVELS = ("low", "medium", "high")
PRECONDITION_KINDS = ("service_in", "alertname_in", "incident_not_resolved")
STEP_REF_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
VERSION_RE = re.compile(r"^\d+\.\d+(\.\d+)?$")


class RunbookLoadError(ValueError):
    """Runbook 文件缺失或 DSL 校验失败。"""


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def snapshot_sha256(runbook_dict: Dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(runbook_dict).encode("utf-8")).hexdigest()


class Precondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["service_in", "alertname_in", "incident_not_resolved"]
    values: List[str] = Field(default_factory=list)
    description: str = ""

    @field_validator("values")
    @classmethod
    def _clean_values(cls, value: List[str]) -> List[str]:
        return [str(item).strip() for item in value if str(item).strip()]

    @model_validator(mode="after")
    def _check(self) -> "Precondition":
        if self.kind in ("service_in", "alertname_in") and not self.values:
            raise ValueError(f"precondition kind={self.kind} requires at least one value")
        if self.kind == "incident_not_resolved":
            self.values = []
        return self


class BlastRadius(BaseModel):
    model_config = ConfigDict(extra="forbid")

    services: List[str] = Field(min_length=1)
    scope: str = Field(min_length=1, max_length=200)
    user_impact: str = Field(min_length=1, max_length=300)
    data_risk: str = Field(min_length=1, max_length=300)
    reversible: bool

    @field_validator("services")
    @classmethod
    def _check_services(cls, value: List[str]) -> List[str]:
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if not cleaned:
            raise ValueError("blast_radius.services must not be empty")
        for item in cleaned:
            if item not in ALLOWED_DEPLOYMENTS:
                raise ValueError(f"blast_radius.services contains unsupported target: {item}")
        return cleaned


class RunbookStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str = Field(min_length=1, max_length=120)
    action: Literal[
        "k8s.get_rollout",
        "k8s.rollout_undo",
        "nginx.enable_maintenance",
        "nginx.disable_maintenance",
        "http.check",
    ]
    description: str = Field(default="", max_length=300)
    params: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        value = (value or "").strip()
        if not STEP_REF_RE.match(value):
            raise ValueError("step id must match ^[a-z][a-z0-9_-]{1,31}$")
        return value

    @model_validator(mode="after")
    def _check_params(self) -> "RunbookStep":
        action = self.action
        params = self.params or {}
        if action == "k8s.get_rollout":
            allowed = {"namespace", "deployment"}
            _reject_unknown(params, allowed, self.id)
            namespace = str(params.get("namespace", ALLOWED_K8S_NAMESPACE))
            deployment = str(params.get("deployment", "")).strip()
            if namespace != ALLOWED_K8S_NAMESPACE:
                raise ValueError(f"step {self.id}: k8s namespace must be {ALLOWED_K8S_NAMESPACE}")
            if deployment not in ALLOWED_DEPLOYMENTS:
                raise ValueError(f"step {self.id}: unsupported deployment {deployment!r}")
            self.params = {"namespace": namespace, "deployment": deployment}
        elif action == "k8s.rollout_undo":
            allowed = {
                "namespace",
                "deployment",
                "to_revision",
                "wait_ready",
                "wait_timeout_seconds",
            }
            _reject_unknown(params, allowed, self.id)
            namespace = str(params.get("namespace", ALLOWED_K8S_NAMESPACE))
            deployment = str(params.get("deployment", "")).strip()
            if namespace != ALLOWED_K8S_NAMESPACE:
                raise ValueError(f"step {self.id}: k8s namespace must be {ALLOWED_K8S_NAMESPACE}")
            if deployment not in ALLOWED_DEPLOYMENTS:
                raise ValueError(f"step {self.id}: unsupported deployment {deployment!r}")
            revision = str(params.get("to_revision", "previous")).strip()
            if revision != "previous" and not (revision.isascii() and revision.isdigit()):
                raise ValueError(f"step {self.id}: to_revision must be 'previous' or a revision number")
            wait_ready = params.get("wait_ready", True)
            if not isinstance(wait_ready, bool):
                raise ValueError(f"step {self.id}: wait_ready must be a boolean")
            wait_timeout = _int_param(
                params, "wait_timeout_seconds", 30, 0, 120, self.id
            )
            self.params = {
                "namespace": namespace,
                "deployment": deployment,
                "to_revision": revision,
                "wait_ready": wait_ready,
                "wait_timeout_seconds": wait_timeout,
            }
        elif action == "nginx.enable_maintenance":
            allowed = {"upstream", "message"}
            _reject_unknown(params, allowed, self.id)
            upstream = str(params.get("upstream", "")).strip()
            if upstream not in ALLOWED_UPSTREAMS:
                raise ValueError(f"step {self.id}: unsupported nginx upstream {upstream!r}")
            message = str(params.get("message", "")).strip()
            if len(message) > 120:
                raise ValueError(f"step {self.id}: message must be <= 120 characters")
            self.params = {"upstream": upstream, "message": message or "系统维护中，请稍后再试"}
        elif action == "nginx.disable_maintenance":
            allowed = {"upstream"}
            _reject_unknown(params, allowed, self.id)
            upstream = str(params.get("upstream", "")).strip()
            if upstream not in ALLOWED_UPSTREAMS:
                raise ValueError(f"step {self.id}: unsupported nginx upstream {upstream!r}")
            self.params = {"upstream": upstream}
        elif action == "http.check":
            allowed = {"url", "expect_status", "max_duration_ms", "attempts", "interval_ms"}
            _reject_unknown(params, allowed, self.id)
            url = str(params.get("url", "")).strip()
            if not url.startswith(ALLOWED_HTTP_PREFIXES):
                raise ValueError(f"step {self.id}: http url is not in the allowed local targets")
            if any(ch.isspace() for ch in url):
                raise ValueError(f"step {self.id}: http url must not contain whitespace")
            raw_status = params.get("expect_status", 200)
            if isinstance(raw_status, bool) or not isinstance(raw_status, int) or not (100 <= raw_status <= 599):
                raise ValueError(f"step {self.id}: expect_status must be an integer 100..599")
            max_raw = params.get("max_duration_ms")
            if max_raw is None:
                max_duration_ms = None
            elif isinstance(max_raw, bool) or not isinstance(max_raw, int) or not (50 <= max_raw <= 30000):
                raise ValueError(f"step {self.id}: max_duration_ms must be an integer 50..30000 or omitted")
            else:
                max_duration_ms = max_raw
            attempts = _int_param(params, "attempts", 1, 1, 10, self.id)
            interval_ms = _int_param(params, "interval_ms", 500, 0, 5000, self.id)
            self.params = {
                "url": url,
                "expect_status": raw_status,
                "max_duration_ms": max_duration_ms,
                "attempts": attempts,
                "interval_ms": interval_ms,
            }
        return self


class Runbook(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    title: str = Field(min_length=2, max_length=120)
    version: str
    description: str = Field(default="", max_length=500)
    risk: Literal["low", "medium", "high"]
    destructive: bool
    service: str
    preconditions: List[Precondition] = Field(min_length=1)
    blast_radius: BlastRadius
    steps: List[RunbookStep] = Field(min_length=1)
    verification: List[RunbookStep] = Field(default_factory=list)
    rollback: List[RunbookStep] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        value = (value or "").strip()
        if not NAME_RE.match(value):
            raise ValueError("runbook name must match ^[a-z0-9][a-z0-9-]{2,63}$")
        return value

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        value = (value or "").strip()
        if not VERSION_RE.match(value):
            raise ValueError("version must look like 1.0 or 1.0.0")
        return value

    @field_validator("service")
    @classmethod
    def _check_service(cls, value: str) -> str:
        value = (value or "").strip()
        if value not in ALLOWED_DEPLOYMENTS:
            raise ValueError(f"unsupported service {value!r}")
        return value

    @model_validator(mode="after")
    def _check_runbook(self) -> "Runbook":
        seen: List[str] = []
        for step in [*self.steps, *self.verification, *self.rollback]:
            if step.id in seen:
                raise ValueError(f"duplicate step id: {step.id}")
            seen.append(step.id)
        if self.destructive:
            if not self.verification:
                raise ValueError("destructive runbooks must declare at least one verification step")
            if not self.rollback:
                raise ValueError("destructive runbooks must declare at least one rollback step")
        if not any(step.action in MUTATING_ACTIONS or step.action == "k8s.get_rollout" for step in self.steps):
            raise ValueError("steps must contain at least one k8s/nginx action (http.check alone is not a runbook)")
        kinds = [item.kind for item in self.preconditions]
        if "incident_not_resolved" not in kinds:
            raise ValueError("preconditions must include incident_not_resolved")
        return self

    def to_dict(self) -> Dict[str, Any]:
        data = self.model_dump(mode="json")
        data["sha256"] = snapshot_sha256(data)
        return data


def _reject_unknown(params: Dict[str, Any], allowed: set, step_id: str) -> None:
    unknown = sorted(set(params) - allowed)
    if unknown:
        raise ValueError(f"step {step_id}: unknown params: {', '.join(unknown)}")


def _int_param(
    params: Dict[str, Any],
    key: str,
    default: int,
    low: int,
    high: int,
    step_id: str,
) -> int:
    raw = params.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int) or not (low <= raw <= high):
        raise ValueError(f"step {step_id}: {key} must be an integer {low}..{high}")
    return raw


@dataclass(frozen=True)
class PreconditionResult:
    kind: str
    description: str
    passed: bool
    detail: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "description": self.description,
            "passed": self.passed,
            "detail": self.detail,
        }


KIND_LABELS = {
    "service_in": "事故服务属于允许范围",
    "alertname_in": "告警类型属于允许范围",
    "incident_not_resolved": "事故尚未恢复",
}


def evaluate_preconditions(
    runbook: Runbook,
    *,
    service: str,
    status: str,
    alertnames: List[str],
    alert_services: Optional[List[str]] = None,
) -> List[PreconditionResult]:
    """按事故当前状态评估前置条件（纯函数，页面与 plan_run 共用）。"""
    service_set = {service} | set(alert_services or [])
    alertname_set = set(alertnames)
    results: List[PreconditionResult] = []
    for item in runbook.preconditions:
        description = item.description or KIND_LABELS.get(item.kind, item.kind)
        if item.kind == "service_in":
            passed = bool(service_set & set(item.values))
            detail = f"当前服务：{', '.join(sorted(service_set)) or '未知'}；允许：{', '.join(item.values)}"
        elif item.kind == "alertname_in":
            passed = bool(alertname_set & set(item.values))
            detail = f"当前告警：{', '.join(sorted(alertname_set)) or '无'}；允许：{', '.join(item.values)}"
        else:  # incident_not_resolved
            passed = status != "resolved"
            detail = f"当前事故状态：{status}"
        results.append(PreconditionResult(kind=item.kind, description=description, passed=passed, detail=detail))
    return results


def _load_file(path: Path) -> Runbook:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 统一转成 DSL 错误
        raise RunbookLoadError(f"{path.name}: 读取或解析 YAML 失败: {exc}") from exc
    if not isinstance(raw, dict):
        raise RunbookLoadError(f"{path.name}: 顶层必须是映射")
    try:
        return Runbook.model_validate(raw)
    except Exception as exc:  # noqa: BLE001 - pydantic ValidationError
        raise RunbookLoadError(f"{path.name}: DSL 校验失败: {exc}") from exc


def load_runbooks(directory: Optional[Path] = None) -> Dict[str, Runbook]:
    """加载并校验目录下全部 *.yaml / *.yml；任何文件失败都整体失败（fail fast）。"""
    base = Path(directory) if directory is not None else DEFAULT_RUNBOOKS_DIR
    if not base.is_dir():
        raise RunbookLoadError(f"runbooks directory not found: {base}")
    files = sorted([*base.glob("*.yaml"), *base.glob("*.yml")])
    if not files:
        raise RunbookLoadError(f"no runbook yaml files found in {base}")
    result: Dict[str, Runbook] = {}
    for path in files:
        runbook = _load_file(path)
        if runbook.name in result:
            raise RunbookLoadError(f"duplicate runbook name: {runbook.name}")
        if path.stem != runbook.name:
            raise RunbookLoadError(f"{path.name}: 文件名必须与 name 一致（{runbook.name}.yaml）")
        result[runbook.name] = runbook
    return result


@lru_cache(maxsize=1)
def get_runbooks() -> Dict[str, Runbook]:
    return load_runbooks()


def reset_runbooks_cache() -> None:
    get_runbooks.cache_clear()
