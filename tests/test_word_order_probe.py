"""字序核对脚本（P1.5）的离线回归。

用子进程跑真实 CLI：默认只读、big/little 都能判定、期望值不符时非零退出、
16 位点明确拒绝。测试用临时 config，审计关掉，不碰仓库的 audit 文件。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "word_order_probe.py"


def make_config(tmp_path: Path) -> Path:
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


def make_big_config(tmp_path: Path) -> Path:
    """默认机房点表只有 16 位/位点；字序核对用一块带 float32 点的测试电表驱动。"""
    config_dir = tmp_path / "big"
    devices = config_dir / "devices"
    devices.mkdir(parents=True)
    (devices / "meter.yaml").write_text(
        """
id: meter
transport:
  kind: mock
  initial:
    power: 1267.25
points:
  power: {kind: holding_register, address: 0, dtype: float32, unit: kW}
""",
        encoding="utf-8",
    )
    (config_dir / "runtime.yaml").write_text(
        """
state_refresh:
  mode: pull
audit:
  enabled: false
""",
        encoding="utf-8",
    )
    return config_dir


def make_little_config(tmp_path: Path) -> Path:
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
    return config_dir


def run_probe(config_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(config_dir), *args],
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


def test_probe_recommends_big_on_big_profile(tmp_path) -> None:
    proc = run_probe(
        make_big_config(tmp_path),
        "--point",
        "meter.power",
        "--expect",
        "1267.25",
        "--json",
    )
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["profile_word_order"] == "big"
    assert report["raw"] == [0x449E, 0x6800]
    assert report["decoded"]["big"] == 1267.25
    assert report["matches"] == {"big": True, "little": False}
    assert report["recommended"] == "big"


def test_probe_recommends_little_for_little_profile(tmp_path) -> None:
    proc = run_probe(
        make_little_config(tmp_path),
        "--point",
        "little.power",
        "--expect",
        "3.2",
        "--json",
    )
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["profile_word_order"] == "little"
    assert report["raw"] == [0xCCCD, 0x404C]
    assert report["matches"] == {"big": False, "little": True}
    assert report["recommended"] == "little"


def test_probe_reports_none_when_expectation_matches_neither(tmp_path) -> None:
    proc = run_probe(
        make_big_config(tmp_path),
        "--point",
        "meter.power",
        "--expect",
        "1.0",
        "--json",
    )
    report = report_of(proc)

    assert proc.returncode == 1
    assert report["recommended"] == "none"
    assert "两种字序都不匹配" in proc.stderr


def test_probe_rejects_16_bit_point(tmp_path) -> None:
    proc = run_probe(
        make_config(tmp_path),
        "--point",
        "fresh_air_plant.fresh_air_unit_1_temp_setpoint",
        "--expect",
        "24",
    )

    assert proc.returncode == 2
    assert "word_order 不适用" in proc.stderr


def test_probe_requires_device_point_form(tmp_path) -> None:
    proc = run_probe(make_config(tmp_path), "--point", "power_total")

    assert proc.returncode != 0
    assert "DEVICE.POINT" in proc.stderr


def test_probe_without_expect_prints_both_decodes(tmp_path) -> None:
    proc = run_probe(
        make_big_config(tmp_path),
        "--point",
        "meter.power",
        "--json",
    )
    report = report_of(proc)

    assert proc.returncode == 0
    assert report["expected"] is None
    assert report["recommended"] is None
    assert set(report["decoded"]) == {"big", "little"}
