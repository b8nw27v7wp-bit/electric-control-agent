"""Device 运行时：把档案和传输层拼在一起。

职责边界很窄——只做「点名 ↔ 原始字」的翻译与收发。
**不做策略判定、不做回读校验、不更新影子状态**。那些是 gateway 的事。
"""

from __future__ import annotations

import time

from switchboard.devices.profile import DeviceProfile, PointSpec
from switchboard.errors import ProfileError, TransportError
from switchboard.models import PointReading, PointValue, Quality, utcnow
from switchboard.transport.base import Transport


class Device:
    def __init__(self, profile: DeviceProfile, transport: Transport) -> None:
        self._profile = profile
        self._transport = transport

    # -- 元信息 ------------------------------------------------------------ #

    @property
    def id(self) -> str:
        return self._profile.id

    @property
    def profile(self) -> DeviceProfile:
        return self._profile

    @property
    def transport(self) -> Transport:
        return self._transport

    def spec(self, point: str) -> PointSpec:
        return self._profile.spec(point)

    # -- 生命周期 ---------------------------------------------------------- #

    async def connect(self) -> None:
        await self._transport.connect()

    async def close(self) -> None:
        await self._transport.close()

    @property
    def connected(self) -> bool:
        return self._transport.connected

    # -- 读写 -------------------------------------------------------------- #

    async def read_point(self, point: str) -> PointReading:
        """读取一个点。

        传输失败**不吞掉**：异常向上抛，由 gateway 决定是标记离线还是重试。
        解码越界不抛错，只把 quality 标成 error——现场传感器越界是常态。
        """
        spec = self.spec(point)
        words = await self._transport.read(spec.kind, spec.address, spec.register_count)
        value = spec.decode(words, word_order=self._profile.word_order)
        quality = Quality.ERROR if spec.out_of_range(value) else Quality.GOOD
        return PointReading(
            device_id=self.id,
            point=point,
            value=value,
            unit=spec.unit,
            read_at=utcnow(),
            read_mono=time.monotonic(),
            quality=quality,
            raw=list(words),
        )

    async def _write_point(self, point: str, value: PointValue) -> None:
        """下发一次写入。**只允许 CommandGateway 调用**（唯一写入口）。

        命名带下划线是刻意的：SkillContext / DeviceView 都不暴露它，
        新增 Skill 拿不到绕过策略与审计的写方法。

        不做回读——回读是 gateway 的责任。
        `value` 越界抛 `ProfileError`，且**不会**产生任何总线流量。
        """
        spec = self.spec(point)
        if not spec.effective_writable:
            raise ProfileError(f"{self.id}.{point} 是只读点，拒绝写入")
        words = spec.encode(value, word_order=self._profile.word_order)
        await self._transport.write(spec.kind, spec.address, words)

    async def probe(self) -> bool:
        """探测设备是否在线。读第一个点，成功即视为在线。"""
        first = next(iter(self._profile.points), None)
        if first is None:
            return False
        try:
            await self.read_point(first)
            return True
        except (TransportError, ProfileError):
            return False

    def __repr__(self) -> str:
        return f"<Device {self.id} points={len(self._profile.points)}>"
