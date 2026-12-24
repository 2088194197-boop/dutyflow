#!/usr/bin/env python3
"""校验 runbooks/*.yaml 是否合法、快照指纹是否可复算（M3）。

用法（项目根目录）：
    docker compose exec app python scripts/validate_runbooks.py
    .venv\\Scripts\\python.exe scripts\\validate_runbooks.py --json

说明：
- 读取 runbooks/ 下全部 .yaml，按 app/runbooks.py 的 Pydantic DSL 校验；失败时列出全部错误并以退出码 1 结束。
- 输出每个预案的 name / 版本 / 风险 / 是否破坏性 / 步骤数 / 验证数 / 回滚数 / 快照 SHA-256。
- 部署前建议执行；launch 时 app 启动也会加载同一目录（加载失败会拒绝启动）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="校验 DutyFlow Runbook YAML")
    parser.add_argument("--dir", default=None, help="runbooks 目录（默认仓库根 runbooks/）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出（便于脚本/证据归档）")
    args = parser.parse_args(argv)

    try:
        from app.runbooks import DEFAULT_RUNBOOKS_DIR, RunbookLoadError, load_runbooks
    except ImportError as exc:  # pragma: no cover - 环境缺依赖时给出可执行提示
        print(f"[validate_runbooks] FAILED: 缺少依赖（{exc}）。请在 app 容器内执行：docker compose exec app python scripts/validate_runbooks.py", file=sys.stderr)
        return 1

    base = Path(args.dir).resolve() if args.dir else DEFAULT_RUNBOOKS_DIR
    try:
        runbooks = load_runbooks(base)
    except RunbookLoadError as exc:
        print(f"[validate_runbooks] FAILED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"[validate_runbooks] FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    rows = []
    for name in sorted(runbooks):
        rb = runbooks[name]
        data = rb.to_dict()
        rows.append(
            {
                "name": rb.name,
                "title": rb.title,
                "version": rb.version,
                "risk": rb.risk,
                "destructive": bool(rb.destructive),
                "service": rb.service,
                "steps": len(rb.steps),
                "verification": len(rb.verification),
                "rollback": len(rb.rollback or []),
                "sha256": data["sha256"],
            }
        )
    if args.json:
        print(json.dumps({"ok": True, "directory": str(base), "count": len(rows), "runbooks": rows}, ensure_ascii=False, indent=2))
        return 0

    print(f"[validate_runbooks] {len(rows)} 个预案校验通过（{base}）")
    for row in rows:
        print(
            f"  - {row['name']:<26} v{row['version']:<5} risk={row['risk']:<6} "
            f"destructive={'yes' if row['destructive'] else 'no ':<3} steps={row['steps']} "
            f"verify={row['verification']} rollback={row['rollback']} sha={row['sha256'][:12]}…"
        )
        print(f"      {row['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
