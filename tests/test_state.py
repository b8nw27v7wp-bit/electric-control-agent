"""影子状态与后台刷新（harness-plan M1.3 / M1.5）。

覆盖的三件事：陈旧判定不会误伤 error 读数、poller 生命周期干净、
读失败之后互锁仍然 fail-closed。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from support import command, interlock_config, make_rig

from switchboard.models import PointReading, Quality, ReceiptStatus, utcnow
from switchboard.state.poller import StatePoller
from switchboard.state.shadow import ShadowState

# --------------------------------------------------------------------------- #
# 陈旧判定
# --------------------------------------------------------------------------- #


def reading(value: object = True, *, age_s: float = 0.0, quality=Quality.GOOD) -> PointReading:
    return PointReading(
        device_id="board",
        point="r1",
        value=value,
        read_at=utcnow() - timedelta(seconds=age_s),
        quality=quality,
    )


def test_aged_marks_stale_past_threshold() -> None:
    shadow = ShadowState()
    shadow.update(reading(age_s=10))

    aged = shadow.aged("board", "r1", timedelta(seconds=2))

    assert aged is not None
    assert aged.quality is Quality.STALE


def test_aged_keeps_fresh_reading_good() -> None:
    shadow = ShadowState()
    shadow.update(reading(age_s=0.1))

    aged = shadow.aged("board", "r1", timedelta(seconds=2))

    assert aged is not None
    assert aged.quality is Quality.GOOD


def test_aged_never_downgrades_error_to_stale() -> None:
    """error 是比 stale 更强的不可信，不能被陈旧判定覆盖掉。"""
    shadow = ShadowState()
    shadow.update(reading(age_s=60, quality=Quality.ERROR))

    aged = shadow.aged("board", "r1", timedelta(seconds=2))

    assert aged is not None
    assert aged.quality is Quality.ERROR


def test_aged_returns_none_for_unknown_point() -> None:
    assert ShadowState().aged("board", "r9", timedelta(seconds=2)) is None


def test_snapshot_defaults_to_five_seconds() -> None:
    shadow = ShadowState()
    shadow.update(reading(age_s=0))
    shadow.update(reading(age_s=30).model_copy(update={"point": "r2"}))

    snapshot = shadow.snapshot()

    assert snapshot[("board", "r1")].quality is Quality.GOOD
    assert snapshot[("board", "r2")].quality is Quality.STALE


def test_forget_clears_one_device_only() -> None:
    shadow = ShadowState()
    shadow.update(reading())
    shadow.update(
        PointReading(device_id="meter", point="voltage", value=220.0)
    )

    shadow.forget("board")

    assert shadow.get("board", "r1") is None
    assert shadow.get("meter", "voltage") is not None


def test_capacity_evicts_oldest_key() -> None:
    shadow = ShadowState(capacity=2)
    for point in ("r1", "r2", "r3"):
        shadow.update(
            PointReading(device_id="board", point=point, value=True)
        )

    assert len(shadow) == 2
    assert ("board", "r1") not in list(shadow)


# --------------------------------------------------------------------------- #
# 后台刷新
# --------------------------------------------------------------------------- #


async def test_poller_refreshes_points_and_stops_cleanly() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    poller = StatePoller(gateway, [("board", "r1"), ("board", "r2")], interval_s=0.01)

    await poller.start()
    await asyncio.sleep(0.06)
    assert poller.running
    await poller.stop()

    assert poller.ticks >= 1
    assert not poller.running
    assert gateway.shadow.get("board", "r1") is not None
    assert gateway.shadow.get("board", "gate") is None, "未订阅的点不该被读"
    assert not [
        t for t in asyncio.all_tasks() if t.get_name() == "switchboard-state-poller"
    ], "stop() 之后不该留下后台 task"


async def test_poller_stop_and_start_are_idempotent() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    poller = StatePoller(gateway, [("board", "r1")], interval_s=0.01)

    await poller.start()
    task = poller._task
    await poller.start()
    assert poller._task is task, "重复 start 不该起第二个 task"

    await poller.stop()
    await poller.stop()
    assert not poller.running


async def test_poller_pause_suspends_ticks() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    poller = StatePoller(gateway, [("board", "r1")], interval_s=0.01)
    poller.pause()

    await poller.start()
    await asyncio.sleep(0.04)
    await poller.stop()

    assert poller.ticks == 0
    poller.resume()
    assert poller.ticks == 0, "resume 只解除暂停，不补跑"


async def test_poller_survives_read_failures() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    factory.created[0].exception_code = 5  # 从站返回异常响应
    poller = StatePoller(gateway, [("board", "r1")], interval_s=0.01)

    await poller.start()
    await asyncio.sleep(0.06)
    running = poller.running
    await poller.stop()

    assert running, "读失败不能打死轮询"
    assert poller.consecutive_error_ticks >= 1
    cached = gateway.shadow.get("board", "r1")
    assert cached is not None and cached.quality is Quality.ERROR


async def test_interlock_still_denies_after_poller_read_failure() -> None:
    """M1.5：状态变 error 之后互锁必须继续拦，而不是因为'读不到'就放行。"""
    gateway, registry, factory = make_rig(interlock_config())
    await registry.connect_all()
    poller = StatePoller(gateway, [("board", "gate")], interval_s=0.01)

    await poller.start()
    await asyncio.sleep(0.04)
    await poller.stop()

    blocked = await gateway.write(command("r1", True))
    assert blocked.status is ReceiptStatus.REJECTED
    assert blocked.decision is not None and blocked.decision.rule_id == "IL-gate"

    # 总闸读数从 good 变成 error：互锁仍然成立（fail-closed）
    factory.created[0].exception_code = 5
    await poller.start()
    await asyncio.sleep(0.04)
    await poller.stop()

    still_blocked = await gateway.write(command("r1", True))
    assert still_blocked.status is ReceiptStatus.REJECTED
    assert still_blocked.decision is not None
    assert still_blocked.decision.rule_id == "IL-gate"
