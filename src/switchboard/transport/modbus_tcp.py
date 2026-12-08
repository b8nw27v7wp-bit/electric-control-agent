"""Modbus TCP 传输层。

基于 pymodbus 3.x 的 `AsyncModbusTcpClient`。这一层只做「字节 ↔ 16 位字」，
不知道回路、单位、量程——那些在 devices/ 与 policy/ 里。

实现要点：

- **不做业务重试。** pymodbus client 的 `retries` 固定为 0，重试由
  `transport/_modbus.py` 显式控制：读可以重试，写绝不重放
  （重放可能让物理动作执行两次）。
- **异常响应不是异常。** pymodbus 3.x 把从站异常码放在返回值里
  （`response.isError()`），这里统一转成 `ProtocolError`。
- **从站关键字按签名适配。** `unit_id` 在 pymodbus <3.8 叫 `slave`，
  >=3.8 叫 `device_id`，由基类自动选择。

连接由 `connect()` 建立，`close()` 释放。单台设备失败不影响其他设备
（`DeviceRegistry.connect_all()` 逐台收集错误）。
"""

from __future__ import annotations

from typing import Any

from switchboard.errors import TransportUnavailable
from switchboard.transport._modbus import ClientFactory, ModbusTransportBase
from switchboard.transport.base import TransportConfig

DEFAULT_TCP_PORT = 502


class ModbusTcpTransport(ModbusTransportBase):
    """Modbus TCP 传输层。

    契约：`read()` 返回 `count` 个裸 16 位字，位区返回 0/1；
    失败抛 `TransportError` 子类，绝不返回空列表或默认值。
    """

    def __init__(
        self,
        config: TransportConfig,
        client_factory: ClientFactory | None = None,
    ) -> None:
        super().__init__(config, client_factory)

    def _make_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        try:
            from pymodbus.client import AsyncModbusTcpClient
        except ImportError as exc:  # pragma: no cover - 可选依赖
            raise TransportUnavailable("需要 pymodbus：pip install -e '.[modbus]'") from exc
        return AsyncModbusTcpClient(
            host=self._config.host or "",
            port=self._config.port or DEFAULT_TCP_PORT,
            timeout=self._config.timeout_s,
            # 传输层自己重试；关掉 pymodbus 的内部重试，避免写命令被悄悄重放
            retries=0,
        )
