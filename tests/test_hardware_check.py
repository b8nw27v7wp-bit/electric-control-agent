"""现场验收脚本（M6.2 / M6.7）的离线回归。

脚本本身用子进程跑，确保测到的是真实 CLI 行为而不是内部函数：
默认只读、期望值不符时非零退出、写入与急停只有显式参数才发生、
little 字序设备也能被正确核对。

测试用临时 config 目录：state_refresh 改 pull（不起后台轮询），审计关掉
（不往仓库的 audit/audit.jsonl 里写东西）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "hardware_check.py"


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


def run_check(config_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # 子进程 stdout 走管道时使用平台默认编码；显式让 Python 用 UTF-8，
    # 否则中文检查项在 Windows 上会按 cp936 写出、这里按 UTF-8 解码而报错。
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(config_dir), "--json", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )


def report_of(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert proc.returncode in {0, 1}, proc.stderr
    return json.loads(proc.stdout)


def test_read_only_check_passes_without_any_write(tmp_path) -> None:
    proc = run_check(make_config(tmp_path))
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["ok"] is True
    assert report["writes"] == []
    assert report["estop"] == [], "没有 --estop 就绝不能断开输出"
    # 配置里只有 8 个医院机房档案，只读检查必须全部覆盖
    assert {
        "chiller_plant",
        "dhw_plant",
        "fresh_air_plant",
        "heat_exchanger_plant",
        "heating_plant",
        "medical_gas_plant",
        "power_distribution_room",
        "water_pump_room",
    } <= {row["device"] for row in report["reads"]}
    assert all(row["quality"] == "good" for row in report["reads"])


def test_expect_raw_mismatch_fails_with_nonzero_exit(tmp_path) -> None:
    proc = run_check(
        make_config(tmp_path),
        "--expect-raw",
        "power_distribution_room.main_breaker_run=0x0000",
    )
    report = report_of(proc)

    assert proc.returncode == 1
    assert report["ok"] is False
    failed = [item for item in report["checks"] if not item["ok"]]
    assert len(failed) == 1
    assert failed[0]["name"].startswith("原始字 power_distribution_room.main_breaker_run")


def test_expect_value_passes(tmp_path) -> None:
    proc = run_check(
        make_config(tmp_path),
        "--expect",
        "fresh_air_plant.fresh_air_unit_1_temp_setpoint=24.0",
    )
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["ok"] is True


def test_write_and_estop_are_explicit_and_applied(tmp_path) -> None:
    proc = run_check(
        make_config(tmp_path),
        "--write",
        "fresh_air_plant.air_valve_1_setpoint=50",
        "--estop",
    )
    report = report_of(proc)

    assert proc.returncode == 0
    assert len(report["writes"]) == 1
    write = report["writes"][0]
    assert write["status"] == "applied"
    assert write["verified"] is True
    assert write["final"] == 50

    assert len(report["estop"]) == 62, "急停覆盖 8 个机房全部可写输出"
    assert all(receipt["status"] == "applied" for receipt in report["estop"])
    by_target = {
        (receipt["device_id"], receipt["point"]): receipt["final"]
        for receipt in report["estop"]
    }
    assert by_target[("fresh_air_plant", "air_valve_1_setpoint")] == 0, "阀门归零"
    assert by_target[("fresh_air_plant", "fresh_air_unit_1_enable")] is False
    assert by_target[("dhw_plant", "dhw_low_zone_pump_enable")] is False


def test_estop_honors_device_filter(tmp_path) -> None:
    """`--device` 之后的急停范围必须与读点范围一致（P2-20）。"""
    proc = run_check(make_config(tmp_path), "--device", "medical_gas_plant", "--estop")
    report = report_of(proc)

    # 医用气体机房的 3 套输送泵是逐套可写的：急停只断这 3 个启停点。
    assert {row["point"] for row in report["estop"]} == {
        "oxygen_pump_enable",
        "vacuum_pump_enable",
        "compressed_air_pump_enable",
    }
    assert {row["device"] for row in report["reads"]} == {"medical_gas_plant"}
    assert proc.returncode == 0


def test_little_word_order_device_is_checked_correctly(tmp_path) -> None:
    config_dir = tmp_path / "little"
    devices = config_dir / "devices"
    devices.mkdir(parents=True)
    (devices / "little.yaml").write_text(
        """
id: little
transport:
  kind: mock
  initial:
    power: 3.2
word_order: little
points:
  power: {kind: holding_register, address: 0, dtype: float32, unit: kW}
""",
        encoding="utf-8",
    )
    (config_dir / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\naudit:\n  enabled: false\n",
        encoding="utf-8",
    )

    proc = run_check(config_dir, "--expect", "little.power=3.2")
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["ok"] is True
    assert report["reads"][0]["word_order"] == "little"
    assert report["reads"][0]["value"] == pytest.approx(3.2, rel=1e-6)


def test_write_non_finite_value_fails_cleanly_without_traceback(tmp_path) -> None:
    proc = run_check(
        make_config(tmp_path),
        "--write",
        "fresh_air_plant.air_valve_1_setpoint=nan",
    )
    assert proc.returncode != 0
    assert "Traceback" not in proc.stderr
    assert "非有限" in proc.stderr
    assert "nan" in proc.stderr.lower()
