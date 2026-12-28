"""K8s 执行器：只做白名单内的两件事——读发布状态、回滚到指定 revision。

权限由 K8s RBAC 兜底（ServiceAccount 只允许 dutyflow 命名空间内 deployments get/patch、
replicasets get/list、pods get/list、events list）；这里再做一层目标白名单校验，
保证即使执行器被误用，也碰不到别的 namespace / deployment / secrets。
"""
from __future__ import annotations

import copy
import time
from typing import Any, Dict, List, Optional, Tuple

from ..config import get_settings
from ..runbooks import ALLOWED_DEPLOYMENTS, ALLOWED_K8S_NAMESPACE
from .base import ExecutorError, ScopeError, api_error_detail

DEPLOYMENT_NAME = "market-query-svc"
POLL_INTERVAL_SECONDS = 1.0
DEFAULT_WAIT_TIMEOUT_SECONDS = 30


def _validate_target(namespace: str, deployment: str) -> None:
    if namespace != ALLOWED_K8S_NAMESPACE:
        raise ScopeError(f"k8s namespace {namespace!r} is outside the allowed scope ({ALLOWED_K8S_NAMESPACE})")
    if deployment not in ALLOWED_DEPLOYMENTS:
        raise ScopeError(f"deployment {deployment!r} is outside the allowed scope")


def _to_dict(value: Any) -> Dict[str, Any]:
    """把 kubernetes 客户端模型或普通 dict 统一成可 patch 的 dict。

    必须优先用 ApiClient.sanitize_for_serialization：它输出 camelCase 并忽略 None，
    与 API server 期望的 JSON 一致。模型自带的 to_dict() 是 snake_case + null 字段
    （如 container_port / readiness_probe / creation_timestamp），直接塞进
    strategic-merge-patch 会被 API server 以 unknown field 拒绝（表现为 500）。
    """
    if isinstance(value, dict):
        return copy.deepcopy(value)
    try:
        from kubernetes.client import ApiClient

        return copy.deepcopy(ApiClient().sanitize_for_serialization(value))
    except Exception:
        # 非 K8s 模型（或客户端不可用）时退回原始结构；测试里的 Fake 对象走这里。
        if hasattr(value, "to_dict"):
            return copy.deepcopy(value.to_dict())
        return copy.deepcopy(value)


def _revision_of(obj: Any) -> int:
    metadata = getattr(obj, "metadata", None) or (obj.get("metadata") if isinstance(obj, dict) else None)
    annotations = getattr(metadata, "annotations", None) if metadata is not None else None
    if annotations is None and isinstance(metadata, dict):
        annotations = metadata.get("annotations")
    raw = (annotations or {}).get("deployment.kubernetes.io/revision", "0")
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return 0


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _select_target_revision(current_revision: int, to_revision: str) -> int:
    """解析目标 revision；previous 表示 current-1，越界直接拒绝。"""
    raw = str(to_revision or "previous").strip()
    if raw == "previous":
        target = current_revision - 1
        if target < 1:
            raise ExecutorError(
                "no_previous_revision",
                f"当前 revision 为 {current_revision}，没有可回滚的上一版本",
            )
        return target
    if not (raw.isascii() and raw.isdigit()):
        raise ExecutorError("invalid_revision", f"to_revision 必须是 previous 或 revision 数字，收到 {raw!r}")
    target = int(raw)
    if target < 1 or target >= current_revision:
        raise ExecutorError(
            "invalid_revision",
            f"目标 revision {target} 必须小于当前 revision {current_revision}",
        )
    return target


def prepare_rollback_template(target_template: Any) -> Dict[str, Any]:
    """把目标 ReplicaSet 的 Pod 模板清洗成可回写的 Deployment 模板。

    ReplicaSet 的模板标签里带有 pod-template-hash；它是控制器自己维护的标签，
    直接复制回 Deployment 会让新 Pod 带上旧 hash，所以这里显式移除。
    """
    template = _to_dict(target_template)
    metadata = template.setdefault("metadata", {})
    labels = metadata.get("labels") or {}
    labels.pop("pod-template-hash", None)
    metadata["labels"] = labels
    annotations = metadata.get("annotations") or {}
    annotations.pop("deployment.kubernetes.io/revision", None)
    annotations.pop("kubectl.kubernetes.io/restartedAt", None)
    if annotations:
        metadata["annotations"] = annotations
    else:
        metadata.pop("annotations", None)
    # RS 模板里可能残留 creationTimestamp: null，patch 前删掉更干净。
    metadata.pop("creationTimestamp", None)
    template.setdefault("spec", {})
    return template


class K8sBackend:
    def __init__(
        self,
        *,
        namespace: Optional[str] = None,
        timeout: Optional[float] = None,
        apps_api: Any = None,
        settle_seconds: float = 1.0,
        poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
        default_wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
    ):
        settings = get_settings()
        self.namespace = namespace or settings.k8s_namespace
        self.timeout = float(timeout or settings.k8s_request_timeout_seconds)
        self._apps = apps_api
        self.settle_seconds = settle_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.default_wait_timeout_seconds = default_wait_timeout_seconds

    # -- K8s 客户端 -------------------------------------------------------
    def _apps_api(self):
        if self._apps is None:
            from kubernetes import client, config

            try:
                config.load_incluster_config()
            except Exception:  # 本地调试可用 KUBECONFIG
                config.load_kube_config()
            self._apps = client.AppsV1Api()
        return self._apps

    @staticmethod
    def _api_error(exc: Exception, action: str) -> ExecutorError:
        status = getattr(exc, "status", None)
        reason = getattr(exc, "reason", None) or str(exc)
        detail = api_error_detail(exc)
        suffix = f"：{detail}" if detail else ""
        if status == 404:
            return ExecutorError("k8s_not_found", f"{action} 失败：对象不存在（404 {reason}）{suffix}")
        if status in (401, 403):
            return ExecutorError("k8s_forbidden", f"{action} 失败：执行器 RBAC 权限不足（{status} {reason}）{suffix}")
        return ExecutorError("k8s_api_error", f"{action} 失败：{status or 'error'} {reason}{suffix}")

    def _read_deployment(self, namespace: str, deployment: str):
        try:
            return self._apps_api().read_namespaced_deployment(
                deployment, namespace, _request_timeout=self.timeout
            )
        except Exception as exc:
            raise self._api_error(exc, f"读取 Deployment {namespace}/{deployment}") from exc

    # -- 读发布状态 -------------------------------------------------------
    def get_rollout(self, namespace: str = ALLOWED_K8S_NAMESPACE, deployment: str = DEPLOYMENT_NAME) -> Dict[str, Any]:
        namespace = namespace or ALLOWED_K8S_NAMESPACE
        deployment = deployment or DEPLOYMENT_NAME
        _validate_target(namespace, deployment)
        obj = self._read_deployment(namespace, deployment)
        revision = _revision_of(obj)
        metadata = _attr(obj, "metadata") or {}
        spec = _attr(obj, "spec") or {}
        status = _attr(obj, "status") or {}
        template = _attr(spec, "template") or {}
        pod_spec = _attr(template, "spec") or {}
        containers = _attr(pod_spec, "containers") or []
        container = None
        for item in containers:
            if _attr(item, "name") == deployment:
                container = item
                break
        if container is None and containers:
            container = containers[0]
        env: Dict[str, str] = {}
        image = None
        if container is not None:
            image = _attr(container, "image")
            for env_item in _attr(container, "env") or []:
                name = _attr(env_item, "name")
                if name:
                    env[str(name)] = str(_attr(env_item, "value") or "")
        replicas = int(_attr(spec, "replicas", 0) or 0)
        ready = int(_attr(status, "ready_replicas", 0) or 0)
        updated = int(_attr(status, "updated_replicas", 0) or 0)
        available = int(_attr(status, "available_replicas", 0) or 0)
        current = int(_attr(status, "replicas", 0) or 0)
        generation = int(_attr(metadata, "generation", 0) or 0)
        observed = int(_attr(status, "observed_generation", 0) or 0)
        ready_state = (
            replicas > 0
            and updated == replicas
            and ready >= replicas
            and available >= replicas
            and current == replicas
            and (observed == 0 or observed >= generation)
        )
        return {
            "action": "k8s.get_rollout",
            "namespace": namespace,
            "deployment": deployment,
            "revision": revision,
            "replicas": replicas,
            "ready_replicas": ready,
            "updated_replicas": updated,
            "available_replicas": available,
            "current_replicas": current,
            "generation": generation,
            "observed_generation": observed,
            "image": image,
            "app_version": env.get("APP_VERSION"),
            "default_latency_ms": env.get("DEFAULT_LATENCY_MS"),
            "ready": bool(ready_state),
        }

    def _find_revision_rs(self, namespace: str, deployment: str, target_revision: int):
        try:
            deployment_obj = self._read_deployment(namespace, deployment)
            spec = _attr(deployment_obj, "spec") or {}
            selector = _attr(spec, "selector") or {}
            match_labels = _attr(selector, "match_labels") or {}
            label_selector = ",".join(f"{key}={value}" for key, value in match_labels.items()) or None
            rs_list = self._apps_api().list_namespaced_replica_set(
                namespace,
                label_selector=label_selector,
                _request_timeout=self.timeout,
            )
        except Exception as exc:
            raise self._api_error(exc, f"读取 Deployment/ReplicaSet {namespace}/{deployment}") from exc
        items = _attr(rs_list, "items") or []
        for rs in items:
            if _revision_of(rs) == target_revision:
                return rs
        return None

    # -- 回滚 -------------------------------------------------------------
    def rollout_undo(
        self,
        namespace: str = ALLOWED_K8S_NAMESPACE,
        deployment: str = DEPLOYMENT_NAME,
        to_revision: str = "previous",
        wait_ready: bool = True,
        wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        namespace = namespace or ALLOWED_K8S_NAMESPACE
        deployment = deployment or DEPLOYMENT_NAME
        _validate_target(namespace, deployment)
        before = self.get_rollout(namespace, deployment)
        current_revision = int(before["revision"])
        target_revision = _select_target_revision(current_revision, to_revision)
        target_rs = self._find_revision_rs(namespace, deployment, target_revision)
        if target_rs is None:
            raise ExecutorError(
                "revision_not_found",
                f"找不到 revision {target_revision} 的 ReplicaSet（历史可能已被清理）",
            )
        target_spec = _attr(target_rs, "spec") or {}
        template = prepare_rollback_template(_attr(target_spec, "template"))
        try:
            self._apps_api().patch_namespaced_deployment(
                deployment,
                namespace,
                {"spec": {"template": template}},
                _request_timeout=self.timeout,
            )
        except Exception as exc:
            raise self._api_error(exc, f"回滚 Deployment {namespace}/{deployment}") from exc

        after: Dict[str, Any] = {}
        waited = 0.0
        if wait_ready:
            timeout = max(0, int(wait_timeout_seconds or 0))
            deadline = time.monotonic() + timeout
            while True:
                after = self.get_rollout(namespace, deployment)
                if after.get("ready") and int(after.get("revision") or 0) > current_revision:
                    break
                if time.monotonic() >= deadline:
                    raise ExecutorError(
                        "rollout_timeout",
                        f"等待回滚后的 Deployment 就绪超时（{timeout}s，当前 ready={after.get('ready_replicas')}/{after.get('replicas')}，"
                        f"updated={after.get('updated_replicas')}，available={after.get('available_replicas')}）",
                    )
                time.sleep(self.poll_interval_seconds)
                waited += self.poll_interval_seconds
            if self.settle_seconds > 0:
                time.sleep(self.settle_seconds)
                after = self.get_rollout(namespace, deployment)
        else:
            after = self.get_rollout(namespace, deployment)

        return {
            "action": "k8s.rollout_undo",
            "namespace": namespace,
            "deployment": deployment,
            "from_revision": current_revision,
            "to_revision": target_revision,
            "new_revision": int(after.get("revision") or 0),
            "image": after.get("image"),
            "app_version": after.get("app_version"),
            "default_latency_ms": after.get("default_latency_ms"),
            "ready": after.get("ready"),
            "ready_replicas": after.get("ready_replicas"),
            "replicas": after.get("replicas"),
            "available_replicas": after.get("available_replicas"),
            "waited_seconds": round(waited, 1),
            "previous": before,
        }
