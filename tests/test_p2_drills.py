"""P2 稳定性与验收的离线演练。

- 加速浸泡：poll + 周期写入，检查 Task 不泄漏、审计轮转不丢记录
- 审计导出：`audit --file --export` 与当前文件逐条一致
- CLI 急停：`switchboard stop` 在 mock 上断开全部可写位点

真机 8h 浸泡、物理急停按钮与现场审计抽查仍需现场证据。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def make_config(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    shutil.copytree(ROOT / "config", config_dir)
    runtime_path = config_dir / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime["state_refresh"]["mode"] = "pull"
    runtime["audit"]["enabled"] = False  # 浸泡脚本会覆盖成临时路径
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return config_dir


def run(args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT / "src"),
    }
    return subprocess.run(
        [sys.executable, *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=timeout,
    )


def test_soak_reports_no_task_leak_and_rotates_audit(tmp_path) -> None:
    config_dir = make_config(tmp_path)
    audit_path = tmp_path / "audit" / "audit.jsonl"
    report_path = tmp_path / "soak.json"

    proc = run(
        [
            str(ROOT / "scripts" / "soak.py"),
            "--config",
            str(config_dir),
            "--duration",
            "5",
            "--poll-interval",
            "0.1",
            "--sample-every",
            "0.5",
            # 必须慢于档案 min_interval(1s)：REJECTED 现在也算失败。
            # 5 秒内约 4 次写入，足以跨过 1 KiB 的轮转阈值。
            "--write-every",
            "1.2",
            "--write-target",
            "fresh_air_plant.fresh_air_unit_1_enable",
            "--audit-path",
            str(audit_path),
            "--rotate-kb",
            "1",
            "--json",
            "--output",
            str(report_path),
        ],
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    summary = report["summary"]

    assert summary["leaked_tasks"] == []
    assert summary["tasks_after"] == summary["tasks_before"]
    assert report["writes"] >= 2
    assert summary["audit_files"] >= 2, "1 KiB 阈值下应当发生轮转"
    assert summary["audit_records"] == report["writes"], "每次写入（含拒绝）都要落审计"
    assert summary["audit_problems"] == []
    assert summary["ok"] is True
    assert report["samples"], "至少要有一次采样"


def test_audit_export_matches_current_file(tmp_path) -> None:
    config_dir = make_config(tmp_path)
    audit_path = tmp_path / "audit" / "audit.jsonl"
    report_path = tmp_path / "soak.json"
    export_path = tmp_path / "export.jsonl"

    soak = run(
        [
            str(ROOT / "scripts" / "soak.py"),
            "--config",
            str(config_dir),
            "--duration",
            "2.5",
            "--poll-interval",
            "0.1",
            "--sample-every",
            "0.5",
            "--write-every",
            "1.2",
            "--write-target",
            "fresh_air_plant.fresh_air_unit_1_enable",
            "--audit-path",
            str(audit_path),
            "--json",
            "--output",
            str(report_path),
        ],
        timeout=60,
    )
    assert soak.returncode == 0, soak.stderr
    current_lines = [
        line for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]

    exported = run(
        [
            "-m",
            "switchboard.cli",
            "audit",
            "--file",
            str(audit_path),
            "--tail",
            "0",
            "--export",
            str(export_path),
        ]
    )
    assert exported.returncode == 0, exported.stderr
    export_lines = [
        line for line in export_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert export_lines == current_lines
    assert all(json.loads(line)["command_id"] for line in export_lines)


def test_cli_read_exits_nonzero_on_read_failure(tmp_path) -> None:
    """读失败不能以退出码 0 结束（P3-5）。"""
    config_dir = tmp_path / "config"
    devices = config_dir / "devices"
    devices.mkdir(parents=True)
    (config_dir / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\naudit:\n  enabled: false\n", encoding="utf-8"
    )
    (devices / "dead.yaml").write_text(
        """
id: dead
transport:
  kind: modbus_tcp
  host: 127.0.0.1
  port: 1
  unit_id: 1
  timeout_s: 0.2
  retries: 0
points:
  relay: {kind: coil, address: 0, dtype: bool, writable: false}
""",
        encoding="utf-8",
    )

    proc = run(
        ["-m", "switchboard.cli", "read", "--config", str(config_dir), "dead", "relay"]
    )

    assert proc.returncode == 1, proc.stderr
    assert "[error]" in proc.stdout
    assert "读取失败" in proc.stdout


def test_cli_estop_opens_every_writable_output(tmp_path) -> None:
    config_dir = make_config(tmp_path)

    proc = run(["-m", "switchboard.cli", "stop", "--config", str(config_dir)])

    assert proc.returncode == 0, proc.stderr
    assert "共 62 个回路，成功 62 个" in proc.stdout
    assert proc.stdout.count("已执行") == 62
