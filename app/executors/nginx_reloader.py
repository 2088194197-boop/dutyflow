"""market-entry 的 Nginx reload sidecar。

market-entry Pod 里有两个容器（shareProcessNamespace: true）：
  - nginx:1.27-alpine：等待 /etc/nginx/conf.d/mode.conf 出现后 exec nginx -g 'daemon off;'
  - dutyflow-app 镜像里的本模块：每 2 秒读一次 ConfigMap market-entry-conf（mode / mode-normal.conf /
    mode-maintenance.conf / maintenance.html），内容有变化就原子写文件并向 Nginx master 发 SIGHUP。

为什么不让执行器直接改 Nginx：执行器只 patch ConfigMap（K8s RBAC 最小权限），
reloader 与 Nginx 同 Pod 共享进程命名空间与 emptyDir，热加载不重启 Pod、不中断连接。
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_NAMESPACE = "dutyflow"
DEFAULT_CONFIGMAP = "market-entry-conf"
DEFAULT_CONF_DIR = "/etc/nginx/conf.d"
DEFAULT_HTML_DIR = "/usr/share/nginx/html"
DEFAULT_PID_FILE = "/tmp/nginx.pid"
DEFAULT_INTERVAL_SECONDS = 2.0

FALLBACK_MAINTENANCE_HTML = (
    "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
    "<title>服务维护中 · DutyFlow</title></head>"
    "<body style=\"font-family:sans-serif;background:#0c1915;color:#f2eee5;padding:48px\">"
    "<h1>行情服务维护中</h1><p>系统维护中，请稍后再试。</p></body></html>"
)


def _env(name: str, default: str) -> str:
    value = (os.getenv(name) or "").strip()
    return value or default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def desired_files(data: Dict[str, str]) -> Tuple[str, str, str]:
    """从 ConfigMap data 计算 (mode, mode_conf, maintenance_html)。"""
    data = data or {}
    mode = (data.get("mode") or "normal").strip().lower()
    if mode not in ("normal", "maintenance"):
        mode = "normal"
    if mode == "maintenance":
        conf = data.get("mode-maintenance.conf") or ""
    else:
        conf = data.get("mode-normal.conf") or ""
    html = data.get("maintenance.html") or FALLBACK_MAINTENANCE_HTML
    return mode, conf, html


def _write_if_changed(path: str, content: str) -> bool:
    """内容变化才写（先写临时文件再原子替换）；返回是否写入。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            if handle.read() == content:
                return False
    except FileNotFoundError:
        pass
    except OSError:
        pass
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)
    return True


def find_nginx_master_pid(proc_root: str = "/proc", pid_file: Optional[str] = None) -> Optional[int]:
    """优先读 pid 文件；否则扫描 /proc/*/cmdline 找 'nginx: master process'。"""
    if pid_file:
        try:
            with open(pid_file, "r", encoding="utf-8") as handle:
                pid = int(handle.read().strip())
            if pid > 0 and os.path.exists(f"{proc_root}/{pid}"):
                return pid
        except (OSError, ValueError):
            pass
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return None
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"{proc_root}/{entry}/cmdline", "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "ignore")
        if "nginx: master process" in cmdline:
            return int(entry)
    return None


def reload_nginx(pid: int) -> None:
    os.kill(pid, signal.SIGHUP)


def _default_core_api():
    from kubernetes import client, config

    try:
        config.load_incluster_config()
    except Exception:
        config.load_kube_config()
    return client.CoreV1Api()


def sync_once(
    core_api: Any,
    *,
    namespace: str,
    configmap: str,
    conf_dir: str,
    html_dir: str,
    pid_file: Optional[str],
    proc_root: str = "/proc",
    reload: Callable[[int], None] = reload_nginx,
    state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """同步一次：读 ConfigMap → 写文件 → 必要时 SIGHUP。返回本次结果（供日志/测试）。"""
    state = state if state is not None else {}
    data = (
        core_api.read_namespaced_config_map(configmap, namespace).data or {}
    )
    mode, mode_conf, maintenance_html = desired_files(data)
    if not mode_conf.strip():
        raise RuntimeError(f"configmap {namespace}/{configmap} missing mode config for mode={mode}")
    mode_path = os.path.join(conf_dir, "mode.conf")
    html_path = os.path.join(html_dir, "maintenance.html")
    changed_conf = _write_if_changed(mode_path, mode_conf)
    changed_html = _write_if_changed(html_path, maintenance_html)
    changed = changed_conf or changed_html
    reloaded = False
    nginx_pid = None
    if changed:
        nginx_pid = find_nginx_master_pid(proc_root=proc_root, pid_file=pid_file)
        if nginx_pid is not None:
            try:
                reload(nginx_pid)
                reloaded = True
            except ProcessLookupError:
                nginx_pid = None
                logger.warning("nginx master not found while reloading; will retry on next change")
        last_mode = state.get("mode")
        if last_mode != mode:
            logger.info("market-entry mode -> %s (pid=%s reloaded=%s)", mode, nginx_pid, reloaded)
        state["mode"] = mode
    state.setdefault("mode", mode)
    state["last_sync"] = time.time()
    return {
        "mode": mode,
        "changed": changed,
        "reloaded": reloaded,
        "nginx_pid": nginx_pid,
        "mode_path": mode_path,
        "html_path": html_path,
    }


def run_forever(
    *,
    stop_event: Optional[threading.Event] = None,
    core_api: Any = None,
    namespace: Optional[str] = None,
    configmap: Optional[str] = None,
    conf_dir: Optional[str] = None,
    html_dir: Optional[str] = None,
    pid_file: Optional[str] = None,
    interval_seconds: Optional[float] = None,
    proc_root: str = "/proc",
    reload: Callable[[int], None] = reload_nginx,
    max_cycles: Optional[int] = None,
) -> None:
    stop = stop_event or threading.Event()
    ns = namespace or _env("NGINX_NAMESPACE", DEFAULT_NAMESPACE)
    cm = configmap or _env("NGINX_CONFIGMAP", DEFAULT_CONFIGMAP)
    conf = conf_dir or _env("NGINX_CONF_DIR", DEFAULT_CONF_DIR)
    html = html_dir or _env("NGINX_HTML_DIR", DEFAULT_HTML_DIR)
    pid = pid_file if pid_file is not None else _env("NGINX_PID_FILE", DEFAULT_PID_FILE)
    interval = float(interval_seconds if interval_seconds is not None else _env_float("RELOAD_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS))
    api = core_api
    if api is None:
        api = _default_core_api()
    state: Dict[str, Any] = {}
    logger.info("nginx reloader starting: configmap=%s/%s conf_dir=%s html_dir=%s interval=%.1fs", ns, cm, conf, html, interval)
    cycles = 0
    last_error = None
    while not stop.is_set():
        cycles += 1
        try:
            result = sync_once(
                api,
                namespace=ns,
                configmap=cm,
                conf_dir=conf,
                html_dir=html,
                pid_file=pid,
                proc_root=proc_root,
                reload=reload,
                state=state,
            )
            if last_error is not None:
                logger.info("nginx reloader recovered after error: %s", last_error)
                last_error = None
            if result["changed"] and not result["reloaded"]:
                logger.warning("mode files updated but nginx master not ready yet; will reload on next change")
        except Exception as exc:  # noqa: BLE001 - sidecar 永不因单次失败退出
            message = f"{type(exc).__name__}: {exc}"
            if message != last_error:
                logger.error("nginx reloader sync failed: %s", message)
                last_error = message
        if max_cycles is not None and cycles >= max_cycles:
            break
        stop.wait(interval)
    logger.info("nginx reloader stopped after %s cycle(s)", cycles)


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="DutyFlow market-entry Nginx reload sidecar")
    parser.add_argument("--once", action="store_true", help="同步一次后退出")
    args = parser.parse_args(argv)
    settings_log_level = (os.getenv("LOG_LEVEL") or "INFO").upper()
    logging.basicConfig(
        stream=sys.stdout,
        level=getattr(logging, settings_log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.once:
        api = _default_core_api()
        ns = _env("NGINX_NAMESPACE", DEFAULT_NAMESPACE)
        cm = _env("NGINX_CONFIGMAP", DEFAULT_CONFIGMAP)
        result = sync_once(
            api,
            namespace=ns,
            configmap=cm,
            conf_dir=_env("NGINX_CONF_DIR", DEFAULT_CONF_DIR),
            html_dir=_env("NGINX_HTML_DIR", DEFAULT_HTML_DIR),
            pid_file=_env("NGINX_PID_FILE", DEFAULT_PID_FILE),
        )
        print(f"[nginx-reloader] {result}")
        return 0
    stop = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("received signal %s, stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    run_forever(stop_event=stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
