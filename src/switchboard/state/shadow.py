"""影子状态。

**核心原则：状态是缓存，不是事实。**

一条读数进入这里时带着时间戳。超过点的 `stale_after` 之后，
它仍然存在，但必须被视为不可信——互锁判定遇到 stale 会 fail-closed，
LLM 上下文里出现的每个数值都必须带 quality。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta

from switchboard.models import PointReading, Quality, utcnow

PointKey = tuple[str, str]  # (device_id, point)


class ShadowState:
    def __init__(self, capacity: int = 4096) -> None:
        self._readings: dict[PointKey, PointReading] = {}
        self._capacity = capacity

    # -- 写入 -------------------------------------------------------------- #

    def update(self, reading: PointReading) -> None:
        self._readings[(reading.device_id, reading.point)] = reading
        if len(self._readings) > self._capacity:
            # dict 保序，淘汰最早插入的键
            for key in list(self._readings)[: len(self._readings) - self._capacity]:
                del self._readings[key]

    # -- 读取 -------------------------------------------------------------- #

    def get(self, device_id: str, point: str) -> PointReading | None:
        return self._readings.get((device_id, point))

    def aged(
        self,
        device_id: str,
        point: str,
        stale_after: timedelta,
        *,
        now: datetime | None = None,
    ) -> PointReading | None:
        """读取并施加陈旧判定。

        返回的副本 `quality` 可能是 `stale`；`error` 原样保留。
        """
        reading = self.get(device_id, point)
        if reading is None:
            return None
        if reading.quality is Quality.ERROR:
            return reading
        if reading.age(now) > stale_after:
            return reading.with_quality(Quality.STALE)
        return reading

    def snapshot(
        self,
        stale_after: Mapping[PointKey, timedelta] | None = None,
        *,
        now: datetime | None = None,
    ) -> dict[PointKey, PointReading]:
        """一致性快照。策略引擎只吃快照，不吃活对象——这样判定可回放。

        `stale_after` 缺省时按 5s 判陈旧。
        """
        now = now or utcnow()
        default = timedelta(seconds=5)
        result: dict[PointKey, PointReading] = {}
        for key, reading in self._readings.items():
            threshold = (stale_after or {}).get(key, default)
            if reading.quality is not Quality.ERROR and reading.age(now) > threshold:
                result[key] = reading.with_quality(Quality.STALE)
            else:
                result[key] = reading
        return result

    # -- 辅助 -------------------------------------------------------------- #

    def forget(self, device_id: str) -> None:
        """设备被移除或确认离线时清空其读数。"""
        for key in [k for k in self._readings if k[0] == device_id]:
            del self._readings[key]

    def __len__(self) -> int:
        return len(self._readings)

    def __iter__(self) -> Iterator[PointKey]:
        return iter(self._readings)

    def describe(
        self,
        stale_after: Mapping[PointKey, timedelta] | None = None,
        *,
        now: datetime | None = None,
    ) -> str:
        """给人/模型看的状态清单。**走陈旧判定**，不会把旧读数说成 good。"""
        readings = self.snapshot(stale_after, now=now)
        if not readings:
            return "（影子状态为空）"
        lines = []
        for (device_id, point), reading in sorted(readings.items()):
            unit = f" {reading.unit}" if reading.unit else ""
            age = reading.age(now).total_seconds()
            lines.append(
                f"{device_id}.{point} = {reading.value}{unit} "
                f"[{reading.quality}, {age:.1f}s 前]"
            )
        return "\n".join(lines)
