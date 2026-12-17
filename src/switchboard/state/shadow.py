"""影子状态。

**核心原则：状态是缓存，不是事实。**

一条读数进入这里时带着时间戳。超过点的 `stale_after` 之后，
它仍然存在，但必须被视为不可信——互锁判定遇到 stale 会 fail-closed，
LLM 上下文里出现的每个数值都必须带 quality。
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from switchboard.models import PointReading, PointValue, Quality, utcnow

PointKey = tuple[str, str]  # (device_id, point)

logger = logging.getLogger(__name__)


def _same_value(left: PointValue, right: PointValue) -> bool:
    """读数比较。NaN 是"不可信读数"的合法表示，NaN != NaN 不能当成变化。"""
    if (
        isinstance(left, float)
        and isinstance(right, float)
        and math.isnan(left)
        and math.isnan(right)
    ):
        return True
    return left == right


@dataclass(frozen=True, slots=True)
class ChangeEvent:
    """影子状态的一次**有效变化**。

    只包含 `value` 或 `quality` 发生变化（或首次出现）的更新；
    同一读数被后台 poller 反复刷新不会产生事件。
    `removed=True` 表示该设备读数被 `forget()` 清空：`current` 是带
    `quality=error`/`error="forgotten"` 的占位读数，供 SSE 订阅者感知失效。
    """

    device_id: str
    point: str
    previous: PointReading | None
    current: PointReading
    changed_at: datetime
    removed: bool = False


class ShadowState:
    def __init__(
        self,
        capacity: int = 4096,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity <= 0:
            raise ValueError("capacity 必须为正")
        self._readings: dict[PointKey, PointReading] = {}
        self._capacity = capacity
        #: 单调时钟。陈旧判定必须用它：墙钟会被 NTP 步进/VM 快照恢复拉回，
        #: 让旧读数看起来永不过期（互锁 fail-open）或被误判成"来自未来"。
        self._clock = clock
        #: 变更监听器。同步调用，必须是非阻塞的轻量回调（例如把事件放进
        #: asyncio.Queue）；异常会被记录，但不会打断状态更新。
        self._listeners: list[Callable[[ChangeEvent], None]] = []
        #: 不可被容量淘汰的点（互锁条件点等安全相关点）。显式登记与动态提供器
        #: 取并集；提供器失败时沿用上次结果，绝不能把安全点当普通 LRU 淘汰。
        self._protected: set[PointKey] = set()
        self._protected_provider: Callable[[], Iterable[PointKey]] | None = None
        self._provider_protected: frozenset[PointKey] = frozenset()

    # -- 写入 -------------------------------------------------------------- #

    def update(self, reading: PointReading) -> None:
        key = (reading.device_id, reading.point)
        previous = self._readings.get(key)
        if key in self._readings:
            # 热点 key 更新后移到队尾：淘汰应当是 LRU，而不是 FIFO。
            del self._readings[key]
        self._readings[key] = reading
        if len(self._readings) > self._capacity:
            self._evict_overflow()
        # 只有值或质量真的变了才通知：1s poller 会把同一读数反复写回来，
        # 每次都通知会让订阅端（SSE/前端）被无意义刷新淹没。
        if (
            previous is None
            or not _same_value(previous.value, reading.value)
            or previous.quality != reading.quality
        ):
            self._notify(
                ChangeEvent(
                    device_id=reading.device_id,
                    point=reading.point,
                    previous=previous,
                    current=reading,
                    changed_at=utcnow(),
                )
            )

    # -- 保护点与容量淘汰 -------------------------------------------------- #

    def protect(self, points: Iterable[PointKey]) -> None:
        """登记不可被容量淘汰的点（只影响淘汰选择，不改变其读数语义）。

        契约：重复调用累积登记；`forget()` 仍可显式移除设备读数。
        """
        self._protected.update(points)

    def set_protected_provider(
        self, provider: Callable[[], Iterable[PointKey]] | None
    ) -> None:
        """设置动态受保护点提供器（例如策略的互锁条件点集合）。

        契约：提供器在发生容量淘汰时同步调用，必须轻量、不阻塞、不抛业务异常；
        它抛异常时沿用上次成功结果，不放弃已登记的保护点。传入 `None` 取消。
        """
        self._protected_provider = provider
        if provider is None:
            self._provider_protected = frozenset()

    def _current_protected(self) -> set[PointKey]:
        protected = set(self._protected) | self._provider_protected
        provider = self._protected_provider
        if provider is not None:
            try:
                current = frozenset(provider())
            except Exception:  # noqa: BLE001 - 提供器故障不能把安全相关点当 LRU 淘汰
                logger.exception("读取受保护影子点失败，沿用上次受保护集合")
            else:
                self._provider_protected = current
                protected |= current
        return protected

    def _evict_overflow(self) -> None:
        """淘汰最旧的**未受保护**点；受保护点永不被普通 LRU 淘汰。"""
        protected = self._current_protected()
        excess = len(self._readings) - self._capacity
        evicted = 0
        for stale_key in list(self._readings):
            if evicted >= excess:
                break
            if stale_key in protected:
                continue
            del self._readings[stale_key]
            evicted += 1

    # -- 变更订阅 ---------------------------------------------------------- #

    def add_listener(self, callback: Callable[[ChangeEvent], None]) -> None:
        """注册变更监听器。重复注册同一回调只保留一份。"""
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[ChangeEvent], None]) -> None:
        """移除监听器；不存在时静默返回，便于订阅方无条件清理。"""
        with suppress(ValueError):
            self._listeners.remove(callback)

    def _notify(self, event: ChangeEvent) -> None:
        for callback in tuple(self._listeners):
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - 一个订阅端出错不能打断状态更新
                logger.exception(
                    "影子状态监听器异常（%s.%s），已跳过该订阅端",
                    event.device_id,
                    event.point,
                )

    def _age_seconds(self, reading: PointReading, now: datetime) -> float:
        """读数的年龄（秒）。

        优先用读数自带的单调时钟时刻：墙钟回拨/跳变不影响年龄。
        没有单调时刻的读数（手工构造、测试、旧数据）退回墙钟，
        墙钟为负（读数"来自未来"）同样按陈旧处理。
        """
        if reading.read_mono is not None:
            return self._clock() - reading.read_mono
        return reading.age(now).total_seconds()

    def _is_stale(self, reading: PointReading, threshold: timedelta, now: datetime) -> bool:
        """陈旧判定。`age < 0` 一律按陈旧处理：拿"来自未来"的读数做互锁就是 fail-open。"""
        age = self._age_seconds(reading, now)
        return age < 0 or age > threshold.total_seconds()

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
        if self._is_stale(reading, stale_after, now or utcnow()):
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
            if reading.quality is not Quality.ERROR and self._is_stale(
                reading, threshold, now
            ):
                result[key] = reading.with_quality(Quality.STALE)
            else:
                result[key] = reading
        return result

    # -- 辅助 -------------------------------------------------------------- #

    def forget(self, device_id: str) -> None:
        """设备被移除或确认离线时清空其读数，并通知订阅者这些点已失效。"""
        events: list[ChangeEvent] = []
        changed_at = utcnow()
        for key in [k for k in self._readings if k[0] == device_id]:
            previous = self._readings.pop(key)
            current = previous.with_quality(Quality.ERROR).model_copy(
                update={"error": "forgotten"}
            )
            events.append(
                ChangeEvent(
                    device_id=previous.device_id,
                    point=previous.point,
                    previous=previous,
                    current=current,
                    changed_at=changed_at,
                    removed=True,
                )
            )
        for event in events:
            self._notify(event)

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
            age = max(reading.age(now).total_seconds(), 0.0)
            lines.append(
                f"{device_id}.{point} = {reading.value}{unit} "
                f"[{reading.quality}, {age:.1f}s 前]"
            )
        return "\n".join(lines)
