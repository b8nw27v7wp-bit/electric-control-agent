"""影子状态的后台刷新。

为什么需要它：互锁是 fail-closed 的，读不到条件点就按“条件成立”处理；
Web 状态区如果只在操作后更新，空闲时看到的是旧值。后台按固定周期刷新，
让「当前状态」在页面上和策略判定里都保持可信。

设计约束：
- 复用 `gateway.read()`，因此读失败仍然走 `quality=error` 的同一条语义，
  不引入第二套错误处理。
- 与前台写共用 transport 的锁，不额外排队；一次 tick 串行读，避免把总线打满。
- `stop()` 必须能幂等调用，并且不留下 pending task。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from contextlib import suppress
from typing import TYPE_CHECKING

from switchboard.errors import (
    ProtocolError,
    TransportTimeout,
    TransportUnavailable,
)
from switchboard.models import Quality

if TYPE_CHECKING:
    from switchboard.gateway import CommandGateway

PointKey = tuple[str, str]

#: 单台设备持续读失败时的最大退避（秒）。掉线的设备不应该拖慢每个 tick。
_BACKOFF_MAX_S = 60.0

logger = logging.getLogger(__name__)


class StatePoller:
    """按固定周期刷新一组点。"""

    def __init__(
        self,
        gateway: CommandGateway,
        points: Iterable[PointKey],
        *,
        interval_s: float = 1.0,
        max_consecutive_errors: int = 3,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s 必须为正")
        self._gateway = gateway
        # 去重但保持顺序：先出现的点先刷新
        self._points: tuple[PointKey, ...] = tuple(dict.fromkeys(points))
        self._interval = interval_s
        self._max_errors = max_consecutive_errors
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._paused = False
        self._consecutive_error_ticks = 0
        #: 设备级（链路）退避：连续失败周期数与下次允许重试的时刻。
        self._failures: dict[str, int] = {}
        self._next_attempt: dict[str, float] = {}
        #: 点级（确定性协议错误）退避：一个地址配错不应该拖累整台设备。
        self._point_failures: dict[PointKey, int] = {}
        self._point_next: dict[PointKey, float] = {}
        self._clock = clock or (lambda: asyncio.get_running_loop().time())
        self.ticks = 0

    # -- 元信息 ------------------------------------------------------------ #

    @property
    def points(self) -> tuple[PointKey, ...]:
        return self._points

    @property
    def interval_s(self) -> float:
        return self._interval

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def consecutive_error_ticks(self) -> int:
        return self._consecutive_error_ticks

    def pause(self) -> None:
        """暂停下一轮刷新。急停在写之前调用，避免轮询抢总线。

        已经发出的一帧无法取消，所以急停最多等一个在途读；这不是排队。
        """
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    # -- 生命周期 ---------------------------------------------------------- #

    async def start(self) -> None:
        """启动后台刷新。已运行或没有点时幂等返回。"""
        if self.running or not self._points:
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="switchboard-state-poller")

    async def stop(self) -> None:
        """停止并等待 task 退出。可重复调用。"""
        self._stopping.set()
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    # -- 刷新 -------------------------------------------------------------- #

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单轮异常不能打死后台刷新
                logger.exception("状态刷新周期异常，保留轮询继续运行")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self._interval)

    def _backoff(self, streak: int) -> float:
        exponent = streak - self._max_errors + 1
        if exponent <= 0:
            return self._interval
        # 先封顶再取幂：连续失败上千次后 2**exponent 会大到 float() 溢出，
        # 在 _tick 里抛 OverflowError 打断退避记账。上限远大于 60s 封顶所需。
        if exponent >= 32:
            return _BACKOFF_MAX_S
        return min(self._interval * float(1 << exponent), _BACKOFF_MAX_S)

    async def _tick(self) -> None:
        if self._paused:
            return
        self.ticks += 1
        errored = 0
        last_error: Exception | None = None
        device_errors: dict[str, int] = {}
        point_errors: dict[PointKey, int] = {}
        device_seen: dict[str, int] = {}
        point_seen: dict[PointKey, bool] = {}
        #: 本轮已出现链路级错误的设备：后续点跳过，不再逐个等超时。
        failed_devices: set[str] = set()

        for device_id, point in self._points:
            if self._paused:
                return
            key = (device_id, point)
            if device_id in failed_devices:
                continue
            now = float(self._clock())
            if self._next_attempt.get(device_id, 0.0) > now:
                continue
            if self._point_next.get(key, 0.0) > now:
                continue
            device_seen[device_id] = device_seen.get(device_id, 0) + 1
            point_seen[key] = False
            try:
                reading = await self._gateway.read(device_id, point)
            except ProtocolError as exc:
                # 确定性的点级错误（例如地址写错）：只退避这个点，
                # 不要让整台设备的其它点一起变 stale。
                errored += 1
                last_error = exc
                point_errors[key] = point_errors.get(key, 0) + 1
                continue
            except (TransportUnavailable, TransportTimeout) as exc:
                # 链路级故障（掉线/超时）才触发整台设备退避。
                errored += 1
                last_error = exc
                device_errors[device_id] = device_errors.get(device_id, 0) + 1
                failed_devices.add(device_id)
                continue
            except Exception as exc:  # noqa: BLE001 - 单点配置错误不能打死轮询
                # 非链路异常（配置/解码/未知异常）只隔离该点，
                # 不能连带同设备健康点一起被退避跳过。
                errored += 1
                last_error = exc
                point_errors[key] = point_errors.get(key, 0) + 1
                continue
            if reading.quality is Quality.ERROR:
                errored += 1
                if reading.error in {
                    TransportUnavailable.__name__,
                    TransportTimeout.__name__,
                }:
                    device_errors[device_id] = device_errors.get(device_id, 0) + 1
                    failed_devices.add(device_id)
                else:
                    point_errors[key] = point_errors.get(key, 0) + 1
                continue
            point_seen[key] = True

        # 退避截止时间用**本周期结束时**的时钟计算：如果按周期开始时的
        # 快照算，慢读/超时可能已经把整个退避窗口消耗掉，设备下一轮又立刻重试。
        finished_at = float(self._clock())

        # 设备级退避：连续失败的设备从第 max_consecutive_errors 个周期起
        # 指数拉长重试间隔，避免掉线设备把每个 tick 都拖到超时。
        for device_id in device_seen:
            if device_errors.get(device_id, 0):
                streak = self._failures.get(device_id, 0) + 1
                self._failures[device_id] = streak
                if streak >= self._max_errors:
                    self._next_attempt[device_id] = finished_at + self._backoff(streak)
            else:
                self._failures.pop(device_id, None)
                self._next_attempt.pop(device_id, None)

        for key, succeeded in point_seen.items():
            if point_errors.get(key, 0):
                streak = self._point_failures.get(key, 0) + 1
                self._point_failures[key] = streak
                if streak >= self._max_errors:
                    self._point_next[key] = finished_at + self._backoff(streak)
            elif succeeded:
                self._point_failures.pop(key, None)
                self._point_next.pop(key, None)

        if not device_seen:
            # 整轮都在退避：这一轮没有拿到新证据，不能把「连续失败」计数清零
            return

        if errored:
            self._consecutive_error_ticks += 1
            if self._consecutive_error_ticks == self._max_errors:
                logger.warning(
                    "状态刷新连续 %s 个周期有 %s 个点不可用%s",
                    self._consecutive_error_ticks,
                    errored,
                    f"：{last_error}" if last_error else "",
                )
        else:
            self._consecutive_error_ticks = 0
