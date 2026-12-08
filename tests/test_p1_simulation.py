"""P1 流程模拟：真实 pymodbus TCP 从站 + 现场工具子进程。

不连硬件，但走真实 Modbus TCP 客户端/服务端（不是 MockTransport），覆盖：

- P1.1 只读核对：地址、原始字、工程值、quality
- P1.2 安全点写入、回读、急停、审计
- P1.5 big / little 字序判定
- 从站异常码与设备离线时的 quality / 回执语义

仍然不能替代真机验收：没有真实串口时序、总线干扰与 PLC 并发。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from typing import Any

import pytest

pymodbus_server = pytest.importorskip("pymodbus.server")
pymodbus_simulator = pytest.importorskip("pymodbus.simulator")

ModbusTcpServer = pymodbus_server.ModbusTcpServer
DataType = pymodbus_simulator.DataType
SimData = pymodbus_simulator.SimData
SimDevice = pymodbus_simulator.SimDevice

ROOT = Path(__file__).resolve().parent.parent
POWER_WORDS = [0x404C, 0xCCCD]  # float32 big-endian 3.2
LITTLE_WORDS = [0xCCCD, 0x404C]  # 同一工程值，little 字序


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _seed(values: list[int], index: int, words: list[int]) -> list[int]:
    result = list(values)
    if len(result) < index + len(words):
        result.extend([0] * (index + len(words) - len(result)))
    result[index : index + len(words)] = words
    return result


async def _start_slave(
    *,
    hr_count: int = 256,
    hr_values: list[int] | None = None,
    ir_values: list[int] | None = None,
    action: Any = None,
) -> tuple[Any, asyncio.Task[None], int]:
    hr = list(hr_values) if hr_values is not None else [0] * hr_count
    if len(hr) < hr_count:
        hr.extend([0] * (hr_count - len(hr)))
    ir = list(ir_values) if ir_values is not None else [0] * 16
    if len(ir) < 16:
        ir.extend([0] * (16 - len(ir)))

    coils = SimData(address=0, count=16, values=0, datatype=DataType.BITS)
    discrete = SimData(address=0, count=16, values=0, datatype=DataType.BITS)
    holding = SimData(
        address=0, count=hr_count, values=hr, datatype=DataType.REGISTERS
    )
    inputs = SimData(address=0, count=16, values=ir, datatype=DataType.REGISTERS)
    device = SimDevice(
        1, simdata=([coils], [discrete], [holding], [inputs]), action=action
    )

    port = _free_port()
    server = ModbusTcpServer(device, address=("127.0.0.1", port))
    task = asyncio.create_task(server.serve_forever())
    for _ in range(100):
        if server.is_active():
            break
        await asyncio.sleep(0.02)
    assert server.is_active(), "模拟从站没有启动"
    return server, task, port


async def _stop_slave(server: Any, task: asyncio.Task[None]) -> None:
    await server.shutdown()
    await asyncio.wait_for(task, timeout=2)


async def wait_port_closed(port: int, timeout: float = 2.0) -> None:
    """等服务端监听真正关闭，避免「离线」测试撞上关闭中的 socket。"""
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            return
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.05)
    raise AssertionError(f"端口 {port} 仍未关闭")


@asynccontextmanager
async def slave(**kwargs: Any):
    server, task, port = await _start_slave(**kwargs)
    try:
        yield port
    finally:
        await _stop_slave(server, task)


def make_config(
    tmp_path: Path,
    port: int,
    *,
    little: bool = True,
    bad_address: int | None = None,
    exclusive_write: bool = True,
) -> Path:
    config_dir = tmp_path / "config"
    devices = config_dir / "devices"
    devices.mkdir(parents=True)
    audit_path = tmp_path / "audit.jsonl"
    (config_dir / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\n"
        f"audit:\n  enabled: true\n  path: {audit_path.as_posix()}\n",
        encoding="utf-8",
    )

    if bad_address is not None:
        (devices / "sim.yaml").write_text(
            f"""
id: sim
transport:
  kind: modbus_tcp
  host: 127.0.0.1
  port: {port}
  unit_id: 1
  timeout_s: 1.0
  retries: 1
points:
  missing: {{kind: holding_register, address: {bad_address}, dtype: uint16, writable: false}}
""",
            encoding="utf-8",
        )
        return config_dir

    (devices / "sim.yaml").write_text(
        f"""
id: sim
exclusive_write: {str(exclusive_write).lower()}
transport:
  kind: modbus_tcp
  host: 127.0.0.1
  port: {port}
  unit_id: 1
  timeout_s: 1.0
  retries: 1
points:
  relay_8: {{kind: coil, address: 7, dtype: bool, label: 备用回路, min_interval: 200ms}}
  power_total: {{kind: holding_register, address: 100, dtype: float32, unit: kW, writable: false}}
  voltage_l_n: {{kind: input_register, address: 0, dtype: uint16, scale: 0.1, unit: V}}
""",
        encoding="utf-8",
    )
    if little:
        (devices / "sim_little.yaml").write_text(
            f"""
id: sim_little
word_order: little
transport:
  kind: modbus_tcp
  host: 127.0.0.1
  port: {port}
  unit_id: 1
  timeout_s: 1.0
  retries: 1
points:
  power: {{kind: holding_register, address: 200, dtype: float32, unit: kW, writable: false}}
""",
            encoding="utf-8",
        )
    return config_dir


async def run_script(script: str, *args: str) -> tuple[int, str, str]:
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT / "src"),
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(ROOT / "scripts" / script),
        *args,
        cwd=str(ROOT),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, err = await proc.communicate()
    return proc.returncode, out.decode("utf-8"), err.decode("utf-8")


def report_of(proc: tuple[int, str, str]) -> dict[str, Any]:
    code, out, err = proc
    assert code in {0, 1}, err
    return json.loads(out)


def seeded_hr() -> list[int]:
    values = [0] * 256
    values = _seed(values, 100, POWER_WORDS)
    values = _seed(values, 200, LITTLE_WORDS)
    return values


# --------------------------------------------------------------------------- #
# P1.1 / P1.2 / P1.5
# --------------------------------------------------------------------------- #


async def test_tcp_readonly_checks_address_and_values(tmp_path) -> None:
    async with slave(hr_values=seeded_hr(), ir_values=_seed([0] * 16, 0, [2200])) as port:
        config_dir = make_config(tmp_path, port)
        proc = await run_script(
            "hardware_check.py",
            "--config",
            str(config_dir),
            "--expect-raw",
            "sim.power_total=0x404C,0xCCCD",
            "--expect",
            "sim.voltage_l_n=220.0",
            "--json",
        )
    report = report_of(proc)

    assert proc[0] == 0
    assert report["ok"] is True
    assert report["writes"] == [] and report["estop"] == []
    assert {row["device"] for row in report["reads"]} == {"sim", "sim_little"}
    assert all(row["quality"] == "good" for row in report["reads"])
    power = next(
        row for row in report["reads"] if (row["device"], row["point"]) == ("sim", "power_total")
    )
    assert power["raw"] == POWER_WORDS
    assert power["value"] == pytest.approx(3.2, rel=1e-6)


async def test_tcp_write_readback_estop_and_audit(tmp_path) -> None:
    async with slave(hr_values=seeded_hr()) as port:
        config_dir = make_config(tmp_path, port)
        proc = await run_script(
            "hardware_check.py",
            "--config",
            str(config_dir),
            "--write",
            "sim.relay_8=on",
            "--estop",
            "--json",
        )
    report = report_of(proc)

    assert proc[0] == 0
    assert len(report["writes"]) == 1
    write = report["writes"][0]
    assert write["status"] == "applied"
    assert write["verified"] is True
    assert write["prev"] is False and write["final"] is True
    assert write["audit_ok"] is True
    assert len(report["estop"]) == 1, "只有 relay_8 是可写位点"
    assert report["estop"][0]["status"] == "applied"
    assert report["estop"][0]["final"] is False

    lines = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        record["device"] == "sim"
        and record["point"] == "relay_8"
        and record["status"] == "applied"
        and record["verified"] is True
        for record in lines
    ), "写入必须落进审计"


async def test_tcp_word_order_big_and_little(tmp_path) -> None:
    async with slave(hr_values=seeded_hr()) as port:
        config_dir = make_config(tmp_path, port)
        big_proc = await run_script(
            "word_order_probe.py",
            "--config",
            str(config_dir),
            "--point",
            "sim.power_total",
            "--expect",
            "3.2",
            "--json",
        )
        little_proc = await run_script(
            "word_order_probe.py",
            "--config",
            str(config_dir),
            "--point",
            "sim_little.power",
            "--expect",
            "3.2",
            "--json",
        )
    big = report_of(big_proc)
    little = report_of(little_proc)

    assert big_proc[0] == 0
    assert big["raw"] == POWER_WORDS
    assert big["recommended"] == "big"
    assert little_proc[0] == 0
    assert little["raw"] == LITTLE_WORDS
    assert little["recommended"] == "little"


# --------------------------------------------------------------------------- #
# 故障分支
# --------------------------------------------------------------------------- #


async def test_tcp_slave_exception_marks_quality_error(tmp_path) -> None:
    """点地址超出从站数据区 → 异常码 2 → 读 quality=error，验收失败。"""
    async with slave(hr_count=1, hr_values=[0]) as port:
        config_dir = make_config(tmp_path, port, little=False, bad_address=900)
        proc = await run_script("hardware_check.py", "--config", str(config_dir), "--json")
    report = report_of(proc)

    assert proc[0] == 1
    assert report["ok"] is False
    assert report["reads"][0]["quality"] == "error"
    assert any("quality=error" in item["detail"] for item in report["checks"])


async def test_tcp_offline_marks_quality_error(tmp_path) -> None:
    async with slave(hr_values=seeded_hr()) as port:
        config_dir = make_config(tmp_path, port, little=False)
    # 从站已停止，确认端口不再监听后再检查
    await wait_port_closed(port)
    proc = await run_script("hardware_check.py", "--config", str(config_dir), "--json")
    report = report_of(proc)

    assert proc[0] == 1
    assert report["ok"] is False
    assert all(row["quality"] == "error" for row in report["reads"])
    connect = next(item for item in report["checks"] if item["name"].startswith("连接"))
    assert connect["ok"] is False


async def test_tcp_multi_master_mismatch_is_warning(tmp_path) -> None:
    """模拟另一主站同时写同一线圈：回读不一致只告警，不判设备故障。"""

    async def other_master(
        function_code: int,
        start_address: int,
        address: int,
        count: int,
        current_registers: list[Any],
        set_values: list[Any] | None,
    ) -> None:
        # 本系统写线圈 7 后，另一主站立刻把它改回 False
        if function_code in (5, 15) and address == 7 and set_values is not None:
            set_values[0] = False

    async with slave(hr_values=seeded_hr(), action=other_master) as port:
        config_dir = make_config(
            tmp_path, port, little=False, exclusive_write=False
        )
        proc = await run_script(
            "hardware_check.py",
            "--config",
            str(config_dir),
            "--write",
            "sim.relay_8=on",
            "--json",
        )
    report = report_of(proc)

    assert proc[0] == 1, "回读不一致在验收里必须算失败"
    write = report["writes"][0]
    assert write["status"] == "verify_mismatch"
    assert write["verified"] is False
    assert "非独占" in write["warning"]

    lines = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    record = next(
        item
        for item in reversed(lines)
        if item["device"] == "sim" and item["point"] == "relay_8"
    )
    assert record["status"] == "verify_mismatch"
    assert record["warning"] == write["warning"], "告警必须进审计"
