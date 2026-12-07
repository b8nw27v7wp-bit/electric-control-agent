"""内存传输层。

用途有两个，都很重要：

1. **测试**：不接硬件也能覆盖策略、回执、回读校验的全部路径。
2. **离线演示**：`switchboard selftest` 在没有设备时跑通完整链路。

刻意保留了几种"坏硬件"行为，因为真实现场就是这样：
- `fail_next_write` —— 写成功但值没变（继电器没吸合）
- `offline`         —— 设备掉线
- `exception_code`  —— 从站返回异常响应
"""

from __future__ import annotations

import asyncio

from switchboard.errors import ProtocolError, TransportUnavailable
from switchboard.models import PointKind
from switchboard.transport.base import TransportConfig


class MockTransport:
    """一个足够真实的假总线。"""

    def __init__(self, config: TransportConfig) -> None:
        self._config = config
        self._connected = False
        self._lock = asyncio.Lock()
        self._bits: dict[tuple[PointKind, int], int] = {}
        self._registers: dict[tuple[PointKind, int], int] = {}

        # --- 故障注入开关 ---
        self.offline: bool = False
        self.exception_code: int | None = None
        self.fail_next_write: bool = False

        # --- 观测 ---
        self.write_log: list[tuple[PointKind, int, list[int]]] = []

    # -- 生命周期 ---------------------------------------------------------- #

    @property
    def config(self) -> TransportConfig:
        return self._config

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        if self.offline:
            raise TransportUnavailable("mock 设备被标记为离线")
        self._connected = True

    async def close(self) -> None:
        self._connected = False

    def _ensure(self) -> None:
        if not self._connected:
            raise TransportUnavailable("mock 传输层尚未连接")
        if self.offline:
            raise TransportUnavailable("mock 设备被标记为离线")
        if self.exception_code is not None:
            raise ProtocolError(f"从站返回异常码 {self.exception_code}")

    # -- 读写 -------------------------------------------------------------- #

    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        async with self._lock:
            self._ensure()
            if count <= 0:
                raise ValueError("count 必须为正")
            if kind.is_bit:
                return [self._bits.get((kind, address + i), 0) for i in range(count)]
            return [self._registers.get((kind, address + i), 0) for i in range(count)]

    async def write(self, kind: PointKind, address: int, values: list[int]) -> None:
        async with self._lock:
            self._ensure()
            if not kind.default_writable:
                raise ValueError(f"{kind} 是只读区，不能写入")
            if not values:
                raise ValueError("values 不能为空")
            for v in values:
                if not 0 <= v <= 0xFFFF:
                    raise ValueError(f"值 {v} 超出 16 位范围")

            # 故障注入：模拟"命令发出去了，设备没动"
            if self.fail_next_write:
                self.fail_next_write = False
                self.write_log.append((kind, address, list(values)))
                return

            if kind.is_bit:
                for i, v in enumerate(values):
                    self._bits[(kind, address + i)] = 1 if v else 0
            else:
                for i, v in enumerate(values):
                    self._registers[(kind, address + i)] = v
            self.write_log.append((kind, address, list(values)))

    # -- 测试辅助 ---------------------------------------------------------- #

    def seed_words(self, kind: PointKind, address: int, words: list[int]) -> None:
        """直接摆一段原始字，绕过写路径（模拟上电时的硬件状态）。

        多寄存器点（int32/uint32/float32）会一次摆两个单元。
        """
        for offset, word in enumerate(words):
            if kind.is_bit:
                self._bits[(kind, address + offset)] = 1 if word else 0
            else:
                self._registers[(kind, address + offset)] = int(word) & 0xFFFF

    def seed_register(self, kind: PointKind, address: int, value: int) -> None:
        """摆单个单元的便捷写法。"""
        self.seed_words(kind, address, [value])


class MockTransportFactory:
    """按配置构造 mock 传输层，并记录创建过的实例供断言。"""

    def __init__(self) -> None:
        self.created: list[MockTransport] = []

    def __call__(self, config: TransportConfig) -> MockTransport:
        transport = MockTransport(config)
        self.created.append(transport)
        return transport
