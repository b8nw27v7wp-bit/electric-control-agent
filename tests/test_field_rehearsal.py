"""`scripts/field_rehearsal.py` 的端到端离线演练回归。

它会起真实 Modbus TCP 模拟器、跑 `word_order_probe` / `hardware_check` / `soak`，
并写 JSON + Markdown 证据。这里用 2 秒浸泡缩短测试时间；产物写临时目录，
不碰仓库里的现场证据。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("pymodbus")

ROOT = Path(__file__).resolve().parent.parent
REHEARSAL = ROOT / "scripts" / "field_rehearsal.py"


def test_short_rehearsal_passes_all_steps(tmp_path: Path) -> None:
    out_dir = tmp_path / "evidence"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(REHEARSAL),
            "--config",
            str(ROOT / "config"),
            "--out-dir",
            str(out_dir),
            "--soak-duration",
            "2",
            "--poll-interval",
            "0.2",
            "--write-every",
            "1.2",
            "--json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["kind"] == "offline_tcp_rehearsal"
    assert report["ok"] is True
    assert report["simulator"]["port"] > 0
    assert len(report["simulator"]["units"]) == 8
    assert report["simulator"]["units"]["fresh_air_plant"] == 3
    assert report["simulator"]["units"]["power_distribution_room"] == 7
    assert [step["name"] for step in report["steps"]] == [
        "word_order",
        "hardware_check",
        "soak",
    ]
    assert all(step["ok"] for step in report["steps"])
    assert (out_dir / "tcp-rehearsal.json").is_file()
    assert (out_dir / "tcp-rehearsal.md").is_file()
