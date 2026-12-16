"""补全 code review 指出的两处调度测试缺口：后台循环生命周期与默认授权 TTL 到期。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from switchboard.errors import ScheduleError
from switchboard.scheduling.runner import SchedulerRunner
from switchboard.scheduling.store import ScheduleStore
from switchboard.settings import SchedulerSettings

BASE = datetime(2026, 1, 1, 7, 0, tzinfo=UTC)


class _CountingStore:
    def __init__(self) -> None:
        self.heartbeats = 0
        self.claims = 0

    def heartbeat(self, _now: datetime) -> None:
        self.heartbeats += 1

    def require_reapproval_for_all(self, **_kwargs: Any) -> None:
        return None

    def claim_due_tasks(self, _now: datetime) -> list[Any]:
        self.claims += 1
        return []


@pytest.mark.asyncio
async def test_runner_start_runs_loop_and_stop_cleans_up_task() -> None:
    store = _CountingStore()
    runner = SchedulerRunner(
        store=store,  # type: ignore[arg-type]
        gateway=SimpleNamespace(halted=False),  # type: ignore[arg-type]
        shadow=SimpleNamespace(),  # type: ignore[arg-type]
        registry=SimpleNamespace(),  # type: ignore[arg-type]
        resolver=SimpleNamespace(),  # type: ignore[arg-type]
        skills=SimpleNamespace(),  # type: ignore[arg-type]
        audit=SimpleNamespace(record_event=lambda *a, **k: True),  # type: ignore[arg-type]
        settings=SchedulerSettings(enabled=True, poll_interval_s=0.2),
    )
    await runner.start()
    await asyncio.sleep(0.45)
    assert store.heartbeats >= 1
    assert store.claims >= 1
    task = runner._task
    assert task is not None
    await runner.stop()
    assert runner._task is None
    assert task.done()
    # 停止后不再继续 tick
    before = store.claims
    await asyncio.sleep(0.3)
    assert store.claims == before


@pytest.mark.asyncio
async def test_default_approval_ttl_expires_task_and_allows_reapproval(tmp_path: Path) -> None:
    store = ScheduleStore(
        tmp_path / "schedules.db",
        timezone="Asia/Shanghai",
        approval_ttl_days=30,
        default_catch_up_grace_s=1800,
    )
    task = store.create_task(
        name="月度任务",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 1 * *",
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
    )
    store.approve_task(
        task.id,
        approved_by="tester",
        policy_confirm_hash="h",
        approval_expires_at=BASE + timedelta(days=store.approval_ttl_days),
        now=BASE,
    )
    # 授权到期后第一次到期时刻被领取：任务应标记 expired 而不是执行。
    after = BASE + timedelta(days=40)
    claimed = store.claim_due_tasks(after)
    assert claimed == []
    expired = store.get_task(task.id)
    assert expired is not None
    assert expired.approval_status.value == "expired"
    assert not expired.enabled
    # 按提示重新批准应恢复启用并重新排期。
    reapproved = store.approve_task(
        task.id,
        approved_by="tester",
        policy_confirm_hash="h",
        approval_expires_at=after + timedelta(days=30),
        now=after,
    )
    assert reapproved.enabled
    assert reapproved.next_run_at is not None
    assert reapproved.next_run_at > after


def test_revoked_task_cannot_be_reapproved(tmp_path: Path) -> None:
    store = ScheduleStore(
        tmp_path / "schedules.db",
        timezone="Asia/Shanghai",
        approval_ttl_days=30,
        default_catch_up_grace_s=1800,
    )
    task = store.create_task(
        name="任务",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
    )
    store.cancel_task(task.id, actor="test", now=BASE)
    with pytest.raises(ScheduleError):
        store.approve_task(
            task.id,
            approved_by="tester",
            policy_confirm_hash="h",
            approval_expires_at=BASE + timedelta(days=1),
            now=BASE,
        )
