"""`switchboard policy check` 的离线回归。

用子进程跑真实 CLI：配置合法时退出 0 并打印摘要；档案/策略引用错误
与 YAML 语法错误都必须是退出码 2（配置错误），不能静默放行。

测试用临时 config 目录，不动仓库里的 audit 记录。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def make_config(tmp_path: Path) -> Path:
    """复制仓库 config，改成适合测试的 runtime 设置。"""
    target = tmp_path / "config"
    shutil.copytree(ROOT / "config", target)
    runtime_path = target / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime["state_refresh"]["mode"] = "pull"
    runtime["audit"]["enabled"] = False
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return target


def run_cli(config_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONIOENCODING": "utf-8",
    }
    return subprocess.run(
        [sys.executable, "-m", "switchboard.cli", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )


def test_policy_check_passes_for_valid_config(tmp_path) -> None:
    config_dir = make_config(tmp_path)
    proc = run_cli(config_dir, "policy", "check", "--config", str(config_dir))

    assert proc.returncode == 0, proc.stderr
    assert "策略校验通过" in proc.stdout


def test_policy_check_rejects_unknown_point_reference(tmp_path) -> None:
    config_dir = make_config(tmp_path)
    policy_path = config_dir / "policy.yaml"
    policy_path.write_text(
        policy_path.read_text(encoding="utf-8")
        + "\n  - id: BAD\n    type: range\n    device: relay_board_1\n"
        + "    points: [nope]\n    min: 0\n    max: 1\n",
        encoding="utf-8",
    )

    proc = run_cli(config_dir, "policy", "check", "--config", str(config_dir))

    assert proc.returncode == 2
    assert "策略" in proc.stderr or "不存在" in proc.stderr


def test_policy_check_rejects_invalid_yaml(tmp_path) -> None:
    config_dir = make_config(tmp_path)
    policy_path = config_dir / "policy.yaml"
    policy_path.write_text(
        policy_path.read_text(encoding="utf-8") + "\nrules: [\n",
        encoding="utf-8",
    )

    proc = run_cli(config_dir, "policy", "check", "--config", str(config_dir))

    assert proc.returncode == 2
