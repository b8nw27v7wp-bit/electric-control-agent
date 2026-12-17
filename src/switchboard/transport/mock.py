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
from switchboard.transport._modbus import (
    _check_read_request,
    _check_write_request,
)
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

        # --- 点表边界（由 DeviceRegistry 按档案绑定） ---
        #: 每类数据区允许的地址区间。空表示尚未绑定（直接构造 MockTransport 时
        #: 保持宽松），绑定后越界读写抛 ProtocolError——1-based 地址、差一、
        #: int32 跨错寄存器这些档案错误在离线测试里也能暴露。
        self._spans: dict[PointKind, list[tuple[int, int]]] = {}

        # --- 设备反馈模拟 ---
        #: 源位点 → 跟随变化的反馈位点列表。真机上「启停」写下去后「运行」
        #: 反馈会随继电器吸合/释放变化；mock 预置的是静态初值，不登记这层
        #: 跟随关系的话，关掉设备后运行台数永远不变。
        self._followers: dict[tuple[PointKind, int], list[tuple[PointKind, int]]] = {}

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

    def define_span(self, kind: PointKind, address: int, count: int) -> None:
        """登记档案里一个点占用的地址区间。由 `DeviceRegistry` 在装配时调用。"""
        self._spans.setdefault(kind, []).append((address, address + count))

    def link_feedback(
        self,
        source_kind: PointKind,
        source_address: int,
        target_kind: PointKind,
        target_address: int,
    ) -> None:
        """登记反馈跟随关系：写源位点后目标位点同步取相同原始值。

        支持位点（coil → discrete_input 的启停/运行反馈）与寄存器
        （holding_register → input_register 的设定/实际开度反馈）；两类之间
        不混用。由 `DeviceRegistry` 按档案点名的 `_enable`/`_run`、
        `_setpoint`/`_opening` 配对绑定。
        """
        if source_kind.is_bit != target_kind.is_bit:
            return
        targets = self._followers.setdefault((source_kind, source_address), [])
        target = (target_kind, target_address)
        if target not in targets:
            targets.append(target)

    def _propagate_feedback(self, kind: PointKind, address: int, value: int) -> None:
        """把一次源位点写入/预置同步到登记的反馈位点。"""
        for target_kind, target_address in self._followers.get((kind, address), ()):
            if target_kind.is_bit:
                self._bits[(target_kind, target_address)] = 1 if value else 0
            else:
                self._registers[(target_kind, target_address)] = int(value) & 0xFFFF

    def _check_address(self, kind: PointKind, address: int, count: int) -> None:
        spans = self._spans.get(kind)
        if not spans:
            return  # 未绑定布局：保持宽松（单元测试直接构造时）
        end = address + count
        if not any(start <= address and end <= stop for start, stop in spans):
            raise ProtocolError(
                f"从站返回异常码 2（非法数据地址）：{kind} @ {address}+{count} "
                "不在档案点表范围内"
            )

    # -- 读写 -------------------------------------------------------------- #

    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        async with self._lock:
            self._ensure()
            # 与真实 Modbus 层共用同一套读写请求校验，保证单测在 mock 上
            # 能被拒绝的非法请求在真机上同样在发帧前被拒绝。
            _check_read_request(kind, count)
            self._check_address(kind, address, count)
            if kind.is_bit:
                return [self._bits.get((kind, address + i), 0) for i in range(count)]
            return [self._registers.get((kind, address + i), 0) for i in range(count)]

    async def write(self, kind: PointKind, address: int, values: list[int]) -> None:
        async with self._lock:
            self._ensure()
            _check_write_request(kind, values)
            self._check_address(kind, address, len(values))

            # 故障注入：模拟"命令发出去了，设备没动"
            if self.fail_next_write:
                self.fail_next_write = False
                self.write_log.append((kind, address, list(values)))
                return

            if kind.is_bit:
                for i, v in enumerate(values):
                    bit = 1 if v else 0
                    index = address + i
                    self._bits[(kind, index)] = bit
                    # 设备反馈跟随：启停位写入后，对应的运行反馈同步翻转。
                    self._propagate_feedback(kind, index, bit)
            else:
                for i, v in enumerate(values):
                    index = address + i
                    self._registers[(kind, index)] = v
                    # 设定值写入后，对应的实际开度反馈同步更新。
                    self._propagate_feedback(kind, index, v)
            self.write_log.append((kind, address, list(values)))

    # -- 测试辅助 ---------------------------------------------------------- #

    def seed_words(
        self,
        kind: PointKind,
        address: int,
        words: list[int],
        *,
        follow: bool = False,
    ) -> None:
        """直接摆一段原始字，绕过写路径（模拟上电时的硬件状态）。

        多寄存器点（int32/uint32/float32）会一次摆两个单元。
        `follow=True` 时把反馈跟随位点一并同步（供「设备调试」预置控制点位，
        保持与真实写入一致的联动）；上电初值预置保持 `follow=False`，尊重档案
        里显式给出的静态初值。
        """
        for offset, word in enumerate(words):
            index = address + offset
            if kind.is_bit:
                value = 1 if word else 0
                self._bits[(kind, index)] = value
            else:
                value = int(word) & 0xFFFF
                self._registers[(kind, index)] = value
            if follow:
                self._propagate_feedback(kind, index, value)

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
