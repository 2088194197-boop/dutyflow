from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import seed_users  # noqa: E402


def test_demo_credentials_stay_fixed_across_runs(tmp_path):
    out = tmp_path / "demo_users.txt"

    assert seed_users.main(["--demo", "--out", str(out), "--no-print"]) == 0
    first = out.read_text(encoding="utf-8")
    passwords = seed_users._read_demo_file(out)
    assert set(passwords) == {"oncall", "approver1", "approver2"}
    assert all(len(p) >= seed_users.MIN_PASSWORD_LENGTH for p in passwords.values())

    # 第二次运行必须复用已有密码，文件内容不变（部署/重启不会轮换）。
    assert seed_users.main(["--demo", "--out", str(out), "--no-print"]) == 0
    assert out.read_text(encoding="utf-8") == first
    assert seed_users._read_demo_file(out) == passwords

    # --rotate 才重新随机。
    assert seed_users.main(["--demo", "--out", str(out), "--no-print", "--rotate"]) == 0
    rotated = seed_users._read_demo_file(out)
    assert set(rotated) == {"oncall", "approver1", "approver2"}
    assert rotated != passwords


def test_demo_credentials_can_be_customized_via_file(tmp_path):
    out = tmp_path / "demo_users.txt"
    fixed = {
        "oncall": "FixedOncall-123",
        "approver1": "FixedApprover1-123",
        "approver2": "FixedApprover2-123",
    }
    out.write_text(
        "# 自定义固定凭据\n" + "\n".join(f"{u}={p}" for u, p in fixed.items()) + "\n",
        encoding="utf-8",
    )

    assert seed_users.main(["--demo", "--out", str(out), "--no-print"]) == 0
    # 不轮换：文件中的固定密码被原样复用并写回同一组值。
    assert seed_users._read_demo_file(out) == fixed
    assert "oncall=FixedOncall-123" in out.read_text(encoding="utf-8")


def test_demo_credentials_file_with_short_password_is_rejected(tmp_path):
    out = tmp_path / "demo_users.txt"
    out.write_text("oncall=short\n", encoding="utf-8")
    assert seed_users.main(["--demo", "--out", str(out), "--no-print"]) == 1
