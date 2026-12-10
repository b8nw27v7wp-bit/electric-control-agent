"""Modbus TCP / RTU 传输层测试。

不连真实硬件：用假 client 验证「数据区映射、单位号传递、响应解析、
错误归一化、重试边界、串口总线复用」这些纯协议行为。

刻意覆盖的边界：
- 位响应按字节补齐 → 必须截断到 count
- 寄存器超过 16 位 → 必须掩码
- 从站异常码 → ProtocolError 且不重试
- 写超时 → 不重放（只尝试一次）
- 同一串口上的两台从站 → 共用一个 client 和一把锁
"""

from __future__ import annotations

from typing import Any

import pytest

from switchboard.errors import (
    ProfileError,
    ProtocolError,
    TransportTimeout,
    TransportUnavailable,
)
from switchboard.models import PointKind, TransportKind
from switchboard.transport.base import TransportConfig
from switchboard.transport.modbus_rtu import (
    ModbusRtuTransport,
    SerialBusPool,
)
from switchboard.transport.modbus_tcp import ModbusTcpTransport


class FakeResponse:
    def __init__(
        self,
        *,
        bits: list[bool] | None = None,
        registers: list[int] | None = None,
        error_code: int | None = None,
    ) -> None:
        self.bits = bits
        self.registers = registers
        self._error_code = error_code
        if error_code is not None:
            self.exception_code = error_code

    def isError(self) -> bool:  # noqa: N802 - 对齐 pymodbus 的命名
        return self._error_code is not None


class FakeClient:
    """够真的假 pymodbus client：记录调用、可注入故障。"""

    def __init__(self) -> None:
        self.connected = False
        self.connect_calls = 0
        self.close_calls = 0
        self.calls: list[tuple[str, int, Any, int]] = []
        self.coils: dict[int, int] = {}
        self.discrete_inputs: dict[int, int] = {}
        self.holding_registers: dict[int, int] = {}
        self.input_registers: dict[int, int] = {}

        self.fail_connect: Exception | None = None
        self.read_errors: list[Exception | None] = []
        self.write_error: Exception | None = None
        self.response_error_code: int | None = None
        self.read_error_code: int | None = None
        self.pad_bits = 0
        self.truncate_registers = False

    # -- 生命周期 ---------------------------------------------------------- #

    async def connect(self) -> bool:
        self.connect_calls += 1
        if self.fail_connect is not None:
            raise self.fail_connect
        self.connected = True
        return True

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False

    # -- 读 ---------------------------------------------------------------- #

    def _raise_read_error(self) -> None:
        if self.read_errors:
            error = self.read_errors.pop(0)
            if error is not None:
                raise error

    def _bits(self, source: dict[int, int], address: int, count: int) -> FakeResponse:
        bits = [bool(source.get(address + i, 0)) for i in range(count)]
        bits.extend([False] * self.pad_bits)
        return FakeResponse(bits=bits)

    def _regs(self, source: dict[int, int], address: int, count: int) -> FakeResponse:
        registers = [source.get(address + i, 0) for i in range(count)]
        if self.truncate_registers and registers:
            registers = registers[:-1]
        return FakeResponse(registers=registers)

    def _read_response(self, build: Any) -> FakeResponse:
        """异常码是返回值而不是异常，单独模拟。"""
        if self.read_error_code is not None:
            return FakeResponse(error_code=self.read_error_code)
        return build()

    async def read_coils(self, address: int, *, count: int = 1, device_id: int = 1) -> FakeResponse:
        self.calls.append(("read_coils", address, count, device_id))
        self._raise_read_error()
        return self._read_response(lambda: self._bits(self.coils, address, count))

    async def read_discrete_inputs(
        self, address: int, *, count: int = 1, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("read_discrete_inputs", address, count, device_id))
        self._raise_read_error()
        return self._read_response(lambda: self._bits(self.discrete_inputs, address, count))

    async def read_holding_registers(
        self, address: int, *, count: int = 1, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("read_holding_registers", address, count, device_id))
        self._raise_read_error()
        return self._read_response(lambda: self._regs(self.holding_registers, address, count))

    async def read_input_registers(
        self, address: int, *, count: int = 1, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("read_input_registers", address, count, device_id))
        self._raise_read_error()
        return self._read_response(lambda: self._regs(self.input_registers, address, count))

    # -- 写 ---------------------------------------------------------------- #

    def _check_write(self) -> FakeResponse:
        if self.write_error is not None:
            raise self.write_error
        return FakeResponse(error_code=self.response_error_code)

    async def write_coil(self, address: int, value: bool, *, device_id: int = 1) -> FakeResponse:
        self.calls.append(("write_coil", address, bool(value), device_id))
        return self._check_write()

    async def write_coils(
        self, address: int, values: list[bool], *, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("write_coils", address, [bool(v) for v in values], device_id))
        return self._check_write()

    async def write_register(self, address: int, value: int, *, device_id: int = 1) -> FakeResponse:
        self.calls.append(("write_register", address, value, device_id))
        return self._check_write()

    async def write_registers(
        self, address: int, values: list[int], *, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("write_registers", address, list(values), device_id))
        return self._check_write()


class LegacyFakeClient(FakeClient):
    """pymodbus <3.8 的签名：单位号叫 slave。"""

    async def read_coils(self, address: int, *, count: int = 1, slave: int = 1) -> FakeResponse:  # type: ignore[override]
        self.calls.append(("read_coils", address, count, slave))
        return self._bits(self.coils, address, count)


def tcp_config(**overrides: Any) -> TransportConfig:
    data: dict[str, Any] = {
        "kind": TransportKind.MODBUS_TCP,
        "host": "127.0.0.1",
        "port": 1502,
        "unit_id": 7,
        "timeout_s": 0.5,
        "retries": 0,
    }
    data.update(overrides)
    return TransportConfig(**data)


def rtu_config(**overrides: Any) -> TransportConfig:
    data: dict[str, Any] = {
        "kind": TransportKind.MODBUS_RTU,
        "serial_port": "COM9",
        "baudrate": 9600,
        "unit_id": 1,
        "timeout_s": 0.5,
        "retries": 0,
    }
    data.update(overrides)
    return TransportConfig(**data)


def tcp(client: FakeClient, **overrides: Any) -> ModbusTcpTransport:
    return ModbusTcpTransport(tcp_config(**overrides), client_factory=lambda: client)


# --------------------------------------------------------------------------- #
# 读
# --------------------------------------------------------------------------- #


async def test_read_coils_returns_zero_one_and_passes_unit() -> None:
    client = FakeClient()
    client.coils = {2: 1}
    transport = tcp(client)

    assert await transport.read(PointKind.COIL, 2, 2) == [1, 0]
    assert client.calls == [("read_coils", 2, 2, 7)]


async def test_read_bits_are_truncated_to_count() -> None:
    client = FakeClient()
    client.coils = {0: 1, 1: 1, 2: 1}
    client.pad_bits = 5  # pymodbus 把位补齐到字节边界
    transport = tcp(client)

    assert await transport.read(PointKind.COIL, 0, 3) == [1, 1, 1]


async def test_read_registers_dispatch_all_areas() -> None:
    client = FakeClient()
    client.discrete_inputs = {5: 1}
    client.holding_registers = {10: 500}
    client.input_registers = {20: 220}
    transport = tcp(client)

    assert await transport.read(PointKind.DISCRETE_INPUT, 5, 1) == [1]
    assert await transport.read(PointKind.HOLDING_REGISTER, 10, 1) == [500]
    assert await transport.read(PointKind.INPUT_REGISTER, 20, 1) == [220]
    assert [call[0] for call in client.calls] == [
        "read_discrete_inputs",
        "read_holding_registers",
        "read_input_registers",
    ]


async def test_read_masks_registers_to_16_bits() -> None:
    client = FakeClient()
    client.holding_registers = {0: 70000}
    transport = tcp(client)

    assert await transport.read(PointKind.HOLDING_REGISTER, 0, 1) == [70000 & 0xFFFF]


async def test_short_register_response_is_protocol_error() -> None:
    client = FakeClient()
    client.truncate_registers = True
    transport = tcp(client)

    with pytest.raises(ProtocolError, match="长度不符"):
        await transport.read(PointKind.HOLDING_REGISTER, 0, 2)


async def test_slave_kwarg_for_old_pymodbus() -> None:
    client = LegacyFakeClient()
    transport = ModbusTcpTransport(tcp_config(), client_factory=lambda: client)

    await transport.read(PointKind.COIL, 0, 1)
    assert client.calls == [("read_coils", 0, 1, 7)]


async def test_read_rejects_invalid_count_before_touching_bus() -> None:
    client = FakeClient()
    transport = tcp(client)

    with pytest.raises(ValueError):
        await transport.read(PointKind.COIL, 0, 0)
    with pytest.raises(ValueError):
        await transport.read(PointKind.HOLDING_REGISTER, 0, 126)
    assert client.connect_calls == 0


# --------------------------------------------------------------------------- #
# 写
# --------------------------------------------------------------------------- #


async def test_write_single_and_multiple_coils() -> None:
    client = FakeClient()
    transport = tcp(client)

    await transport.write(PointKind.COIL, 3, [1])
    await transport.write(PointKind.COIL, 4, [1, 0, 1])

    assert client.calls == [
        ("write_coil", 3, True, 7),
        ("write_coils", 4, [True, False, True], 7),
    ]


async def test_write_single_and_multiple_registers() -> None:
    client = FakeClient()
    transport = tcp(client)

    await transport.write(PointKind.HOLDING_REGISTER, 10, [300])
    await transport.write(PointKind.HOLDING_REGISTER, 12, [1, 2])

    assert client.calls == [
        ("write_register", 10, 300, 7),
        ("write_registers", 12, [1, 2], 7),
    ]


async def test_write_rejects_readonly_area_without_bus_traffic() -> None:
    client = FakeClient()
    transport = tcp(client)

    with pytest.raises(ValueError, match="只读区"):
        await transport.write(PointKind.INPUT_REGISTER, 0, [1])
    assert client.connect_calls == 0


async def test_write_rejects_out_of_range_value() -> None:
    client = FakeClient()
    transport = tcp(client)

    with pytest.raises(ValueError, match="16 位"):
        await transport.write(PointKind.HOLDING_REGISTER, 0, [70000])


async def test_write_never_retries_on_timeout() -> None:
    client = FakeClient()
    client.write_error = TimeoutError()
    transport = tcp(client, retries=2)

    with pytest.raises(TransportTimeout):
        await transport.write(PointKind.COIL, 0, [1])

    assert len(client.calls) == 1  # 只尝试一次，绝不重放
    assert client.close_calls == 1  # 但连接被标记为不可用


async def test_write_error_response_is_protocol_error() -> None:
    client = FakeClient()
    client.response_error_code = 4
    transport = tcp(client)

    with pytest.raises(ProtocolError, match="异常码 4"):
        await transport.write(PointKind.COIL, 0, [1])


# --------------------------------------------------------------------------- #
# 连接与错误归一化
# --------------------------------------------------------------------------- #


async def test_connect_failure_maps_to_unavailable() -> None:
    client = FakeClient()
    client.fail_connect = ConnectionError("connection refused")
    transport = tcp(client)

    with pytest.raises(TransportUnavailable, match="无法连接"):
        await transport.connect()
    assert transport.connected is False


async def test_connect_is_idempotent() -> None:
    client = FakeClient()
    transport = tcp(client)

    await transport.connect()
    await transport.connect()

    assert client.connect_calls == 1


async def test_close_is_idempotent() -> None:
    client = FakeClient()
    transport = tcp(client)
    await transport.connect()

    await transport.close()
    await transport.close()

    assert client.close_calls == 1
    assert transport.connected is False


async def test_operation_connects_lazily() -> None:
    client = FakeClient()
    transport = tcp(client)

    assert client.connect_calls == 0
    await transport.read(PointKind.COIL, 0, 1)
    assert client.connect_calls == 1


async def test_read_retries_then_succeeds() -> None:
    client = FakeClient()
    client.read_errors = [TimeoutError()]
    transport = tcp(client, retries=1)

    assert await transport.read(PointKind.COIL, 0, 1) == [0]
    assert client.connect_calls == 2  # 第一次超时后重连
    assert len(client.calls) == 2


async def test_read_retries_exhausted_is_timeout() -> None:
    client = FakeClient()
    client.read_errors = [TimeoutError(), TimeoutError()]
    transport = tcp(client, retries=1)

    with pytest.raises(TransportTimeout):
        await transport.read(PointKind.COIL, 0, 1)
    assert len(client.calls) == 2


async def test_protocol_error_is_not_retried() -> None:
    client = FakeClient()
    client.read_error_code = 2
    transport = tcp(client, retries=2)

    with pytest.raises(ProtocolError, match="异常码 2"):
        await transport.read(PointKind.COIL, 0, 1)
    assert len(client.calls) == 1


# --------------------------------------------------------------------------- #
# RTU：同一串口复用 client
# --------------------------------------------------------------------------- #


async def test_rtu_shares_one_client_across_units_on_same_port() -> None:
    created: list[FakeClient] = []

    def factory() -> FakeClient:
        client = FakeClient()
        created.append(client)
        return client

    pool = SerialBusPool()
    t1 = ModbusRtuTransport(rtu_config(unit_id=1), factory, pool)
    t2 = ModbusRtuTransport(rtu_config(unit_id=2), factory, pool)

    assert created == []  # 构造不碰串口
    await t1.connect()
    await t2.connect()
    assert len(created) == 1
    assert created[0].connect_calls == 1  # 第二个从站复用已连接的总线

    await t1.read(PointKind.COIL, 0, 1)
    await t2.read(PointKind.COIL, 0, 1)
    assert [call[3] for call in created[0].calls] == [1, 2]  # 同一 client，不同 unit

    await t1.close()
    assert created[0].connected is True  # 还有从站在用
    await t2.close()
    assert created[0].connected is False
    assert len(pool) == 0


async def test_rtu_conflicting_framing_on_same_port_rejected() -> None:
    pool = SerialBusPool()
    ModbusRtuTransport(rtu_config(baudrate=9600), lambda: FakeClient(), pool)

    with pytest.raises(ProfileError, match="不一致"):
        ModbusRtuTransport(rtu_config(baudrate=19200), lambda: FakeClient(), pool)


async def test_rtu_close_without_connect_releases_bus() -> None:
    pool = SerialBusPool()
    transport = ModbusRtuTransport(rtu_config(), lambda: FakeClient(), pool)
    assert len(pool) == 1

    await transport.close()
    assert len(pool) == 0


async def test_rtu_can_reconnect_after_close() -> None:
    """`close()` 只释放总线引用，不能让实例永久报废（P3-19）。"""
    created: list[FakeClient] = []

    def factory() -> FakeClient:
        client = FakeClient()
        created.append(client)
        return client

    pool = SerialBusPool()
    transport = ModbusRtuTransport(rtu_config(), factory, pool)
    await transport.connect()
    await transport.close()
    assert len(pool) == 0
    assert transport.connected is False

    assert await transport.read(PointKind.COIL, 0, 1) == [0]
    assert transport.connected is True
    assert len(pool) == 1
    assert len(created) == 2, "重新附着总线后应重建 client"

    await transport.close()


async def test_rtu_missing_pyserial_maps_to_transport_unavailable(monkeypatch) -> None:
    """pymodbus 缺 pyserial 时在构造期抛 RuntimeError，必须变成按设备可处理的错误。"""
    import pymodbus.client as pymodbus_client

    def boom(**kwargs: Any) -> Any:
        raise RuntimeError("Serial client requires pyserial")

    monkeypatch.setattr(pymodbus_client, "AsyncModbusSerialClient", boom)
    pool = SerialBusPool()
    transport = ModbusRtuTransport(rtu_config(), pool=pool)

    with pytest.raises(TransportUnavailable, match="pyserial"):
        await transport.connect()

    await transport.close()


async def test_rtu_read_failure_reconnects_without_losing_bus() -> None:
    client = FakeClient()
    client.read_errors = [TimeoutError()]
    pool = SerialBusPool()
    transport = ModbusRtuTransport(rtu_config(retries=1), lambda: client, pool)

    assert await transport.read(PointKind.COIL, 0, 1) == [0]
    assert client.connect_calls == 2
    assert len(pool) == 1  # 重连后仍持有总线


async def test_rtu_sibling_reset_does_not_leave_stale_client() -> None:
    """一个从站超时重建 client 后，另一个从站不能继续用旧的已关闭 client。"""
    created: list[FakeClient] = []

    def factory() -> FakeClient:
        client = FakeClient()
        created.append(client)
        return client

    pool = SerialBusPool()
    t1 = ModbusRtuTransport(rtu_config(unit_id=1, retries=1), factory, pool)
    t2 = ModbusRtuTransport(rtu_config(unit_id=2, retries=1), factory, pool)
    await t1.connect()
    await t2.connect()

    created[0].read_errors = [TimeoutError()]
    assert await t1.read(PointKind.COIL, 0, 1) == [0]
    assert len(created) == 2, "超时后总线应当重建 client"

    # 兄弟从站必须察觉共享 client 已被替换，而不是继续报告已连接
    assert t2.connected is False

    await t2.read(PointKind.COIL, 1, 1)

    assert created[1].calls[-1][3] == 2, "兄弟从站的读必须落到新 client 上"
    assert all(call[3] == 1 for call in created[0].calls), "旧 client 不应再被使用"
    assert t2.connected is True
