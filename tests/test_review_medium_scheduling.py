"""中优先级审查修复回归：调度线程化、异常隔离、多实例归属、校验与 cron 语义。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from switchboard.errors import ScheduleError
from switchboard.scheduling.cron import parse_cron
from switchboard.scheduling.models import RunStatus
from switchboard.scheduling.runner import SchedulerRunner
from switchboard.scheduling.store import ScheduleStore, parse_when
from switchboard.settings import SchedulerSettings

SHANGHAI = ZoneInfo("Asia/Shanghai")
BASE = datetime(2026, 1, 1, 7, 0, tzinfo=SHANGHAI)
FAR_FUTURE = datetime(2099, 1, 1, tzinfo=UTC)


def _create(store: ScheduleStore, *, name: str, when: str, **kwargs: Any):
    return store.create_task(
        name=name,
        action_skill="set_switch",
        action_args={},
        when=when,
        timezone="Asia/Shanghai",
        created_by="test",
        now=kwargs.pop("now", BASE),
        **kwargs,
    )


def _approve(store: ScheduleStore, task_id: str, *, now: datetime = BASE, expires=FAR_FUTURE):
    return store.approve_task(
        task_id,
        approved_by="tester",
        policy_confirm_hash="h",
        approval_expires_at=expires,
        now=now,
    )


def _runner(store: Any, *, audit: Any = None, gateway: Any = None) -> SchedulerRunner:
    return SchedulerRunner(
        store=store,
        gateway=gateway or SimpleNamespace(halted=False),
        shadow=SimpleNamespace(),
        registry=SimpleNamespace(),
        resolver=SimpleNamespace(),
        skills=SimpleNamespace(),
        audit=audit or SimpleNamespace(record_event=lambda *a, **k: True),
        settings=SchedulerSettings(enabled=True, poll_interval_s=5),
    )


# --------------------------------------------------------------------------- #
# 中 9：调度器不阻塞事件循环 / cron 性能
# --------------------------------------------------------------------------- #


async def test_tick_runs_sync_store_io_in_thread_and_does_not_block_loop() -> None:
    class SlowStore:
        def __init__(self) -> None:
            self.heartbeat_calls = 0

        def heartbeat(self, now: datetime | None = None) -> None:
            self.heartbeat_calls += 1

        def claim_due_tasks(self, now: datetime | None = None) -> list[Any]:
            time.sleep(0.2)
            return []

        def require_reapproval_for_all(self, **kwargs: Any) -> int:
            return 0

    store = SlowStore()
    runner = _runner(store)
    ticks = 0

    async def probe() -> None:
        nonlocal ticks
        for _ in range(200):
            await asyncio.sleep(0.005)
            ticks += 1

    started = time.perf_counter()
    probe_task = asyncio.create_task(probe())
    await runner.tick(datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
    elapsed = time.perf_counter() - started
    probe_task.cancel()
    assert elapsed >= 0.18
    # 0.2s 的阻塞 SQLite 调用在线程里执行，事件循环仍能推进探针协程。
    assert ticks >= 5
    assert store.heartbeat_calls == 1


def test_cron_worst_case_search_is_fast() -> None:
    started = time.perf_counter()
    with pytest.raises(ScheduleError):
        parse_cron("0 0 30 2 *").next_after(BASE, SHANGHAI)
    nxt = parse_cron("0 0 29 2 *").next_after(datetime(2096, 3, 1, tzinfo=SHANGHAI), SHANGHAI)
    elapsed = time.perf_counter() - started
    assert nxt.astimezone(SHANGHAI) == datetime(2104, 2, 29, 0, 0, tzinfo=SHANGHAI)
    assert elapsed < 0.2


# --------------------------------------------------------------------------- #
# 中 13：finish_run / 审计异常隔离
# --------------------------------------------------------------------------- #


async def test_runner_isolates_finish_run_and_audit_errors(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "s.db")
    first = _create(store, name="一", when="0 8 * * *")
    second = _create(store, name="二", when="0 8 * * *")
    for task in (first, second):
        _approve(store, task.id)

    calls = {"finish": 0, "audit": 0}

    def broken_finish(*args: Any, **kwargs: Any) -> None:
        calls["finish"] += 1
        raise sqlite3.OperationalError("disk I/O error")

    class BrokenAudit:
        def record_event(self, *args: Any, **kwargs: Any) -> bool:
            calls["audit"] += 1
            raise RuntimeError("audit sink exploded")

    store.finish_run = broken_finish  # type: ignore[method-assign]
    runner = _runner(store, audit=BrokenAudit())
    runs = await runner.tick(datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC))

    # 两个已领取任务都被处理；finish_run/audit 各失败重试但不穿出 tick。
    assert len(runs) == 2
    assert all(run.status is RunStatus.FAILED for run in runs)
    assert calls["finish"] == 6  # 2 个任务 × 3 次重试
    assert calls["audit"] >= 2


async def test_runner_processes_all_claimed_tasks_even_if_one_pipeline_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduleStore(tmp_path / "s.db")
    first = _create(store, name="一", when="0 8 * * *")
    second = _create(store, name="二", when="0 8 * * *")
    for task in (first, second):
        _approve(store, task.id)

    original = SchedulerRunner._execute
    seen: list[str] = []

    async def flaky(self: SchedulerRunner, task: Any, run: Any, moment: datetime) -> Any:
        seen.append(task.id)
        if len(seen) == 1:
            raise RuntimeError("unexpected pipeline failure")
        return await original(self, task, run, moment)

    monkeypatch.setattr(SchedulerRunner, "_execute", flaky)
    runner = _runner(store)
    runs = await runner.tick(datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC))
    assert len(seen) == 2 and len(runs) == 2
    # 失败的那个任务已落库为 failed，未卡在 running。
    assert store.get_task(first.id) is not None
    assert store.get_task(first.id).running_since is None  # type: ignore[union-attr]
    assert store.get_task(second.id).running_since is None  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# 多实例 running 归属与跳过记录
# --------------------------------------------------------------------------- #


def test_recover_does_not_steal_other_live_instance_running_task(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    store_a = ScheduleStore(db)
    task = _create(store_a, name="长任务", when="0 8 * * *")
    _approve(store_a, task.id)
    moment = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)
    store_a.heartbeat(now=moment)
    claimed = store_a.claim_due_tasks(moment)
    assert len(claimed) == 1
    assert claimed[0][0].running_owner == store_a.owner_id

    # 第二个实例启动：同机 PID 存活 + 心跳新鲜 → 不得回收第一个实例的任务。
    store_b = ScheduleStore(db)
    store_b.heartbeat(now=moment + timedelta(seconds=1))
    assert store_b.recover_interrupted_runs(now=moment + timedelta(seconds=5)) == 0
    still = store_b.get_task(task.id)
    assert still is not None and still.running_since is not None

    # 第一个实例心跳过期（视为失联）后，才允许恢复。
    store_a.heartbeat(now=moment - timedelta(seconds=600))
    assert store_b.recover_interrupted_runs(now=moment + timedelta(seconds=5)) == 1
    after = store_b.get_task(task.id)
    assert after is not None and after.running_since is None and after.running_owner is None


def test_claim_while_previous_run_active_writes_skipped_and_advances(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "s.db")
    task = _create(store, name="每分钟", when="* * * * *")
    _approve(store, task.id)
    first_due = datetime(2025, 12, 31, 23, 1, 5, tzinfo=UTC)  # 上海 2026-01-01 07:01
    assert len(store.claim_due_tasks(first_due)) == 1
    # 上一轮仍在运行，下一分钟的计划时刻到了：记录 skipped 并推进到再下一次。
    second_due = datetime(2025, 12, 31, 23, 2, 5, tzinfo=UTC)
    assert store.claim_due_tasks(second_due) == []
    runs = store.list_runs(task.id)
    statuses = [run.status for run in runs]
    assert RunStatus.SKIPPED in statuses
    assert RunStatus.RUNNING in statuses
    assert len(runs) == 2
    after = store.get_task(task.id)
    assert after is not None and after.next_run_at is not None
    assert after.next_run_at > second_due


# --------------------------------------------------------------------------- #
# 低优先级：校验、限制、损坏数据、naive now、cron */1
# --------------------------------------------------------------------------- #


def test_create_task_negative_grace_raises_schedule_error(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "s.db")
    with pytest.raises(ScheduleError, match="catch_up_grace_s"):
        _create(store, name="负宽限", when="0 8 * * *", catch_up_grace_s=-1)


def test_corrupt_timestamp_raises_schedule_error(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "s.db")
    task = _create(store, name="坏时间", when="0 8 * * *")
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE schedules SET next_run_at = 'not-a-date' WHERE id = ?", (task.id,)
        )
        conn.commit()
    with pytest.raises(ScheduleError, match="时间无法解析"):
        store.get_task(task.id)
    with pytest.raises(ScheduleError, match="时间无法解析"):
        store.list_tasks()


def test_list_tasks_clamps_limit(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "s.db")
    for index in range(3):
        _create(store, name=f"任务{index}", when="0 8 * * *")
    assert store.list_tasks(limit=-1) == []
    assert store.list_tasks(limit=0) == []
    assert len(store.list_tasks(limit=2)) == 2
    assert len(store.list_tasks(limit=9999)) == 3


def test_parse_when_naive_now_is_treated_as_utc() -> None:
    naive_now = datetime(2026, 1, 1, 0, 0)  # 视为 UTC 00:00 = 上海 08:00
    _, _, _, nxt = parse_when("0 8 * * *", "Asia/Shanghai", now=naive_now)
    assert nxt.astimezone(SHANGHAI) == datetime(2026, 1, 2, 8, 0, tzinfo=SHANGHAI)


def test_cron_step_one_star_is_wildcard_for_day_or_weekday() -> None:
    # 2026-01-04 是周日；`*/1` 视为通配日，因此只在周一（1 月 5 日）08:00 执行。
    sunday = datetime(2026, 1, 4, 7, 0, tzinfo=SHANGHAI)
    nxt = parse_cron("0 8 */1 * 1").next_after(sunday, SHANGHAI)
    assert nxt.astimezone(SHANGHAI) == datetime(2026, 1, 5, 8, 0, tzinfo=SHANGHAI)

    # 周字段 `*/1` 也是通配：只剩日字段 15 日生效。
    jan1 = datetime(2026, 1, 1, 0, 0, tzinfo=SHANGHAI)
    nxt = parse_cron("0 8 15 * */1").next_after(jan1, SHANGHAI)
    assert nxt.astimezone(SHANGHAI) == datetime(2026, 1, 15, 8, 0, tzinfo=SHANGHAI)
