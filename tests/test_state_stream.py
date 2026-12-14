"""ShadowState 变更监听器与 SSE 广播器的契约。

监听器必须只在值/质量变化时触发；一个订阅端抛异常不能打断状态更新；
广播器的队列有界，慢订阅者丢最旧事件、保留最新状态。
"""

from __future__ import annotations

import asyncio
import math

import pytest

from switchboard.models import PointReading, Quality, utcnow
from switchboard.state.shadow import ChangeEvent, ShadowState
from switchboard.state.stream import ShadowBroadcaster


def reading(
    value: bool = False,
    *,
    quality: Quality = Quality.GOOD,
    point: str = "r1",
) -> PointReading:
    return PointReading(
        device_id="board",
        point=point,
        value=value,
        read_at=utcnow(),
        quality=quality,
    )


def test_listener_fires_on_first_value_and_changes_only() -> None:
    shadow = ShadowState()
    events: list[ChangeEvent] = []
    shadow.add_listener(events.append)

    shadow.update(reading(False))
    shadow.update(reading(False))  # 同值同质量：不通知
    shadow.update(reading(True))
    shadow.update(reading(True, quality=Quality.ERROR))  # 质量变化：通知
    shadow.update(reading(True, quality=Quality.ERROR))  # 再次同值同质量：不通知

    assert [(event.current.value, event.current.quality) for event in events] == [
        (False, Quality.GOOD),
        (True, Quality.GOOD),
        (True, Quality.ERROR),
    ]
    assert events[0].previous is None
    assert events[1].previous is not None and events[1].previous.value is False


def test_nan_readings_do_not_spam_change_events() -> None:
    shadow = ShadowState()
    events: list[ChangeEvent] = []
    shadow.add_listener(events.append)

    shadow.update(reading(math.nan, quality=Quality.ERROR))
    shadow.update(reading(math.nan, quality=Quality.ERROR))

    assert len(events) == 1, "NaN 重复出现不应每次轮询都通知"


def test_listener_exception_does_not_break_other_listeners_or_state() -> None:
    shadow = ShadowState()
    seen: list[ChangeEvent] = []

    def boom(event: ChangeEvent) -> None:
        raise RuntimeError("subscriber failed")

    shadow.add_listener(boom)
    shadow.add_listener(seen.append)

    shadow.update(reading(True))

    assert shadow.get("board", "r1") is not None
    assert len(seen) == 1


def test_remove_listener_stops_notifications() -> None:
    shadow = ShadowState()
    seen: list[ChangeEvent] = []
    listener = seen.append
    shadow.add_listener(listener)
    shadow.remove_listener(listener)

    shadow.update(reading(True))
    assert seen == []

    shadow.remove_listener(listener)  # 重复移除静默返回


async def test_broadcaster_delivers_changes_and_heartbeats() -> None:
    shadow = ShadowState()
    broadcaster = ShadowBroadcaster(shadow, heartbeat_s=0.01)
    stream = broadcaster.stream()
    first = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)

    shadow.update(reading(True))
    event = await asyncio.wait_for(first, timeout=1)
    assert event is not None and event.current.value is True
    assert broadcaster.subscribers == 1

    # 没有事件时按 heartbeat_s 产出 None，端点翻译成 SSE 注释行。
    heartbeat = await asyncio.wait_for(anext(stream), timeout=1)
    assert heartbeat is None

    broadcaster.close()
    assert broadcaster.closed is True
    assert broadcaster.subscribers == 0
    await stream.aclose()


async def test_stream_registers_on_call_not_on_first_iteration() -> None:
    """订阅必须在 `stream()` 调用时完成：端点靠它做到"先订阅再取快照"。"""
    broadcaster = ShadowBroadcaster(ShadowState())
    stream = broadcaster.stream()

    assert broadcaster.subscribers == 1, "注册不能推迟到第一次 anext"

    broadcaster.close()
    await stream.aclose()
    assert broadcaster.subscribers == 0


async def test_close_wakes_a_waiting_stream() -> None:
    """关闭服务时不能等满一个心跳才让 SSE 流退出。"""
    broadcaster = ShadowBroadcaster(ShadowState(), heartbeat_s=60.0)
    stream = broadcaster.stream()
    pending = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)

    broadcaster.close()

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(pending, timeout=1)
    await stream.aclose()


async def test_broadcaster_drops_oldest_for_slow_subscriber() -> None:
    shadow = ShadowState()
    broadcaster = ShadowBroadcaster(shadow, queue_max=1, heartbeat_s=1.0)
    stream = broadcaster.stream()
    first = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)

    shadow.update(reading(False))
    shadow.update(reading(True))

    event = await asyncio.wait_for(first, timeout=1)
    assert event is not None and event.current.value is True, "慢订阅者应拿到最新状态"

    broadcaster.close()
    await stream.aclose()
