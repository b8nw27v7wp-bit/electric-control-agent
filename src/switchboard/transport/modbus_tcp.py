"""Modbus TCP 传输层。

**当前是骨架**：`connect()` 抛 `NotImplementedError`。
补实现时按下表映射到 pymodbus 3.x，不要把业务语义带进这一层。

    connect()   → AsyncModbusTcpClient(host, port=port); await client.connect()
    read()      → client.read_coils / read_discrete_inputs / read_holding_registers /
                  read_input_registers(address=, count=, slave=unit_id)
                  → result.registers 或结果位列表，统一成 list[int]
    write()     → client.write_coil(address, bool) / write_register(address, value) /
                  write_registers(address, values)
    close()     → client.close()

重试只在**传输层**做（`config.retries`），绝不重放业务命令——
写命令重放可能导致重复动作。
"""

from __future__ import annotations

from switchboard.errors import TransportUnavailable
from switchboard.models import PointKind
from switchboard.transport.base import TransportConfig


class ModbusTcpTransport:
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
            "Modbus TCP 传输层尚未实现。参考本模块 docstring 的 pymodbus 映射表。"
        )

    async def close(self) -> None:
        self._connected = False

    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        if not self._connected:
            raise TransportUnavailable("Modbus TCP 未连接")
        raise NotImplementedError

    async def write(self, kind: PointKind, address: int, values: list[int]) -> None:
        if not self._connected:
            raise TransportUnavailable("Modbus TCP 未连接")
        raise NotImplementedError
