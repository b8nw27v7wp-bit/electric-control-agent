"""Modbus TCP 现场模拟器（`scripts/sim_device.py`）的离线回归。

用子进程起真实 pymodbus TCP 从站，再让 `switchboard` CLI / `hardware_check`
以真实 Modbus 客户端连上去。验证点表映射、写入回读、写入不变（继电器没吸合）
与从站异常码；不冒充真机验收。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("pymodbus")

ROOT = Path(__file__).resolve().parent.parent
SIM = ROOT / "scripts" / "sim_device.py"
HARDWARE_CHECK = ROOT / "scripts" / "hardware_check.py"


def _env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONIOENCODING": "utf-8",
    }


def _run(cmd: list[str], *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_env(),
        timeout=timeout,
    )


def start_sim(tmp_path: Path, *extra: str):
    """启动模拟器，返回 `(proc, ready, config_dir)`；调用方负责 terminate。"""
    ready = tmp_path / "ready.json"
    config_dir = tmp_path / "config"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SIM),
            "--config",
            str(ROOT / "config"),
            "--port",
            "0",
            "--emit-config",
            str(config_dir),
            "--ready-file",
            str(ready),
            "--duration",
            "30",
            *extra,
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_env(),
        text=True,
        encoding="utf-8",
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if ready.exists():
            # Windows 上子进程 replace 后瞬间可能被杀软/索引器占用或只读到一半，
            # 读取遇到 PermissionError/空内容/坏 JSON 时继续重试而不是直接失败。
            try:
                payload = json.loads(ready.read_text(encoding="utf-8"))
            except (PermissionError, json.JSONDecodeError, UnicodeDecodeError):
                pass
            else:
                return proc, payload, config_dir
        if proc.poll() is not None:
            _, err = proc.communicate()
            raise AssertionError(f"模拟器提前退出：{err}")
        time.sleep(0.05)
    proc.terminate()
    _, err = proc.communicate()
    raise AssertionError(f"模拟器未在 20s 内就绪：{err}")


def stop_sim(proc: subprocess.Popen[str]) -> None:
    proc.terminate()
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate(timeout=5)


def cli(config_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # `--config` 挂在子命令上，必须放在子命令与位置参数之后。
    return _run(
        [sys.executable, "-m", "switchboard.cli", *args, "--config", str(config_dir)]
    )


def test_sim_serves_profile_points_and_round_trips_writes(tmp_path: Path) -> None:
    proc, ready, config_dir = start_sim(tmp_path)
    try:
        # 设备按 id 排序分配 unit：8 个机房档案
        assert len(ready["units"]) == 8
        assert ready["units"]["fresh_air_plant"] == 3
        assert ready["units"]["power_distribution_room"] == 7
        emitted = (config_dir / "devices" / "power_distribution_room.yaml").read_text(
            encoding="utf-8"
        )
        assert "kind: modbus_tcp" in emitted
        assert f"port: {ready['port']}" in emitted

        scaled = cli(
            config_dir, "read", "fresh_air_plant", "fresh_air_unit_1_temp_setpoint", "--raw"
        )
        assert scaled.returncode == 0, scaled.stderr
        assert "24.0" in scaled.stdout
        assert "0x00F0" in scaled.stdout
        assert "word_order=big" in scaled.stdout

        written = cli(config_dir, "set", "fresh_air_plant", "fresh_air_unit_1_enable", "off")
        assert written.returncode == 0, written.stderr
        assert "已执行" in written.stdout

        readback = cli(config_dir, "read", "fresh_air_plant", "fresh_air_unit_1_enable")
        assert readback.returncode == 0, readback.stderr
        assert "fresh_air_unit_1_enable = False" in readback.stdout
    finally:
        stop_sim(proc)


def test_sim_fail_writes_is_visible_as_verify_mismatch(tmp_path: Path) -> None:
    proc, _ready, config_dir = start_sim(tmp_path, "--fail-writes")
    try:
        report = _run(
            [
                sys.executable,
                str(HARDWARE_CHECK),
                "--config",
                str(config_dir),
                "--write",
                "fresh_air_plant.air_valve_1_setpoint=50",
                "--json",
            ]
        )
        assert report.returncode == 1
        payload: dict[str, Any] = json.loads(report.stdout)
        assert payload["ok"] is False
        assert payload["writes"][0]["status"] == "verify_mismatch"
        assert payload["writes"][0]["verified"] is False
    finally:
        stop_sim(proc)


def test_sim_exception_code_marks_reading_error(tmp_path: Path) -> None:
    proc, _ready, config_dir = start_sim(tmp_path, "--exception-code", "2")
    try:
        # pymodbus 会把异常码转成 ProtocolError；CLI 读失败退出码 1。
        for _ in range(3):
            result = cli(config_dir, "read", "fresh_air_plant", "fresh_air_unit_1_temp_setpoint")
            if result.returncode == 1:
                break
        assert result.returncode == 1
        assert "error" in result.stdout.lower() or "读取失败" in result.stdout
    finally:
        stop_sim(proc)


def _load_sim_module() -> ModuleType:
    """直接加载脚本模块，用于不启进程就能断言故障注入的取值。

    必须先登记到 `sys.modules`：脚本用了 `from __future__ import annotations`，
    dataclass 解析字符串注解时要按模块名回查。
    """
    spec = importlib.util.spec_from_file_location("switchboard_sim_device", SIM)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_fail_writes_preserves_the_addressed_bit_not_bit_zero() -> None:
    """`--fail-writes` 必须取**被寻址位**的当前值。

    8 个线圈打包在两个寄存器里（coil0=True，coil7=False）。客户端写
    coil7=True 时，注入"写不变"应该把它替换成 coil7 的当前值 False；
    如果实现只算 `int(address/16)`，会拿到 coil0 的 True，把故障注入
    变成"改写线圈"——现场演练的证据就不可信了。
    """
    sim = _load_sim_module()
    sim._load_pymodbus()
    action = sim._make_action(sim.Faults(fail_writes=True))

    registers = [1, 0]  # coil0=True，其余为 False
    set_values: list[bool] = [True]  # 客户端写 coil7=True
    asyncio.run(action(5, 0, 7, 1, registers, set_values))

    assert set_values == [False], "coil7 当前为 False，故障注入应保持原值"
