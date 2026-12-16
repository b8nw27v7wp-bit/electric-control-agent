"""`switchboard set ... --dry-run` 的离线回归。

预演必须只做策略判定：不写硬件、不写审计、不出现「已执行」。
放行、越界拒绝、确认要求、无需确认的开关量各覆盖一条。

测试用临时 config 目录（pull 刷新、审计关闭），每个用例都是新进程，
因此 `min_interval` 没有历史写入、判定只取决于档案初值与策略规则。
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


def run_set(
    config_dir: Path, device: str, point: str, value: str, *args: str
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONIOENCODING": "utf-8",
    }
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "switchboard.cli",
            "set",
            device,
            point,
            value,
            "--config",
            str(config_dir),
            "--dry-run",
            *args,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )


def test_dry_run_allows_in_range_value_without_writing(tmp_path) -> None:
    proc = run_set(make_config(tmp_path), "heat_exchanger_plant", "hx_1_valve_setpoint", "60")

    assert proc.returncode == 0, proc.stderr
    assert "预演" in proc.stdout
    assert "allow" in proc.stdout
    assert "已执行" not in proc.stdout


def test_dry_run_denies_out_of_range_value(tmp_path) -> None:
    proc = run_set(make_config(tmp_path), "heat_exchanger_plant", "hx_1_valve_setpoint", "200")

    assert proc.returncode == 1
    assert "deny" in proc.stdout or "range" in proc.stdout


def test_dry_run_reports_confirm_requirement(tmp_path) -> None:
    proc = run_set(make_config(tmp_path), "dhw_plant", "dhw_low_zone_pump_enable", "off")

    assert proc.returncode == 1
    assert "confirm" in proc.stdout


def test_dry_run_allows_fresh_air_fan_without_confirm(tmp_path) -> None:
    """新风机房送风机不在 require_confirm 范围，应直接放行。"""
    proc = run_set(make_config(tmp_path), "fresh_air_plant", "fresh_air_unit_1_enable", "off")

    assert proc.returncode == 0, proc.stderr
    assert "allow" in proc.stdout
    assert "已执行" not in proc.stdout
