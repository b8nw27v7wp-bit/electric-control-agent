"""影子状态变更的订阅与分发。

`ShadowBroadcaster` 把 `ShadowState` 的变更复制到每个订阅者的有界队列里，
供 HTTP SSE 端点消费。设计约束：

- 监听器是同步回调，只做 `put_nowait`，不阻塞状态更新；
- 队列有界。订阅端读得太慢时丢最旧事件，而不是让生产端（读写链路）卡住；
- 心跳由 `stream()` 在空闲超时时产出 `None`，由端点翻译成 SSE 注释行；
- `close()` 移除监听器、唤醒等待中的流并让它们退出，服务关闭时不能留下
  pending task（也不能等满一个心跳）。
- 订阅在 `stream()` 调用时同步注册（保证"先订阅再取快照"无缝），但即使
  调用方从未开始迭代就断开/丢弃，也必须在 `aclose()` 或对象回收时注销，
  不能泄漏队列。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import suppress

from switchboard.state.shadow import ChangeEvent, ShadowState

logger = logging.getLogger(__name__)

_DEFAULT_QUEUE_MAX = 256
_DEFAULT_HEARTBEAT_S = 15.0


class _Subscription(AsyncIterator[ChangeEvent | None]):
    """一次 SSE 订阅：持有队列，并在关闭/回收时从广播器注销。"""

    def __init__(
        self,
        broadcaster: ShadowBroadcaster,
        queue: asyncio.Queue[ChangeEvent | None],
    ) -> None:
        self._broadcaster = broadcaster
        self._queue = queue
        self._unsubscribed = False

    def __aiter__(self) -> _Subscription:
        return self

    async def __anext__(self) -> ChangeEvent | None:
        while not self._broadcaster.closed:
            try:
                event = await asyncio.wait_for(
                    self._queue.get(), timeout=self._broadcaster._heartbeat_s
                )
            except TimeoutError:
                return None
            if self._broadcaster.closed:
                break
            return event
        self._unsubscribe()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self._unsubscribe()

    def _unsubscribe(self) -> None:
        if self._unsubscribed:
            return
        self._unsubscribed = True
        self._broadcaster._unregister(self._queue)

    def __del__(self) -> None:
        with suppress(Exception):
            self._unsubscribe()


class ShadowBroadcaster:
    """把影子状态变更分发给多个 SSE 订阅者。"""

    def __init__(
        self,
        shadow: ShadowState,
        *,
        queue_max: int = _DEFAULT_QUEUE_MAX,
        heartbeat_s: float = _DEFAULT_HEARTBEAT_S,
    ) -> None:
        if queue_max < 1:
            raise ValueError("queue_max 必须为正")
        if heartbeat_s <= 0:
            raise ValueError("heartbeat_s 必须为正")
        self._shadow = shadow
        self._queue_max = queue_max
        self._heartbeat_s = heartbeat_s
        self._queues: set[asyncio.Queue[ChangeEvent | None]] = set()
        self._closed = False
        shadow.add_listener(self._on_change)

    @property
    def subscribers(self) -> int:
        """当前活跃订阅数（调试/测试用）。"""
        return len(self._queues)

    @property
    def closed(self) -> bool:
        return self._closed

    def _on_change(self, event: ChangeEvent) -> None:
        if self._closed:
            return
        for queue in tuple(self._queues):
            self._offer(queue, event)

    @staticmethod
    def _offer(
        queue: asyncio.Queue[ChangeEvent | None], event: ChangeEvent
    ) -> None:
        try:
            queue.put_nowait(event)
            return
        except asyncio.QueueFull:
            pass
        # 慢订阅者：丢最旧的一条，保住最新状态。前端仍可用 /api/state
        # 或下一次 snapshot 补齐，不能让审计/写链路因为页面卡住而阻塞。
        with suppress(asyncio.QueueEmpty):
            queue.get_nowait()
        with suppress(asyncio.QueueFull):
            queue.put_nowait(event)

    def _unregister(self, queue: asyncio.Queue[ChangeEvent | None]) -> None:
        self._queues.discard(queue)

    def stream(self) -> AsyncIterator[ChangeEvent | None]:
        """订阅变更。产出 `ChangeEvent`；空闲时产出 `None` 作为心跳。

        队列在**调用时**注册，而不是第一次 `anext()`：调用方可以在同一段
        同步代码里先订阅、再取快照，两者之间没有 await，事件循环不会插进
        来，因此快照之后不可能漏掉变更（也不会先拿到早于快照的旧事件）。

        调用方断开时应 `aclose()`（或让返回对象被回收）；`__del__`/关闭都会
        同步注销队列，即使迭代器从未开始迭代也不会泄漏订阅。
        """
        queue: asyncio.Queue[ChangeEvent | None] = asyncio.Queue(
            maxsize=self._queue_max
        )
        self._queues.add(queue)
        return _Subscription(self, queue)

    def close(self) -> None:
        """停止分发、移除监听器并唤醒等待中的流。可重复调用。"""
        if self._closed:
            return
        self._closed = True
        self._shadow.remove_listener(self._on_change)
        # 主动唤醒：否则正在等待的流要等一个心跳（默认 15s）才看到 `_closed`，
        # 服务停止时会被一条空闲的 SSE 连接拖住。队列满时只能退回心跳兜底。
        for queue in tuple(self._queues):
            with suppress(asyncio.QueueFull):
                queue.put_nowait(None)
        self._queues.clear()
        logger.debug("影子状态广播器已关闭")
