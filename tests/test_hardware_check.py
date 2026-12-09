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
    assert report["estop_scope"] == "", "没做急停就不能报告急停范围"
    assert {row["device"] for row in report["reads"]} == {
        "energy_meter",
        "relay_board_1",
    }
    assert all(row["quality"] == "good" for row in report["reads"])


def test_expect_raw_mismatch_fails_with_nonzero_exit(tmp_path) -> None:
    proc = run_check(
        make_config(tmp_path),
        "--expect-raw",
        "energy_meter.power_total=0x0000,0x0001",
    )
    report = report_of(proc)

    assert proc.returncode == 1
    assert report["ok"] is False
    failed = [item for item in report["checks"] if not item["ok"]]
    assert len(failed) == 1
    assert failed[0]["name"].startswith("原始字 energy_meter.power_total")


def test_expect_value_passes(tmp_path) -> None:
    proc = run_check(
        make_config(tmp_path),
        "--expect",
        "energy_meter.voltage_l_n=220.0",
    )
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["ok"] is True


def test_write_and_estop_are_explicit_and_applied(tmp_path) -> None:
    proc = run_check(
        make_config(tmp_path),
        "--write",
        "relay_board_1.relay_8=on",
        "--estop",
    )
    report = report_of(proc)

    assert proc.returncode == 0
    assert len(report["writes"]) == 1
    write = report["writes"][0]
    assert write["status"] == "applied"
    assert write["verified"] is True
    assert write["final"] is True

    assert len(report["estop"]) == 9, "急停覆盖 8 路继电器与 1 路调光输出"
    assert all(receipt["status"] == "applied" for receipt in report["estop"])
    finals = {receipt["point"]: receipt["final"] for receipt in report["estop"]}
    assert all(finals[f"relay_{index}"] is False for index in range(1, 9)), (
        "开关位点在急停后必须断开"
    )
    assert finals["dim_1"] == 0, "调光输出在急停后归零"


def test_estop_respects_device_filter(tmp_path) -> None:
    """`--device X --estop` 只能断 X 的输出，不能顺手断别的设备。"""
    proc = run_check(make_config(tmp_path), "--device", "relay_board_1", "--estop")
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["estop_scope"] == "relay_board_1"
    assert len(report["estop"]) == 9, "只覆盖这块板的 8 路继电器 + 1 路调光"
    assert {receipt["device_id"] for receipt in report["estop"]} == {"relay_board_1"}
    assert not any(receipt["device_id"] == "energy_meter" for receipt in report["estop"]), (
        "只读电表没有可断输出，更不能被全局急停扫到"
    )


def test_estop_without_device_still_covers_all(tmp_path) -> None:
    proc = run_check(make_config(tmp_path), "--estop")
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["estop_scope"] == "全部设备"
    assert len(report["estop"]) == 9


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
