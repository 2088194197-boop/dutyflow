"""M4 真实执行器与 Runbook DSL 测试。

覆盖：http.check 重试/耗时阈值/白名单；执行器锁；K8s 回滚（Fake API）；
Nginx 维护页 ConfigMap 切换；nginx_reloader 同步；Runbook DSL 新参数与白名单。
全部使用 Fake API / monkeypatch，不访问真实集群或网络。
"""
import copy
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from app.executors import httpcheck
from app.executors.base import ExecutorError, ScopeError
from app.executors.engine import _http_error
from app.executors.httpcheck import http_check
from app.executors.k8s import K8sBackend, _select_target_revision, prepare_rollback_template
from app.executors.locks import (
    LOCK_KEY_PREFIX,
    MemoryLockStore,
    acquire_run_lock,
    lock_key,
    release_run_lock,
)
from app.executors.nginx import NginxMaintenanceBackend
from app.executors.nginx_reloader import (
    FALLBACK_MAINTENANCE_HTML,
    desired_files,
    sync_once,
)
from app.runbooks import (
    ALLOWED_HTTP_PREFIXES,
    DEFAULT_RUNBOOKS_DIR,
    Runbook,
    RunbookLoadError,
    load_runbooks,
)


# ---------------------------------------------------------------------------
# A. http.check：monkeypatch 替换 httpcheck._fetch，绝不发真实网络请求
# ---------------------------------------------------------------------------
HEALTH_URL = "http://market-query-svc:9102/healthz"


def test_http_check_retries_after_slow_attempt(monkeypatch):
    calls = []
    responses = [(200, 900, None, b"slow"), (200, 12, None, b"ok")]

    def fake_fetch(url, timeout):
        calls.append({"url": url, "timeout": timeout})
        return responses[len(calls) - 1]

    monkeypatch.setattr(httpcheck, "_fetch", fake_fetch)

    result = http_check(
        HEALTH_URL,
        expect_status=200,
        max_duration_ms=800,
        attempts=2,
        interval_ms=0,
    )

    assert result["ok"] is True
    assert result["attempts"] == 2
    assert len(result["samples"]) == 2
    assert result["samples"][0]["attempt"] == 1
    assert result["samples"][0]["status"] == 200
    assert result["samples"][0]["duration_ms"] == 900
    assert result["samples"][0]["ok"] is False
    assert result["samples"][1]["attempt"] == 2
    assert result["samples"][1]["status"] == 200
    assert result["samples"][1]["duration_ms"] == 12
    assert result["samples"][1]["ok"] is True
    assert result["status"] == 200
    assert result["duration_ms"] == 12
    assert result["max_duration_ms"] == 800
    assert result["target"] == HEALTH_URL
    assert len(calls) == 2
    assert all(call["url"] == HEALTH_URL for call in calls)
    # 超时时间必须大于阈值留出余量：max(1.0, 0.8 + 1.0) == 1.8
    assert calls[0]["timeout"] == pytest.approx(1.8)


def test_http_check_single_attempt_slow_fails(monkeypatch):
    monkeypatch.setattr(httpcheck, "_fetch", lambda url, timeout: (200, 950, None, b""))

    result = http_check(HEALTH_URL, expect_status=200, max_duration_ms=800, attempts=1, interval_ms=0)

    assert result["ok"] is False
    assert result["attempts"] == 1
    assert len(result["samples"]) == 1
    assert result["status"] == 200
    assert result["duration_ms"] == 950
    assert result["samples"][0]["ok"] is False
    # http_check 的 error 字段只承载传输层异常；耗时超阈值的失败文案由执行引擎生成。
    assert result["error"] is None
    reason = _http_error(result)
    assert ("耗时" in reason) or ("健康检查失败" in reason)
    assert "950" in reason and "800" in reason


def test_http_check_status_mismatch_records_status_in_samples(monkeypatch):
    calls = []

    def fake_fetch(url, timeout):
        calls.append(url)
        return (503, 25, None, b"<html>maintenance</html>")

    monkeypatch.setattr(httpcheck, "_fetch", fake_fetch)

    result = http_check("http://market-entry/", expect_status=200, attempts=2, interval_ms=0)

    assert result["ok"] is False
    assert result["target"] == "http://market-entry/"
    assert result["expect_status"] == 200
    assert result["max_duration_ms"] is None
    assert result["attempts"] == 2
    assert result["status"] == 503
    assert len(result["samples"]) == 2
    assert [sample["attempt"] for sample in result["samples"]] == [1, 2]
    assert all(sample["status"] == 503 for sample in result["samples"])
    assert all(sample["ok"] is False for sample in result["samples"])
    assert len(calls) == 2
    assert "期望 HTTP 200，实际 HTTP 503" in _http_error(result)


def test_http_check_transport_error_is_retried_and_reported(monkeypatch):
    calls = []

    def fake_fetch(url, timeout):
        calls.append(url)
        return (None, 1000, "URLError: timed out", b"")

    monkeypatch.setattr(httpcheck, "_fetch", fake_fetch)

    result = http_check(HEALTH_URL, expect_status=200, attempts=2, interval_ms=0)

    assert result["ok"] is False
    assert result["attempts"] == 2
    assert result["status"] is None
    assert result["error"] == "URLError: timed out"
    assert all(sample["error"] == "URLError: timed out" for sample in result["samples"])
    assert "健康检查失败" in _http_error(result)
    assert len(calls) == 2


def test_http_check_rejects_url_outside_whitelist(monkeypatch):
    called = []

    def fake_fetch(url, timeout):
        called.append(url)
        return (200, 1, None, b"")

    monkeypatch.setattr(httpcheck, "_fetch", fake_fetch)

    with pytest.raises(ScopeError) as excinfo:
        http_check("http://evil.example/healthz")

    assert excinfo.value.code == "out_of_scope"
    assert "evil.example" in str(excinfo.value)
    assert called == []


def test_http_check_allows_market_entry_prefix(monkeypatch):
    seen = []

    def fake_fetch(url, timeout):
        seen.append(url)
        return (200, 15, None, b"ok")

    monkeypatch.setattr(httpcheck, "_fetch", fake_fetch)

    assert "http://market-entry/" in ALLOWED_HTTP_PREFIXES
    result = http_check("http://market-entry/", expect_status=200, attempts=1, interval_ms=0)

    assert result["ok"] is True
    assert result["target"] == "http://market-entry/"
    assert seen == ["http://market-entry/"]


# ---------------------------------------------------------------------------
# B. 执行器锁：MemoryLockStore / acquire_run_lock / release_run_lock
# ---------------------------------------------------------------------------
def test_lock_key_format():
    assert LOCK_KEY_PREFIX == "dutyflow:executor:lock:"
    assert lock_key(7) == "dutyflow:executor:lock:7"
    assert lock_key(0) == "dutyflow:executor:lock:0"
    assert lock_key("42") == "dutyflow:executor:lock:42"


def test_memory_lock_store_acquire_release_and_token_ownership():
    store = MemoryLockStore()
    assert store.acquire("k", "token-a", 60) is True
    assert store.acquire("k", "token-b", 60) is False
    assert store.snapshot() == {"k": "token-a"}

    # 错误 token 释放无效：锁仍被 token-a 持有。
    store.release("k", "token-wrong")
    assert store.snapshot() == {"k": "token-a"}
    assert store.acquire("k", "token-b", 60) is False

    store.release("k", "token-a")
    assert store.snapshot() == {}
    assert store.acquire("k", "token-b", 60) is True
    assert store.snapshot() == {"k": "token-b"}


def test_acquire_run_lock_concurrent_only_one_succeeds():
    run_id = 9001
    barrier = threading.Barrier(20)
    outcomes = []
    errors = []

    def worker(index):
        try:
            barrier.wait(timeout=20)
            acquired, token = acquire_run_lock(run_id, 60, backend="memory")
            outcomes.append((index, acquired, token))
        except Exception as exc:  # noqa: BLE001 - 汇总到主线程统一断言
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert not any(thread.is_alive() for thread in threads)
    assert len(outcomes) == 20
    winners = [(index, token) for index, acquired, token in outcomes if acquired]
    assert len(winners) == 1
    _, winner_token = winners[0]
    assert winner_token

    # 持有期间第二次获取失败；用错误 token 释放也无效。
    again, other_token = acquire_run_lock(run_id, 60, backend="memory")
    assert again is False
    assert other_token != winner_token
    release_run_lock(run_id, "not-the-owner", backend="memory")
    still_held, _ = acquire_run_lock(run_id, 60, backend="memory")
    assert still_held is False

    # 正确 token 释放后，另一方可获取。
    release_run_lock(run_id, winner_token, backend="memory")
    released, new_token = acquire_run_lock(run_id, 60, backend="memory")
    assert released is True
    assert new_token != winner_token
    release_run_lock(run_id, new_token, backend="memory")


# ---------------------------------------------------------------------------
# C. K8sBackend：Fake AppsV1Api，不访问真实集群
# ---------------------------------------------------------------------------
DEPLOYMENT = "market-query-svc"
NAMESPACE = "dutyflow"


class FakeAppsApi:
    """最小 AppsV1Api 替身：返回普通 dict，记录 patch 并模拟 Deployment 控制器。"""

    def __init__(self, deployment, replicasets, on_patch=None):
        self.deployment = copy.deepcopy(deployment)
        self.replicasets = copy.deepcopy(replicasets)
        self.patches = []
        self.deployment_reads = 0
        self.rs_list_calls = []
        self.on_patch = on_patch

    def read_namespaced_deployment(self, name, namespace, _request_timeout=None):
        self.deployment_reads += 1
        assert name == DEPLOYMENT
        assert namespace == NAMESPACE
        return copy.deepcopy(self.deployment)

    def list_namespaced_replica_set(self, namespace, label_selector=None, _request_timeout=None):
        self.rs_list_calls.append({"namespace": namespace, "label_selector": label_selector})
        return {"items": copy.deepcopy(self.replicasets)}

    def patch_namespaced_deployment(self, name, namespace, body, _request_timeout=None):
        self.patches.append({"name": name, "namespace": namespace, "body": copy.deepcopy(body)})
        if self.on_patch is not None:
            self.on_patch(self, copy.deepcopy(body))
        return copy.deepcopy(self.deployment)


def _deployment(
    *,
    revision=3,
    replicas=2,
    ready_replicas=2,
    updated_replicas=2,
    available_replicas=2,
    current_replicas=2,
    generation=3,
    observed_generation=3,
):
    return {
        "metadata": {
            "name": DEPLOYMENT,
            "generation": generation,
            "annotations": {"deployment.kubernetes.io/revision": str(revision)},
        },
        "spec": {
            "replicas": replicas,
            "selector": {"match_labels": {"app": DEPLOYMENT}},
            "template": {
                "metadata": {"labels": {"app": DEPLOYMENT}},
                "spec": {
                    "containers": [
                        {
                            "name": DEPLOYMENT,
                            "image": f"registry.example/market-query-svc:{revision}.0.0",
                            "env": [
                                {"name": "APP_VERSION", "value": f"{revision}.0.0"},
                                {"name": "DEFAULT_LATENCY_MS", "value": "120"},
                            ],
                        }
                    ]
                },
            },
        },
        "status": {
            "replicas": current_replicas,
            "ready_replicas": ready_replicas,
            "updated_replicas": updated_replicas,
            "available_replicas": available_replicas,
            "observed_generation": observed_generation,
        },
    }


def _rs(revision, *, latency="200"):
    return {
        "metadata": {
            "name": f"{DEPLOYMENT}-{revision}",
            "annotations": {"deployment.kubernetes.io/revision": str(revision)},
        },
        "spec": {
            "template": {
                "metadata": {
                    "creationTimestamp": None,
                    "labels": {"app": DEPLOYMENT, "pod-template-hash": f"hash{revision}"},
                    "annotations": {
                        "deployment.kubernetes.io/revision": str(revision),
                        "kubectl.kubernetes.io/restartedAt": "2026-01-01T00:00:00Z",
                        "custom/keep": "kept",
                    },
                },
                "spec": {
                    "containers": [
                        {
                            "name": DEPLOYMENT,
                            "image": f"registry.example/market-query-svc:{revision}.0.0",
                            "env": [
                                {"name": "APP_VERSION", "value": f"{revision}.0.0"},
                                {"name": "DEFAULT_LATENCY_MS", "value": latency},
                            ],
                        }
                    ]
                },
            }
        },
    }


def _patch_controller(*, ready: bool):
    """模拟 Deployment 控制器：应用被 patch 的模板、revision+1，并设置就绪状态。"""

    def apply(api, body):
        api.deployment["spec"]["template"] = copy.deepcopy(body["spec"]["template"])
        current = int(api.deployment["metadata"]["annotations"]["deployment.kubernetes.io/revision"])
        new_revision = current + 1
        api.deployment["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = str(new_revision)
        api.deployment["metadata"]["generation"] = new_revision
        if ready:
            api.deployment["status"].update(
                {
                    "replicas": 2,
                    "ready_replicas": 2,
                    "updated_replicas": 2,
                    "available_replicas": 2,
                    "observed_generation": new_revision,
                }
            )
        else:
            api.deployment["status"].update(
                {
                    "replicas": 2,
                    "ready_replicas": 1,
                    "updated_replicas": 2,
                    "available_replicas": 1,
                    "observed_generation": new_revision,
                }
            )

    return apply


def _model_rs(revision, *, latency="200"):
    """真实 kubernetes 客户端模型构造的 ReplicaSet（camelCase 序列化回归用）。"""
    from kubernetes.client import (
        V1Container,
        V1ContainerPort,
        V1EnvVar,
        V1HTTPGetAction,
        V1LabelSelector,
        V1ObjectMeta,
        V1PodSpec,
        V1PodTemplateSpec,
        V1Probe,
        V1ReplicaSet,
        V1ReplicaSetSpec,
    )

    return V1ReplicaSet(
        metadata=V1ObjectMeta(
            name=f"{DEPLOYMENT}-{revision}",
            annotations={"deployment.kubernetes.io/revision": str(revision)},
        ),
        spec=V1ReplicaSetSpec(
            selector=V1LabelSelector(match_labels={"app": DEPLOYMENT}),
            template=V1PodTemplateSpec(
                metadata=V1ObjectMeta(
                    creation_timestamp=None,
                    labels={"app": DEPLOYMENT, "pod-template-hash": f"hash{revision}"},
                    annotations={
                        "deployment.kubernetes.io/revision": str(revision),
                        "kubectl.kubernetes.io/restartedAt": "2026-01-01T00:00:00Z",
                        "custom/keep": "kept",
                    },
                ),
                spec=V1PodSpec(
                    containers=[
                        V1Container(
                            name=DEPLOYMENT,
                            image=f"registry.example/market-query-svc:{revision}.0.0",
                            env=[
                                V1EnvVar(name="APP_VERSION", value=f"{revision}.0.0"),
                                V1EnvVar(name="DEFAULT_LATENCY_MS", value=latency),
                            ],
                            ports=[V1ContainerPort(container_port=9102)],
                            readiness_probe=V1Probe(
                                http_get=V1HTTPGetAction(path="/healthz", port=9102),
                                initial_delay_seconds=2,
                                period_seconds=5,
                            ),
                        )
                    ]
                ),
            ),
        ),
    )


def _api_exception(status, reason, body):
    """仿 kubernetes.client.ApiException：status/reason/body 三件套。"""

    class _ApiException(Exception):
        def __init__(self):
            super().__init__(f"({status}) Reason: {reason}")
            self.status = status
            self.reason = reason
            self.body = body

    return _ApiException()


def test_k8s_get_rollout_reports_ready_and_metadata():
    fake = FakeAppsApi(_deployment(revision=3), [_rs(3)])
    result = K8sBackend(apps_api=fake).get_rollout(namespace=NAMESPACE, deployment=DEPLOYMENT)

    assert result["action"] == "k8s.get_rollout"
    assert result["namespace"] == NAMESPACE
    assert result["deployment"] == DEPLOYMENT
    assert result["revision"] == 3
    assert result["replicas"] == 2
    assert result["ready_replicas"] == 2
    assert result["updated_replicas"] == 2
    assert result["available_replicas"] == 2
    assert result["image"] == "registry.example/market-query-svc:3.0.0"
    assert result["app_version"] == "3.0.0"
    assert result["default_latency_ms"] == "120"
    assert result["ready"] is True
    assert fake.deployment_reads == 1


def test_k8s_get_rollout_not_ready_when_replicas_short_or_generation_stale():
    short = _deployment(revision=3, ready_replicas=1, available_replicas=1)
    short_result = K8sBackend(apps_api=FakeAppsApi(short, [])).get_rollout()
    assert short_result["ready"] is False
    assert short_result["ready_replicas"] == 1
    assert short_result["replicas"] == 2

    stale = _deployment(revision=3, generation=4, observed_generation=3)
    stale_result = K8sBackend(apps_api=FakeAppsApi(stale, [])).get_rollout()
    assert stale_result["ready"] is False
    assert stale_result["generation"] == 4
    assert stale_result["observed_generation"] == 3


def test_select_target_revision_parses_previous_and_numeric():
    assert _select_target_revision(3, "previous") == 2
    assert _select_target_revision(3, "") == 2
    assert _select_target_revision(4, "2") == 2
    assert _select_target_revision(4, " previous ") == 3


@pytest.mark.parametrize(
    ("current", "to_revision", "code"),
    [
        (1, "previous", "no_previous_revision"),
        (3, "0", "invalid_revision"),
        (3, "3", "invalid_revision"),
        (3, "4", "invalid_revision"),
        (3, "-1", "invalid_revision"),
        (3, "abc", "invalid_revision"),
    ],
)
def test_select_target_revision_rejects_out_of_range(current, to_revision, code):
    with pytest.raises(ExecutorError) as excinfo:
        _select_target_revision(current, to_revision)
    assert excinfo.value.code == code


def test_prepare_rollback_template_removes_controller_fields():
    template = {
        "metadata": {
            "creationTimestamp": None,
            "labels": {"app": DEPLOYMENT, "pod-template-hash": "deadbeef"},
            "annotations": {
                "deployment.kubernetes.io/revision": "2",
                "kubectl.kubernetes.io/restartedAt": "2026-01-01T00:00:00Z",
            },
        },
        "spec": {"containers": [{"name": DEPLOYMENT, "image": "img:2"}]},
    }

    cleaned = prepare_rollback_template(template)

    assert cleaned["metadata"]["labels"] == {"app": DEPLOYMENT}
    assert "annotations" not in cleaned["metadata"]
    assert "creationTimestamp" not in cleaned["metadata"]
    assert cleaned["spec"]["containers"][0]["image"] == "img:2"
    # 不修改入参。
    assert "pod-template-hash" in template["metadata"]["labels"]
    assert "annotations" in template["metadata"]


def test_prepare_rollback_template_real_k8s_model_serializes_camel_case():
    rs = _model_rs(2, latency="250")

    cleaned = prepare_rollback_template(rs.spec.template)

    # 模型自带的 to_dict() 会给出 container_port/readiness_probe 等 snake_case 键，
    # 而 strategic-merge-patch 必须是 camelCase；这里锁死回归。
    raw = json.dumps(cleaned, ensure_ascii=False)
    assert "container_port" not in raw
    assert "readiness_probe" not in raw
    assert "initial_delay_seconds" not in raw
    assert "creation_timestamp" not in raw

    container = cleaned["spec"]["containers"][0]
    assert container["image"] == "registry.example/market-query-svc:2.0.0"
    assert container["ports"] == [{"containerPort": 9102}]
    assert container["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": 9102}
    assert container["readinessProbe"]["initialDelaySeconds"] == 2
    assert container["readinessProbe"]["periodSeconds"] == 5
    assert cleaned["metadata"]["labels"] == {"app": DEPLOYMENT}
    assert cleaned["metadata"].get("annotations") == {"custom/keep": "kept"}
    assert "creationTimestamp" not in cleaned["metadata"]
    # 不修改入参（模型对象保持原样）。
    assert rs.spec.template.metadata.labels["pod-template-hash"] == "hash2"


def test_k8s_rollout_undo_previous_patches_cleaned_template_and_waits_ready():
    fake = FakeAppsApi(
        _deployment(revision=3),
        [_rs(1), _rs(2, latency="250"), _rs(3)],
        on_patch=_patch_controller(ready=True),
    )
    backend = K8sBackend(
        apps_api=fake,
        settle_seconds=0,
        poll_interval_seconds=0.01,
        default_wait_timeout_seconds=2,
    )

    result = backend.rollout_undo(
        namespace=NAMESPACE,
        deployment=DEPLOYMENT,
        to_revision="previous",
        wait_ready=True,
        wait_timeout_seconds=2,
    )

    assert result["action"] == "k8s.rollout_undo"
    assert result["namespace"] == NAMESPACE
    assert result["deployment"] == DEPLOYMENT
    assert result["from_revision"] == 3
    assert result["to_revision"] == 2
    assert result["new_revision"] == 4
    assert result["ready"] is True
    assert result["ready_replicas"] == 2
    assert result["replicas"] == 2
    assert result["image"] == "registry.example/market-query-svc:2.0.0"
    assert result["app_version"] == "2.0.0"
    assert result["default_latency_ms"] == "250"
    assert result["waited_seconds"] == 0.0
    assert result["previous"]["revision"] == 3
    assert result["previous"]["app_version"] == "3.0.0"

    # 找到的是 revision=2 的 ReplicaSet，且 patch 的 template 已清理控制器字段。
    assert len(fake.patches) == 1
    patch = fake.patches[0]
    assert patch["name"] == DEPLOYMENT
    assert patch["namespace"] == NAMESPACE
    assert set(patch["body"].keys()) == {"spec"}
    template = patch["body"]["spec"]["template"]
    labels = template["metadata"]["labels"]
    assert labels == {"app": DEPLOYMENT}
    assert "pod-template-hash" not in labels
    annotations = template["metadata"].get("annotations") or {}
    assert "deployment.kubernetes.io/revision" not in annotations
    assert "kubectl.kubernetes.io/restartedAt" not in annotations
    assert annotations.get("custom/keep") == "kept"
    assert "creationTimestamp" not in template["metadata"]
    assert template["spec"]["containers"][0]["image"] == "registry.example/market-query-svc:2.0.0"
    assert fake.rs_list_calls == [{"namespace": NAMESPACE, "label_selector": f"app={DEPLOYMENT}"}]


def test_k8s_rollout_undo_real_model_replicaset_sends_camel_case_patch():
    fake = FakeAppsApi(
        _deployment(revision=3),
        [_model_rs(1), _model_rs(2, latency="250"), _model_rs(3)],
        on_patch=_patch_controller(ready=True),
    )
    backend = K8sBackend(apps_api=fake, settle_seconds=0, poll_interval_seconds=0.01)

    result = backend.rollout_undo(
        namespace=NAMESPACE,
        deployment=DEPLOYMENT,
        to_revision="previous",
        wait_ready=True,
        wait_timeout_seconds=2,
    )

    assert result["from_revision"] == 3
    assert result["to_revision"] == 2
    assert result["new_revision"] == 4
    assert result["ready"] is True
    assert result["image"] == "registry.example/market-query-svc:2.0.0"
    assert len(fake.patches) == 1
    body = fake.patches[0]["body"]
    raw = json.dumps(body, ensure_ascii=False)
    assert "container_port" not in raw
    assert "readiness_probe" not in raw
    template = body["spec"]["template"]
    container = template["spec"]["containers"][0]
    assert container["image"] == "registry.example/market-query-svc:2.0.0"
    assert container["ports"] == [{"containerPort": 9102}]
    assert container["readinessProbe"]["httpGet"]["path"] == "/healthz"
    assert template["metadata"]["labels"] == {"app": DEPLOYMENT}
    assert template["metadata"].get("annotations") == {"custom/keep": "kept"}


def test_k8s_rollout_undo_times_out_when_deployment_never_ready():
    fake = FakeAppsApi(
        _deployment(revision=3),
        [_rs(1), _rs(2), _rs(3)],
        on_patch=_patch_controller(ready=False),
    )
    backend = K8sBackend(apps_api=fake, settle_seconds=0, poll_interval_seconds=0.01)

    with pytest.raises(ExecutorError) as excinfo:
        backend.rollout_undo(
            namespace=NAMESPACE,
            deployment=DEPLOYMENT,
            to_revision="previous",
            wait_ready=True,
            wait_timeout_seconds=0,
        )

    assert excinfo.value.code == "rollout_timeout"
    assert "超时" in str(excinfo.value)
    assert len(fake.patches) == 1


def test_k8s_rollout_undo_missing_target_replicaset():
    fake = FakeAppsApi(_deployment(revision=3), [_rs(1), _rs(3)])
    backend = K8sBackend(apps_api=fake, settle_seconds=0, poll_interval_seconds=0.01)

    # 使用默认参数：namespace=dutyflow / deployment=market-query-svc / to_revision=previous。
    with pytest.raises(ExecutorError) as excinfo:
        backend.rollout_undo()

    assert excinfo.value.code == "revision_not_found"
    assert "revision 2" in str(excinfo.value)
    assert fake.patches == []


def test_k8s_scope_guards_reject_foreign_targets():
    fake = FakeAppsApi(_deployment(revision=3), [_rs(1), _rs(2), _rs(3)])
    backend = K8sBackend(apps_api=fake)

    with pytest.raises(ScopeError) as ns_exc:
        backend.get_rollout(namespace="kube-system", deployment=DEPLOYMENT)
    assert ns_exc.value.code == "out_of_scope"

    with pytest.raises(ScopeError) as dep_exc:
        backend.get_rollout(namespace=NAMESPACE, deployment="other-svc")
    assert dep_exc.value.code == "out_of_scope"

    with pytest.raises(ScopeError):
        backend.rollout_undo(namespace="default", deployment=DEPLOYMENT)
    with pytest.raises(ScopeError):
        backend.rollout_undo(namespace=NAMESPACE, deployment="coredns")

    assert fake.deployment_reads == 0
    assert fake.patches == []


def test_k8s_api_error_surfaces_api_server_status_message():
    exc = _api_exception(
        500,
        "Internal Server Error",
        json.dumps(
            {
                "kind": "Status",
                "status": "Failure",
                "message": 'unable to find api field in struct ContainerPort for the json field "container_port"',
                "code": 500,
            }
        ),
    )

    err = K8sBackend._api_error(exc, "回滚 Deployment dutyflow/market-query-svc")

    assert err.code == "k8s_api_error"
    assert "500" in str(err)
    assert "unable to find api field" in str(err)
    assert "container_port" in str(err)


def test_k8s_api_error_keeps_rbac_hint_and_appends_forbidden_detail():
    exc = _api_exception(
        403,
        "Forbidden",
        json.dumps(
            {
                "message": 'deployments.apps "market-query-svc" is forbidden: User "system:serviceaccount:dutyflow:dutyflow-executor" cannot patch resource',
            }
        ),
    )

    err = K8sBackend._api_error(exc, "回滚 Deployment dutyflow/market-query-svc")

    assert err.code == "k8s_forbidden"
    assert "RBAC" in str(err)
    assert "cannot patch resource" in str(err)


# ---------------------------------------------------------------------------
# D. NginxMaintenanceBackend：Fake CoreV1Api
# ---------------------------------------------------------------------------
class FakeCoreApi:
    def __init__(self, data=None):
        self.patches = []
        self.data = dict(data or {})

    def read_namespaced_config_map(self, name, namespace):
        return SimpleNamespace(data=dict(self.data))

    def patch_namespaced_config_map(self, name, namespace, body, _request_timeout=None):
        self.patches.append({"name": name, "namespace": namespace, "body": copy.deepcopy(body)})
        self.data.update(body.get("data") or {})
        return SimpleNamespace(data=dict(self.data))


def _nginx_backend(core_api):
    return NginxMaintenanceBackend(
        namespace="dutyflow",
        configmap="market-entry-conf",
        core_api=core_api,
    )


def test_nginx_enable_maintenance_patches_mode_and_html():
    fake = FakeCoreApi()
    result = _nginx_backend(fake).enable_maintenance("market-query-svc", "维护中")

    assert result["action"] == "nginx.enable_maintenance"
    assert result["upstream"] == "market-query-svc"
    assert result["mode"] == "maintenance"
    assert result["message"] == "维护中"
    assert result["configmap"] == "dutyflow/market-entry-conf"
    assert result["expected_status"] == 503

    assert len(fake.patches) == 1
    patch = fake.patches[0]
    assert patch["name"] == "market-entry-conf"
    assert patch["namespace"] == "dutyflow"
    data = patch["body"]["data"]
    assert set(data.keys()) == {"mode", "maintenance.html"}
    assert data["mode"] == "maintenance"
    html = data["maintenance.html"]
    assert "维护中" in html
    assert "503" in html
    assert "Service Unavailable" in html
    assert fake.data["mode"] == "maintenance"


def test_nginx_enable_maintenance_defaults_message_and_escapes_html():
    fake = FakeCoreApi()
    backend = _nginx_backend(fake)

    default_result = backend.enable_maintenance("market-query-svc", "")
    default_html = fake.patches[-1]["body"]["data"]["maintenance.html"]
    assert default_result["message"] == "系统维护中，请稍后再试"
    assert "系统维护中，请稍后再试" in default_html

    backend.enable_maintenance("market-query-svc", "<script>alert(1)</script>")
    escaped_html = fake.patches[-1]["body"]["data"]["maintenance.html"]
    assert "<script>" not in escaped_html
    assert "&lt;script&gt;" in escaped_html


def test_nginx_disable_maintenance_patches_mode_normal():
    fake = FakeCoreApi({"mode": "maintenance", "maintenance.html": "<html>old</html>"})
    result = _nginx_backend(fake).disable_maintenance("market-query-svc")

    assert result["action"] == "nginx.disable_maintenance"
    assert result["upstream"] == "market-query-svc"
    assert result["mode"] == "normal"
    assert result["configmap"] == "dutyflow/market-entry-conf"
    assert result["expected_status"] == 200
    assert len(fake.patches) == 1
    assert fake.patches[0]["body"] == {"data": {"mode": "normal"}}
    assert fake.data["mode"] == "normal"


def test_nginx_rejects_out_of_scope_upstream():
    fake = FakeCoreApi()
    backend = _nginx_backend(fake)

    with pytest.raises(ScopeError) as excinfo:
        backend.enable_maintenance("evil-upstream", "x")
    assert excinfo.value.code == "out_of_scope"
    assert "evil-upstream" in str(excinfo.value)

    with pytest.raises(ScopeError):
        backend.disable_maintenance("evil-upstream")
    with pytest.raises(ScopeError):
        backend.enable_maintenance("", "x")

    assert fake.patches == []


def test_nginx_patch_error_surfaces_api_server_status_message():
    class _FailingCoreApi:
        def patch_namespaced_config_map(self, *args, **kwargs):
            raise _api_exception(
                500,
                "Internal Server Error",
                json.dumps({"message": 'ConfigMap "market-entry-conf" is invalid'}),
            )

    with pytest.raises(ExecutorError) as excinfo:
        _nginx_backend(_FailingCoreApi()).disable_maintenance("market-query-svc")

    assert excinfo.value.code == "nginx_patch_failed"
    assert "ConfigMap" in str(excinfo.value)
    assert "invalid" in str(excinfo.value)


# ---------------------------------------------------------------------------
# E. nginx_reloader：desired_files / sync_once（tmp_path + Fake CoreV1Api）
# ---------------------------------------------------------------------------
def test_desired_files_chooses_mode_specific_config_and_fallback_html():
    mode, conf, html = desired_files(
        {
            "mode": "maintenance",
            "mode-normal.conf": "NORMAL",
            "mode-maintenance.conf": "MAINT",
            "maintenance.html": "<html>maint</html>",
        }
    )
    assert (mode, conf, html) == ("maintenance", "MAINT", "<html>maint</html>")

    # 非法 mode 回退 normal，并使用 mode-normal.conf。
    mode2, conf2, html2 = desired_files(
        {"mode": "BOGUS", "mode-normal.conf": "NORMAL", "mode-maintenance.conf": "MAINT"}
    )
    assert mode2 == "normal"
    assert conf2 == "NORMAL"
    assert html2 == FALLBACK_MAINTENANCE_HTML

    # 缺 maintenance.html 时使用 FALLBACK。
    mode3, conf3, html3 = desired_files({"mode": "maintenance", "mode-maintenance.conf": "MAINT"})
    assert mode3 == "maintenance"
    assert conf3 == "MAINT"
    assert html3 == FALLBACK_MAINTENANCE_HTML
    assert "行情服务维护中" in FALLBACK_MAINTENANCE_HTML


def _reloader_env(tmp_path, *, with_pid=True):
    proc_root = tmp_path / "proc"
    proc_root.mkdir(parents=True, exist_ok=True)
    pid_file = tmp_path / "nginx.pid"
    if with_pid:
        (proc_root / "4242").mkdir()
        pid_file.write_text("4242", encoding="utf-8")
    return {
        "namespace": "dutyflow",
        "configmap": "market-entry-conf",
        "conf_dir": str(tmp_path / "conf"),
        "html_dir": str(tmp_path / "html"),
        "proc_root": str(proc_root),
        "pid_file": str(pid_file),
    }


def test_sync_once_writes_files_reloads_and_skips_unchanged(tmp_path):
    env = _reloader_env(tmp_path)
    fake = FakeCoreApi(
        {
            "mode": "normal",
            "mode-normal.conf": "server { listen 80; }",
            "mode-maintenance.conf": "server { return 503; }",
            "maintenance.html": "<html>维护</html>",
        }
    )
    reloads = []
    state = {}

    def fake_reload(pid):
        reloads.append(pid)

    first = sync_once(fake, reload=fake_reload, state=state, **env)
    assert first["mode"] == "normal"
    assert first["changed"] is True
    assert first["reloaded"] is True
    assert first["nginx_pid"] == 4242
    assert first["mode_path"] == os.path.join(env["conf_dir"], "mode.conf")
    assert first["html_path"] == os.path.join(env["html_dir"], "maintenance.html")
    assert Path(first["mode_path"]).read_text(encoding="utf-8") == "server { listen 80; }"
    assert Path(first["html_path"]).read_text(encoding="utf-8") == "<html>维护</html>"
    assert reloads == [4242]
    assert state["mode"] == "normal"

    # 内容不变：不写文件、不 reload。
    second = sync_once(fake, reload=fake_reload, state=state, **env)
    assert second["changed"] is False
    assert second["reloaded"] is False
    assert second["nginx_pid"] is None
    assert reloads == [4242]

    # 内容变更：重写并再次 reload。
    fake.data.update({"mode": "maintenance", "maintenance.html": "<html>维护2</html>"})
    third = sync_once(fake, reload=fake_reload, state=state, **env)
    assert third["mode"] == "maintenance"
    assert third["changed"] is True
    assert third["reloaded"] is True
    assert third["nginx_pid"] == 4242
    assert reloads == [4242, 4242]
    assert Path(third["mode_path"]).read_text(encoding="utf-8") == "server { return 503; }"
    assert Path(third["html_path"]).read_text(encoding="utf-8") == "<html>维护2</html>"
    assert state["mode"] == "maintenance"


def test_sync_once_without_nginx_pid_writes_files_without_reload(tmp_path):
    env = _reloader_env(tmp_path, with_pid=False)
    fake = FakeCoreApi(
        {"mode": "normal", "mode-normal.conf": "NORMAL", "maintenance.html": "<html>n</html>"}
    )
    reloads = []
    state = {}

    result = sync_once(fake, reload=lambda pid: reloads.append(pid), state=state, **env)

    assert result["changed"] is True
    assert result["reloaded"] is False
    assert result["nginx_pid"] is None
    assert reloads == []
    assert Path(result["mode_path"]).read_text(encoding="utf-8") == "NORMAL"
    assert Path(result["html_path"]).read_text(encoding="utf-8") == "<html>n</html>"


@pytest.mark.parametrize("data", [{"mode": "normal"}, {"mode": "maintenance"}])
def test_sync_once_raises_when_mode_config_missing(tmp_path, data):
    env = _reloader_env(tmp_path)
    fake = FakeCoreApi(data)

    with pytest.raises(RuntimeError, match="missing mode config"):
        sync_once(fake, reload=lambda pid: None, state={}, **env)

    # 异常发生在写文件之前，不会留下半成品配置。
    assert not Path(env["conf_dir"]).exists()


# ---------------------------------------------------------------------------
# F. Runbook DSL：http.check 新参数与 http://market-entry/ 白名单
# ---------------------------------------------------------------------------
DEFAULT_HTTP_PARAMS = {
    "url": "http://market-query-svc:9102/healthz",
    "expect_status": 200,
    "max_duration_ms": 800,
    "attempts": 2,
    "interval_ms": 100,
}


def _http_params(**overrides):
    params = dict(DEFAULT_HTTP_PARAMS)
    params.update(overrides)
    return params


def _runbook_dict(*, http_params=None, name="http-check-dsl"):
    return {
        "name": name,
        "title": "HTTP 校验 DSL 测试",
        "version": "1.0",
        "description": "测试 http.check 的 M4 参数校验与白名单",
        "risk": "medium",
        "destructive": False,
        "service": "market-query-svc",
        "preconditions": [{"kind": "incident_not_resolved", "description": "事故未恢复"}],
        "blast_radius": {
            "services": ["market-query-svc"],
            "scope": "仅测试 HTTP 校验步骤",
            "user_impact": "无实际影响",
            "data_risk": "无数据变更",
            "reversible": True,
        },
        "steps": [
            {
                "id": "s1",
                "title": "读取发布状态",
                "action": "k8s.get_rollout",
                "params": {"namespace": "dutyflow", "deployment": "market-query-svc"},
            },
            {
                "id": "h1",
                "title": "健康检查",
                "action": "http.check",
                "params": dict(http_params) if http_params is not None else _http_params(),
            },
        ],
    }


def _http_step(runbook):
    steps = [step for step in runbook.steps if step.action == "http.check"]
    assert len(steps) == 1
    return steps[0]


def test_http_check_accepts_m4_retry_and_latency_params():
    runbook = Runbook.model_validate(_runbook_dict())
    step = _http_step(runbook)

    assert step.params == {
        "url": "http://market-query-svc:9102/healthz",
        "expect_status": 200,
        "max_duration_ms": 800,
        "attempts": 2,
        "interval_ms": 100,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_duration_ms": 50},
        {"max_duration_ms": 30000},
        {"max_duration_ms": None},
        {"attempts": 1},
        {"attempts": 10},
        {"interval_ms": 0},
        {"interval_ms": 5000},
        {"url": "http://market-entry/"},
        {"url": "http://market-entry/healthz"},
        {"expect_status": 503},
    ],
)
def test_http_check_accepts_boundary_values(overrides):
    runbook = Runbook.model_validate(_runbook_dict(http_params=_http_params(**overrides)))
    step = _http_step(runbook)

    for key, expected in overrides.items():
        assert step.params[key] == expected


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"max_duration_ms": 49}, "max_duration_ms"),
        ({"max_duration_ms": 30001}, "max_duration_ms"),
        ({"max_duration_ms": "800"}, "max_duration_ms"),
        ({"max_duration_ms": 800.5}, "max_duration_ms"),
        ({"max_duration_ms": True}, "max_duration_ms"),
        ({"attempts": 0}, "attempts"),
        ({"attempts": 11}, "attempts"),
        ({"attempts": "2"}, "attempts"),
        ({"interval_ms": -1}, "interval_ms"),
        ({"interval_ms": 5001}, "interval_ms"),
        ({"interval_ms": "100"}, "interval_ms"),
        ({"url": "http://evil.example/healthz"}, "http url"),
        ({"url": "http://market-query-svc:9102/healthz x"}, "whitespace"),
        ({"foo": "bar"}, "unknown params"),
    ],
)
def test_http_check_rejects_invalid_params(overrides, match):
    data = _runbook_dict(http_params=_http_params(**overrides))

    with pytest.raises(ValidationError) as excinfo:
        Runbook.model_validate(data)

    assert match in str(excinfo.value)


def test_load_runbooks_wraps_dsl_errors_in_runbook_load_error(tmp_path):
    data = _runbook_dict(
        name="bad-http-check",
        http_params=_http_params(attempts=0),
    )
    (tmp_path / "bad-http-check.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    with pytest.raises(RunbookLoadError) as excinfo:
        load_runbooks(tmp_path)

    message = str(excinfo.value)
    assert "bad-http-check.yaml" in message
    assert "DSL 校验失败" in message
    assert "attempts" in message


def test_load_runbooks_accepts_market_entry_http_check_from_tmp_file(tmp_path):
    data = _runbook_dict(
        name="maintenance-entry-check",
        http_params=_http_params(
            url="http://market-entry/",
            expect_status=503,
            max_duration_ms=1500,
            attempts=3,
            interval_ms=100,
        ),
    )
    (tmp_path / "maintenance-entry-check.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    loaded = load_runbooks(tmp_path)

    assert set(loaded) == {"maintenance-entry-check"}
    step = _http_step(loaded["maintenance-entry-check"])
    assert step.params["url"] == "http://market-entry/"
    assert step.params["expect_status"] == 503
    assert step.params["max_duration_ms"] == 1500
    assert step.params["attempts"] == 3
    assert step.params["interval_ms"] == 100


def test_repository_runbooks_all_load_with_expected_names_and_http_params():
    runbooks = load_runbooks()

    assert set(runbooks) == {
        "close-maintenance-page",
        "inspect-market-query",
        "open-maintenance-page",
        "rollback-market-query",
    }
    assert len(runbooks) == 4
    yaml_files = sorted([*DEFAULT_RUNBOOKS_DIR.glob("*.yaml"), *DEFAULT_RUNBOOKS_DIR.glob("*.yml")])
    assert [path.stem for path in yaml_files] == sorted(runbooks)

    for name, runbook in runbooks.items():
        assert runbook.name == name
        for step in [*runbook.steps, *runbook.verification, *runbook.rollback]:
            if step.action != "http.check":
                continue
            assert step.params["url"].startswith(ALLOWED_HTTP_PREFIXES)
            assert 1 <= step.params["attempts"] <= 10
            assert 0 <= step.params["interval_ms"] <= 5000
            assert 100 <= step.params["expect_status"] <= 599
            if step.params["max_duration_ms"] is not None:
                assert 50 <= step.params["max_duration_ms"] <= 30000

    close = runbooks["close-maintenance-page"]
    urls = {step.params["url"] for step in close.steps if step.action == "http.check"}
    assert "http://market-entry/" in urls
    assert any(
        step.params["max_duration_ms"] == 800
        for step in close.steps
        if step.action == "http.check"
    )
