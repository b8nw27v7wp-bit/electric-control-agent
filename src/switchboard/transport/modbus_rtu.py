"""Modbus RTU（串口）传输层。

**当前是骨架**：`connect()` 抛 `NotImplementedError`。
补实现时注意以下几点，它们是现场踩过的坑：

1. **串口独占。** 同一 COM 口不能被两个进程打开；多设备共享一条 RS-485 总线时，
   必须复用同一个 client，靠 `unit_id` 区分从站——不要一台设备建一个连接。
2. **帧间隔。** 波特率 9600 下帧间需要 ≥3.5 字符时间，pymodbus 默认已处理，
   但如果自己拼帧必须补上，否则从站丢帧。
3. **重试。** 总线超时重试可以，但写命令重试要确认是"没发出去"还是"发出去了没回应"。
   骨架的约定是传输层不重放业务命令，上层不重试写。

    connect()   → AsyncModbusSerialClient(port=serial_port, baudrate=, bytesize=,
                  parity=, stopbits=, timeout=); await client.connect()
    read()/write() → 同 modbus_tcp 的映射，多传 slave=unit_id
"""

from __future__ import annotations

from switchboard.errors import TransportUnavailable
from switchboard.models import PointKind
from switchboard.transport.base import TransportConfig


class ModbusRtuTransport:
    def __init__(self, config: TransportConfig) -> None:
        self._config = config
        self._connected = False

    @property
    def config(self) -> TransportConfig:
        return self._config

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        raise NotImplementedError(
            "Modbus RTU 传输层尚未实现。参考本模块 docstring 的 pymodbus 映射与串口注意事项。"
        )

    async def close(self) -> None:
        self._connected = False

    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        if not self._connected:
            raise TransportUnavailable("Modbus RTU 未连接")
        raise NotImplementedError

    async def write(self, kind: PointKind, address: int, values: list[int]) -> None:
        if not self._connected:
            raise TransportUnavailable("Modbus RTU 未连接")
        raise NotImplementedError
