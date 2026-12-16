"""高优先级审查修复的回归测试：cron DST/闰日、坏计划隔离、授权到期重批。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from switchboard.errors import ScheduleError
from switchboard.scheduling.cron import parse_cron
from switchboard.scheduling.models import ApprovalStatus, RunStatus, ScheduledTask
from switchboard.scheduling.store import ScheduleStore, parse_when

SHANGHAI = ZoneInfo("Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")
BASE = datetime(2026, 1, 1, 7, 0, tzinfo=SHANGHAI)
FAR_FUTURE = datetime(2099, 1, 1, tzinfo=UTC)


def _approve(
    store: ScheduleStore,
    task_id: str,
    *,
    now: datetime,
    policy_hash: str = "h",
    expires: datetime = FAR_FUTURE,
) -> ScheduledTask:
    return store.approve_task(
        task_id,
        approved_by="tester",
        policy_confirm_hash=policy_hash,
        approval_expires_at=expires,
        now=now,
    )


def _create(store: ScheduleStore, *, name: str, when: str, **kwargs: Any) -> ScheduledTask:
    return store.create_task(
        name=name,
        action_skill="apply_weather_setpoint",
        action_args={},
        when=when,
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# 闰日与搜索上限
# --------------------------------------------------------------------------- #


def test_cron_leap_day_is_schedulable_across_leap_and_century_gaps() -> None:
    cron = parse_cron("0 0 29 2 *")
    # 2026 → 2028 闰日
    nxt = cron.next_after(datetime(2026, 3, 1, tzinfo=SHANGHAI), SHANGHAI)
    assert nxt.astimezone(SHANGHAI) == datetime(2028, 2, 29, 0, 0, tzinfo=SHANGHAI)
    # 执行完 2028 年后 → 2032
    nxt = cron.next_after(datetime(2028, 3, 1, tzinfo=SHANGHAI), SHANGHAI)
    assert nxt.astimezone(SHANGHAI) == datetime(2032, 2, 29, 0, 0, tzinfo=SHANGHAI)
    # 跨非闰世纪年 2100：2096-02-29 → 2104-02-29（8 年间隔）
    nxt = cron.next_after(datetime(2096, 3, 1, tzinfo=SHANGHAI), SHANGHAI)
    assert nxt.astimezone(SHANGHAI) == datetime(2104, 2, 29, 0, 0, tzinfo=SHANGHAI)

    kind, expr, run_at, first = parse_when("0 0 29 2 *", "Asia/Shanghai", now=BASE)
    assert kind.value == "cron" and expr == "0 0 29 2 *" and run_at is None
    assert first.astimezone(SHANGHAI) == datetime(2028, 2, 29, 0, 0, tzinfo=SHANGHAI)


def test_cron_impossible_date_raises_schedule_error() -> None:
    with pytest.raises(ScheduleError):
        parse_cron("0 0 30 2 *").next_after(BASE, SHANGHAI)


# --------------------------------------------------------------------------- #
# 夏令时
# --------------------------------------------------------------------------- #


def test_cron_dst_spring_forward_skips_nonexistent_local_time() -> None:
    # 2026-03-08：纽约 02:00 EST 直接跳到 03:00 EDT（07:00Z）。
    missing = parse_cron("30 2 * * *")
    # 当地 00:00 EST（05:00Z）看下一次 02:30：当天不存在，应推迟到次日 02:30 EDT。
    nxt = missing.next_after(datetime(2026, 3, 8, 5, 0, tzinfo=UTC), NEW_YORK)
    assert nxt == datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    assert nxt.astimezone(NEW_YORK).hour == 2 and nxt.astimezone(NEW_YORK).minute == 30

    # 当天 01:59 EST（06:59Z）之后，02:00 不存在，下一次是次日 02:00 EDT。
    midnight = parse_cron("0 2 * * *")
    nxt = midnight.next_after(datetime(2026, 3, 8, 6, 59, tzinfo=UTC), NEW_YORK)
    assert nxt == datetime(2026, 3, 9, 6, 0, tzinfo=UTC)

    # 03:30 EDT 当天存在：01:00 EST（06:00Z）之后就是 07:30Z。
    exists = parse_cron("30 3 * * *")
    nxt = exists.next_after(datetime(2026, 3, 8, 6, 0, tzinfo=UTC), NEW_YORK)
    assert nxt == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)


def test_cron_dst_fall_back_runs_repeated_wall_time_once_and_never_goes_back() -> None:
    # 2026-11-01：纽约 02:00 EDT 回拨到 01:00 EST。
    # 05:00Z = 第一次 01:00（EDT），06:00Z = 第二次 01:00（EST）。
    every_minute = parse_cron("* * * * *")
    moment = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)  # 第二次 01:00（fold=1）
    nxt = every_minute.next_after(moment, NEW_YORK)
    assert nxt > moment
    # 回拨重复时段（fold=1）不再重复触发；下一个是 02:00 EST。
    assert nxt == datetime(2026, 11, 1, 7, 0, tzinfo=UTC)

    one_thirty = parse_cron("30 1 * * *")
    # 回拨前：当天第一次 01:30 EDT = 05:30Z。
    first = one_thirty.next_after(datetime(2026, 11, 1, 4, 0, tzinfo=UTC), NEW_YORK)
    assert first == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    # 第一次已经执行后，不再返回第二次 01:30（06:30Z），而是次日 01:30 EST。
    second = one_thirty.next_after(first, NEW_YORK)
    assert second == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
    assert second > first


# --------------------------------------------------------------------------- #
# 坏 cron / 坏时区不能毒死领取事务
# --------------------------------------------------------------------------- #


def test_claim_due_tasks_isolates_bad_cron_and_bad_timezone(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    bad_cron = _create(store, name="坏 cron", when="0 8 * * *")
    bad_tz = _create(store, name="坏时区", when="1 8 * * *")
    healthy = _create(store, name="正常", when="2 8 * * *")
    for task in (bad_cron, bad_tz, healthy):
        _approve(store, task.id, now=BASE)

    # 直接改库模拟损坏/历史遗留数据：cron 永不匹配、时区不存在。
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE schedules SET cron = ? WHERE id = ?",
            ("0 0 30 2 *", bad_cron.id),
        )
        conn.execute(
            "UPDATE schedules SET timezone = ? WHERE id = ?",
            ("Not/AZone", bad_tz.id),
        )
        conn.commit()

    due = datetime(2026, 1, 1, 0, 2, 10, tzinfo=UTC)  # 上海 08:02:10
    claimed = store.claim_due_tasks(due)
    # 两个坏任务都被跳过并停用，正常任务仍被领取且事务已提交。
    assert [task.id for task, _ in claimed] == [healthy.id]

    after_bad_cron = store.get_task(bad_cron.id)
    assert after_bad_cron is not None
    assert after_bad_cron.enabled is False
    assert after_bad_cron.next_run_at is None
    assert after_bad_cron.last_status == RunStatus.FAILED.value
    assert "停用" in after_bad_cron.last_detail
    runs_cron = store.list_runs(bad_cron.id)
    assert len(runs_cron) == 1 and runs_cron[0].status is RunStatus.FAILED

    after_bad_tz = store.get_task(bad_tz.id)
    assert after_bad_tz is not None and after_bad_tz.enabled is False
    assert after_bad_tz.next_run_at is None
    runs_tz = store.list_runs(bad_tz.id)
    assert len(runs_tz) == 1 and runs_tz[0].status is RunStatus.FAILED

    # 下一次 tick 不再重复抛错，也不会再次领取坏任务。
    assert store.claim_due_tasks(due + timedelta(seconds=5)) == []


# --------------------------------------------------------------------------- #
# 授权到期后重新批准 / 过期标记持久化
# --------------------------------------------------------------------------- #


def test_expired_approval_can_be_reapproved_and_reenables_task(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    task = _create(store, name="月度任务", when="0 8 * * *")
    _approve(
        store,
        task.id,
        now=BASE,
        expires=BASE + timedelta(hours=1),
    )
    # 08:10 上海：08:00 的授权已过期，任务被标记 expired 并停用。
    after_expiry = BASE + timedelta(hours=1, minutes=10)
    assert store.claim_due_tasks(after_expiry) == []
    expired = store.get_task(task.id)
    assert expired is not None
    assert expired.approval_status is ApprovalStatus.EXPIRED
    assert expired.enabled is False
    assert expired.last_status == RunStatus.MISSED.value
    assert store.get_write_grant(task.id) is None

    # 到期不是取消：允许重新批准，且任务重新启用、下次执行重新排期。
    reapproved = _approve(store, task.id, now=after_expiry)
    assert reapproved.approval_status is ApprovalStatus.APPROVED
    assert reapproved.enabled is True
    assert reapproved.next_run_at is not None
    assert reapproved.next_run_at.astimezone(SHANGHAI) == datetime(
        2026, 1, 2, 8, 0, tzinfo=SHANGHAI
    )
    assert store.get_write_grant(task.id) is not None

    claimed = store.claim_due_tasks(datetime(2026, 1, 2, 0, 0, 5, tzinfo=UTC))
    assert [fresh.id for fresh, _ in claimed] == [task.id]


def test_reapprove_task_past_own_expiry_persists_expired_state(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    task = _create(
        store,
        name="会过期的任务",
        when="0 8 * * *",
        expires_at=BASE + timedelta(days=1),
    )
    _approve(store, task.id, now=BASE)

    # 任务自身已过期：抛错，但 expired/停用的标记必须真正提交到库里。
    with pytest.raises(ScheduleError, match="过期"):
        _approve(store, task.id, now=BASE + timedelta(days=2))

    after = store.get_task(task.id)
    assert after is not None
    assert after.approval_status is ApprovalStatus.EXPIRED
    assert after.enabled is False
    assert after.next_run_at is None


def test_revoked_task_still_cannot_be_reapproved(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    task = _create(store, name="已取消", when="0 8 * * *")
    _approve(store, task.id, now=BASE)
    store.cancel_task(task.id, actor="test", now=BASE)
    with pytest.raises(ScheduleError, match="已取消"):
        _approve(store, task.id, now=BASE)
    after = store.get_task(task.id)
    assert after is not None and after.approval_status is ApprovalStatus.REVOKED
