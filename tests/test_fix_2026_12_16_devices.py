"""2026-12-16 代码审查修复回归：audit / profile / transport / poller。

覆盖 part-2（audit.py）与 part-3（devices / transports / state）以及
part-1/part-2 中 profile.py 侧的隐式急停值校验。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from switchboard.devices.device import Device
from switchboard.devices.profile import DeviceProfile, PointSpec, parse_duration
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import (
    ProtocolError,
    TransportTimeout,
    TransportUnavailable,
)
from switchboard.models import (
    DataType,
    PointKind,
    PointReading,
    Quality,
    ReceiptStatus,
    TransportKind,
)
from switchboard.policy.audit import AuditRecord, JsonlSink, read_jsonl
from switchboard.state.poller import StatePoller
from switchboard.transport import _modbus as modbus_module
from switchboard.transport.base import TransportConfig
from switchboard.transport.modbus_rtu import ModbusRtuTransport, SerialBusPool
from switchboard.transport.modbus_tcp import ModbusTcpTransport

# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #


def _record(index: int = 1, **overrides: Any) -> AuditRecord:
    data: dict[str, Any] = {
        "command_id": f"cmd-{index}",
        "actor": "test",
        "device": "board",
        "point": "r1",
        "status": ReceiptStatus.APPLIED,
    }
    data.update(overrides)
    return AuditRecord(**data)


def tcp_config(**overrides: Any) -> TransportConfig:
    data: dict[str, Any] = {
        "kind": TransportKind.MODBUS_TCP,
        "host": "127.0.0.1",
        "port": 1502,
        "unit_id": 7,
        "timeout_s": 0.2,
        "retries": 0,
    }
    data.update(overrides)
    return TransportConfig(**data)


def rtu_config(**overrides: Any) -> TransportConfig:
    data: dict[str, Any] = {
        "kind": TransportKind.MODBUS_RTU,
        "serial_port": "COM_FIX_TEST",
        "baudrate": 9600,
        "unit_id": 1,
        "timeout_s": 0.5,
        "retries": 0,
    }
    data.update(overrides)
    return TransportConfig(**data)


class _OkResponse:
    """最小的 pymodbus 形状响应：非错误、按位/寄存器返回固定数据。"""

    def __init__(self, *, bits: list[bool] | None = None, registers: list[int] | None = None):
        self.bits = bits if bits is not None else [False]
        self.registers = registers if registers is not None else [0]

    def isError(self) -> bool:  # noqa: N802 - 对齐 pymodbus
        return False


# --------------------------------------------------------------------------- #
# audit.py：U+2028 / U+2029 / NEL 行分隔符
# --------------------------------------------------------------------------- #


def test_read_jsonl_roundtrips_unicode_line_separators(tmp_path: Path) -> None:
    separators = chr(0x2028), chr(0x2029), chr(0x0085)
    reason = f"hello{separators[0]}world{separators[1]}nel{separators[2]}end"
    event_data = {"text": reason, "nested": [reason]}
    record = _record(1, reason=reason, event_data=event_data)
    line = record.to_jsonl()
    for sep in separators:
        assert sep not in line, "写出的物理行不能包含会被按行工具切开的字符"

    path = tmp_path / "audit.jsonl"
    path.write_text(line + "\n", encoding="utf-8")

    records, problems = read_jsonl(path)
    assert problems == []
    assert len(records) == 1
    assert records[0].reason == reason
    assert records[0].event_data == event_data


def test_read_jsonl_reads_legacy_raw_unicode_separators(tmp_path: Path) -> None:
    """旧版本写出的文件里这些字符是原样字符，读取端也必须按一条记录读回。"""
    reason = f"a{chr(0x2028)}b{chr(0x2029)}c{chr(0x0085)}d"
    payload = {
        "command_id": "cmd-1",
        "actor": "test",
        "device": "board",
        "point": "r1",
        "status": "applied",
        "reason": reason,
        "ts": "2026-01-01T00:00:00Z",
    }
    path = tmp_path / "legacy.jsonl"
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")

    records, problems = read_jsonl(path)
    assert problems == []
    assert len(records) == 1
    assert records[0].reason == reason


# --------------------------------------------------------------------------- #
# audit.py：分片保留数 keep（含活动/保护分片）
# --------------------------------------------------------------------------- #


def test_prune_shard_mode_respects_keep_total(tmp_path: Path, monkeypatch) -> None:
    """Windows rename 失败路径：分片总数（含活动分片）不得超过 keep。"""
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path, rotate_bytes=1024, keep=2)
    sink._open()

    def deny_rename(self: Path, target: Path) -> None:
        raise PermissionError("另一个进程正打开文件")

    monkeypatch.setattr(Path, "rename", deny_rename)
    for index in range(80):
        sink._append(_record(index, reason="x" * 120))
    sink._close()

    shards = list(tmp_path.glob("audit-*.jsonl"))
    assert shards, "应当已经切出分片"
    assert len(shards) <= 2, f"keep=2 时最多保留 2 个分片，实际 {len(shards)}"


def test_prune_shard_mode_after_rename_success_respects_keep(
    tmp_path: Path, monkeypatch
) -> None:
    """已经处于分片模式、后续 rename 成功时，新活动分片也要计入 keep。"""
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path, rotate_bytes=1024, keep=2)
    sink._open()
    original_rename = Path.rename

    def rename(self: Path, target: Path) -> Any:
        if self == path:
            raise PermissionError("活动文件被其它进程占用")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    for index in range(80):
        sink._append(_record(index, reason="y" * 120))
    sink._close()

    shards = list(tmp_path.glob("audit-*.jsonl"))
    assert shards
    assert len(shards) <= 2, f"keep=2 时最多保留 2 个分片，实际 {len(shards)}"


def test_prune_tied_mtimes_removes_oldest_by_name(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path, keep=2)
    names = [
        "audit-20260101-000000-0001.jsonl",
        "audit-20260101-000000-0002.jsonl",
        "audit-20260101-000000-0003.jsonl",
    ]
    for name in names:
        shard = tmp_path / name
        shard.write_text("{}\n", encoding="utf-8")
        # 模拟 Windows 粗粒度 mtime：三个分片时间完全相同。
        os.utime(shard, (1_000_000, 1_000_000))

    sink._prune()

    remaining = sorted(item.name for item in tmp_path.glob("audit-*.jsonl"))
    assert remaining == names[1:]


# --------------------------------------------------------------------------- #
# audit.py：stop() 之后 / 期间不再声称已接受
# --------------------------------------------------------------------------- #


async def test_write_after_stop_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path)
    await sink.start()
    assert sink.write(_record(1)) is True
    await sink.stop()

    assert sink.write(_record(2)) is False
    assert sink.degraded
    records, problems = read_jsonl(path)
    assert problems == []
    assert [record.command_id for record in records] == ["cmd-1"]


async def test_write_during_stop_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path)
    await sink.start()
    entered = threading.Event()
    release = threading.Event()
    original_flush = sink._flush_pending

    def blocking_flush() -> None:
        entered.set()
        release.wait(5.0)
        original_flush()

    sink._flush_pending = blocking_flush  # type: ignore[method-assign]
    stop_task = asyncio.create_task(sink.stop())
    assert await asyncio.to_thread(entered.wait, 2.0), "stop 应进入停机补写阶段"

    try:
        assert sink.write(_record(1)) is False
    finally:
        release.set()
    await asyncio.wait_for(stop_task, timeout=3.0)
    assert sink.degraded


# --------------------------------------------------------------------------- #
# profile.py：parse_duration 大小写与超大整数
# --------------------------------------------------------------------------- #


def test_parse_duration_accepts_uppercase_units() -> None:
    assert parse_duration("500MS") == timedelta(milliseconds=500)
    assert parse_duration("5S") == timedelta(seconds=5)
    assert parse_duration("2M") == timedelta(minutes=2)
    assert parse_duration("1H") == timedelta(hours=1)


def test_parse_duration_huge_int_is_value_error() -> None:
    with pytest.raises(ValueError):
        parse_duration(10**400)


# --------------------------------------------------------------------------- #
# profile.py：隐式急停安全值
# --------------------------------------------------------------------------- #


def test_negative_only_setpoint_gets_in_range_emergency_value() -> None:
    spec = PointSpec(
        name="p",
        kind=PointKind.HOLDING_REGISTER,
        address=0,
        dtype=DataType.INT16,
        max_value=-5,
    )
    assert spec.emergency_safe_value == -5
    spec.check_range(float(spec.emergency_safe_value))
    assert spec.decode(spec.encode(spec.emergency_safe_value)) == -5


def test_implicit_emergency_zero_must_be_representable() -> None:
    with pytest.raises(ValidationError, match="急停"):
        PointSpec(
            name="x",
            kind=PointKind.HOLDING_REGISTER,
            address=0,
            dtype=DataType.UINT16,
            offset=100000.0,
            scale=1.0,
        )
    # 显式量程落在可表示范围内时仍然允许装载
    spec = PointSpec(
        name="y",
        kind=PointKind.HOLDING_REGISTER,
        address=0,
        dtype=DataType.UINT16,
        offset=100000.0,
        scale=1.0,
        min_value=100000,
        max_value=100010,
    )
    assert spec.emergency_safe_value == 100000
    # 普通模拟量点位与开关点不受影响
    normal = PointSpec(
        name="z",
        kind=PointKind.HOLDING_REGISTER,
        address=0,
        dtype=DataType.UINT16,
        scale=0.1,
        min_value=0,
        max_value=100,
    )
    assert normal.emergency_safe_value == 0
    bit = PointSpec(name="b", kind=PointKind.COIL, address=0, dtype=DataType.BOOL)
    assert bit.emergency_safe_value is False


# --------------------------------------------------------------------------- #
# transport/base.py：timeout_s 必须有限
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("timeout_s", [float("inf"), float("-inf"), float("nan"), 0.0, -1.0])
def test_transport_config_rejects_non_finite_timeout(timeout_s: float) -> None:
    with pytest.raises(ValidationError):
        TransportConfig(kind=TransportKind.MOCK, timeout_s=timeout_s)


def test_transport_config_accepts_finite_timeout() -> None:
    assert TransportConfig(kind=TransportKind.MOCK, timeout_s=0.5).timeout_s == 0.5


# --------------------------------------------------------------------------- #
# transport/_modbus.py：pymodbus 超时异常映射
# --------------------------------------------------------------------------- #


def _modbus_io(message: str) -> Exception:
    errors = pytest.importorskip("pymodbus.exceptions")
    return errors.ModbusIOException(message)


class _IoErrorClient:
    """假 client：读/写按 pymodbus 3.x 超时形状抛 ModbusIOException。"""

    def __init__(self, message: str) -> None:
        self.connected = False
        self.calls = 0
        self.close_calls = 0
        self._message = message

    async def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False

    async def read_coils(
        self, address: int, *, count: int = 1, device_id: int = 1
    ) -> _OkResponse:
        self.calls += 1
        raise _modbus_io(self._message)

    async def write_coil(
        self, address: int, value: bool, *, device_id: int = 1
    ) -> _OkResponse:
        self.calls += 1
        raise _modbus_io(self._message)


async def test_pymodbus_write_timeout_maps_to_transport_timeout() -> None:
    """pymodbus 3.x 超时抛 ModbusIOException("No response received ...")。"""
    client = _IoErrorClient(
        "Modbus Error: [Input/Output] No response received after 0 retries, "
        "continue with next request"
    )
    transport = ModbusTcpTransport(tcp_config(), client_factory=lambda: client)

    with pytest.raises(TransportTimeout):
        await transport.write(PointKind.COIL, 0, [1])
    assert client.calls == 1, "写失败绝不重放"
    assert client.close_calls == 1, "超时后连接应被标记为不可用"


async def test_pymodbus_non_timeout_io_error_stays_unavailable() -> None:
    client = _IoErrorClient("Modbus Error: [Input/Output] Write failed")
    transport = ModbusTcpTransport(tcp_config(), client_factory=lambda: client)

    with pytest.raises(TransportUnavailable):
        await transport.write(PointKind.COIL, 0, [1])


async def test_pymodbus_read_timeout_retries_and_maps_to_timeout(monkeypatch) -> None:
    monkeypatch.setattr(modbus_module, "_BACKOFF_BASE_S", 0.001)
    client = _IoErrorClient("No response received after 0 retries")
    transport = ModbusTcpTransport(tcp_config(retries=1), client_factory=lambda: client)

    with pytest.raises(TransportTimeout):
        await transport.read(PointKind.COIL, 0, 1)
    assert client.calls == 2


async def test_real_pymodbus_timeout_raises_transport_timeout_on_write() -> None:
    """真实 pymodbus TCP 客户端对端不回包时也归一化为 TransportTimeout。"""
    pytest.importorskip("pymodbus")
    accepted = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted.set()
        try:
            while await reader.read(1024):
                pass
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    transport = ModbusTcpTransport(tcp_config(port=port, timeout_s=0.2))
    try:
        with pytest.raises(TransportTimeout):
            await transport.write(PointKind.COIL, 0, [1])
        assert await asyncio.wait_for(accepted.wait(), timeout=2.0)
    finally:
        await transport.close()
        server.close()
        with suppress(Exception):
            await asyncio.wait_for(server.wait_closed(), timeout=2.0)


# --------------------------------------------------------------------------- #
# transport/_modbus.py：读重试退避不持锁
# --------------------------------------------------------------------------- #


class _SlowReadClient:
    def __init__(self) -> None:
        self.connected = False
        self.close_calls = 0
        self.read_calls = 0
        self.write_calls = 0
        self.failed = asyncio.Event()

    async def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False

    async def read_coils(
        self, address: int, *, count: int = 1, device_id: int = 1
    ) -> _OkResponse:
        self.read_calls += 1
        if self.read_calls == 1:
            self.failed.set()
            raise TimeoutError()
        return _OkResponse(bits=[False])

    async def write_coil(
        self, address: int, value: bool, *, device_id: int = 1
    ) -> _OkResponse:
        self.write_calls += 1
        return _OkResponse()


async def test_read_retry_backoff_releases_lock_for_write(monkeypatch) -> None:
    monkeypatch.setattr(modbus_module, "_BACKOFF_BASE_S", 0.5)
    monkeypatch.setattr(modbus_module, "_BACKOFF_MAX_S", 0.5)
    client = _SlowReadClient()
    transport = ModbusTcpTransport(tcp_config(retries=1), client_factory=lambda: client)

    read_task = asyncio.create_task(transport.read(PointKind.COIL, 0, 1))
    await asyncio.wait_for(client.failed.wait(), timeout=1.0)
    for _ in range(100):
        if client.close_calls >= 1:
            break
        await asyncio.sleep(0.01)
    assert client.close_calls >= 1, "第一次超时后应已清理连接并进入退避"

    # 退避 sleep 为 0.5s：锁必须在 sleep 期间释放，写应立刻完成。
    await asyncio.wait_for(transport.write(PointKind.COIL, 1, [1]), timeout=0.25)
    assert client.write_calls == 1
    assert await asyncio.wait_for(read_task, timeout=2.0) == [0]


class _BusClient:
    def __init__(self, failed: asyncio.Event) -> None:
        self.connected = False
        self.close_calls = 0
        self.read_calls: list[int] = []
        self.write_calls: list[tuple[int, int, bool]] = []
        self._failed = failed

    async def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False

    async def read_coils(
        self, address: int, *, count: int = 1, device_id: int = 1
    ) -> _OkResponse:
        self.read_calls.append(device_id)
        if device_id == 1 and not self._failed.is_set():
            self._failed.set()
            raise TimeoutError()
        return _OkResponse(bits=[False])

    async def write_coil(
        self, address: int, value: bool, *, device_id: int = 1
    ) -> _OkResponse:
        self.write_calls.append((device_id, address, bool(value)))
        return _OkResponse()


async def test_rtu_shared_bus_read_retry_does_not_block_sibling_write(monkeypatch) -> None:
    """RTU 同一串口共用一把锁：一个从站读重试退避不能堵住另一个从站的写。"""
    monkeypatch.setattr(modbus_module, "_BACKOFF_BASE_S", 0.5)
    monkeypatch.setattr(modbus_module, "_BACKOFF_MAX_S", 0.5)
    failed = asyncio.Event()
    created: list[_BusClient] = []

    def factory() -> _BusClient:
        client = _BusClient(failed)
        created.append(client)
        return client

    pool = SerialBusPool()
    t1 = ModbusRtuTransport(rtu_config(unit_id=1, retries=1), factory, pool)
    t2 = ModbusRtuTransport(rtu_config(unit_id=2, retries=1), factory, pool)
    await t1.connect()
    await t2.connect()

    read_task = asyncio.create_task(t1.read(PointKind.COIL, 0, 1))
    await asyncio.wait_for(failed.wait(), timeout=1.0)
    for _ in range(100):
        if created and created[0].close_calls >= 1:
            break
        await asyncio.sleep(0.01)
    assert created and created[0].close_calls >= 1

    await asyncio.wait_for(t2.write(PointKind.COIL, 5, [1]), timeout=0.25)
    assert any(call[0] == 2 for client in created for call in client.write_calls)

    assert await asyncio.wait_for(read_task, timeout=2.0) == [0]
    await t1.close()
    await t2.close()


# --------------------------------------------------------------------------- #
# devices/registry.py：connect_all 捕获 RTU _attach 的 ProfileError
# --------------------------------------------------------------------------- #


class _ConnectClient:
    def __init__(self) -> None:
        self.connected = False
        self.connect_calls = 0
        self.close_calls = 0

    async def connect(self) -> bool:
        self.connect_calls += 1
        self.connected = True
        return True

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False


def _rtu_profile(device_id: str, baudrate: int) -> DeviceProfile:
    return DeviceProfile.model_validate(
        {
            "id": device_id,
            "transport": {
                "kind": "modbus_rtu",
                "serial_port": "COM_FIX_TEST",
                "baudrate": baudrate,
                "bytesize": 8,
                "parity": "N",
                "stopbits": 1,
                "timeout_s": 0.5,
                "retries": 0,
                "unit_id": 1,
            },
            "points": {"relay": {"kind": "coil", "address": 0, "dtype": "bool"}},
        }
    )


async def test_connect_all_reports_profile_error_without_aborting_batch() -> None:
    pool = SerialBusPool()
    created: list[_ConnectClient] = []

    def factory() -> _ConnectClient:
        client = _ConnectClient()
        created.append(client)
        return client

    cfg_a = rtu_config(baudrate=9600)
    cfg_b = rtu_config(baudrate=19200)
    transport_a = ModbusRtuTransport(cfg_a, factory, pool)
    await transport_a.close()  # 释放总线；下一次连接会走 _attach()
    transport_b = ModbusRtuTransport(cfg_b, factory, pool)

    registry = DeviceRegistry(
        {
            "a": Device(_rtu_profile("a", 9600), transport_a),
            "b": Device(_rtu_profile("b", 19200), transport_b),
        }
    )
    results = await registry.connect_all()

    assert results["b"] is None
    assert results["a"] is not None and "不一致" in results["a"]
    assert transport_b.connected is True
    await registry.close_all()


# --------------------------------------------------------------------------- #
# state/poller.py：退避溢出、慢读时钟、链路失败短路
# --------------------------------------------------------------------------- #


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _FailingGateway:
    def __init__(self, clock: _Clock, *, advance_s: float = 0.0) -> None:
        self._clock = clock
        self.advance_s = advance_s
        self.calls: list[tuple[str, str]] = []

    async def read(self, device_id: str, point: str) -> PointReading:
        self.calls.append((device_id, point))
        self._clock.now += self.advance_s
        raise TransportUnavailable("总线掉线")


def test_poller_backoff_caps_without_overflow() -> None:
    poller = StatePoller(
        object(),  # type: ignore[arg-type]
        [],
        interval_s=1.0,
        max_consecutive_errors=3,
    )
    assert poller._backoff(3) == 2.0  # 既有语义：首次拉长 = 2 * interval
    assert poller._backoff(1026) == 60.0
    assert poller._backoff(5000) == 60.0


async def test_poller_long_failure_streak_keeps_bookkeeping() -> None:
    clock = _Clock()
    gateway = _FailingGateway(clock)
    poller = StatePoller(
        gateway,  # type: ignore[arg-type]
        [("dead", "p")],
        interval_s=1.0,
        max_consecutive_errors=1,
        clock=clock,
    )
    poller._failures["dead"] = 1026

    await poller._tick()

    assert poller._next_attempt["dead"] == pytest.approx(60.0)
    assert poller.consecutive_error_ticks == 1


async def test_poller_link_failure_skips_remaining_points_and_uses_fresh_clock() -> None:
    clock = _Clock()
    gateway = _FailingGateway(clock, advance_s=2.0)
    poller = StatePoller(
        gateway,  # type: ignore[arg-type]
        [("dead", f"p{index}") for index in range(5)],
        interval_s=1.0,
        max_consecutive_errors=1,
        clock=clock,
    )

    await poller._tick()
    assert len(gateway.calls) == 1, "链路级失败后本轮剩余点不再逐个等超时"
    assert clock.now == 2.0
    assert poller._next_attempt["dead"] > clock.now, "退避必须以周期结束时的时钟计算"

    await poller._tick()
    assert len(gateway.calls) == 1, "退避窗口内下一轮应跳过该设备"


class _MixedGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def read(self, device_id: str, point: str) -> PointReading:
        self.calls.append((device_id, point))
        if point == "bad":
            raise ProtocolError("从站返回异常码 2")
        return PointReading(
            device_id=device_id, point=point, value=0, quality=Quality.GOOD
        )


async def test_poller_protocol_error_stays_point_scoped() -> None:
    gateway = _MixedGateway()
    poller = StatePoller(
        gateway,  # type: ignore[arg-type]
        [("board", "bad"), ("board", "good")],
        interval_s=0.01,
        max_consecutive_errors=2,
    )

    await poller._tick()
    await poller._tick()
    await poller._tick()

    assert gateway.calls.count(("board", "bad")) == 2
    assert gateway.calls.count(("board", "good")) == 3, "点级错误不能拖累同设备健康点"
