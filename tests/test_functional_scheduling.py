"""功能补充用例：cron 语义、调度时间解析、任务视图与存储边界。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from switchboard.errors import ScheduleError
from switchboard.models import utcnow
from switchboard.scheduling.cron import CronExpression, parse_cron
from switchboard.scheduling.models import (
    ApprovalStatus,
    ScheduledTask,
    ScheduleKind,
    ScheduleView,
)
from switchboard.scheduling.store import ScheduleStore, next_cron_run, parse_when

SHANGHAI = ZoneInfo("Asia/Shanghai")
BASE = datetime(2026, 1, 1, 7, 0, tzinfo=SHANGHAI)  # 上海 2026-01-01 07:00


def test_cron_day_of_month_or_weekday_semantics() -> None:
    cron = parse_cron("0 0 13 * 1")  # 每月 13 号或每周一
    # 2026-01-12 是周一，下一次应命中 1 月 13 日（周二，日字段命中）
    monday = datetime(2026, 1, 12, 0, 0, tzinfo=SHANGHAI)
    assert cron.next_after(monday, SHANGHAI).astimezone(SHANGHAI) == datetime(
        2026, 1, 13, 0, 0, tzinfo=SHANGHAI
    )
    # 1 月 13 日之后，下一次命中 1 月 19 日（周一）
    jan13 = datetime(2026, 1, 13, 0, 0, tzinfo=SHANGHAI)
    assert cron.next_after(jan13, SHANGHAI).astimezone(SHANGHAI) == datetime(
        2026, 1, 19, 0, 0, tzinfo=SHANGHAI
    )


def test_cron_wildcard_prefixed_day_field_matches_weekday() -> None:
    # 日字段以 `*` 开头（`*/2`）视为通配：由周字段决定
    cron = parse_cron("0 0 */2 * 1")
    sunday = datetime(2026, 1, 11, 12, 0, tzinfo=SHANGHAI)
    assert cron.next_after(sunday, SHANGHAI).astimezone(SHANGHAI) == datetime(
        2026, 1, 12, 0, 0, tzinfo=SHANGHAI
    )  # 1 月 12 日周一（偶数日）


def test_cron_month_filter_and_leap_day_search() -> None:
    cron = parse_cron("0 0 29 2 *")
    start = datetime(2096, 3, 1, 0, 0, tzinfo=SHANGHAI)
    found = cron.next_after(start, SHANGHAI).astimezone(SHANGHAI)
    assert found == datetime(2104, 2, 29, 0, 0, tzinfo=SHANGHAI)

    with pytest.raises(ScheduleError, match="8 年内"):
        parse_cron("0 0 31 4 *").next_after(
            datetime(2026, 1, 1, tzinfo=SHANGHAI), SHANGHAI
        )


def test_cron_matches_local_checks_all_fields() -> None:
    cron = parse_cron("15 8 * * 1-5")
    assert cron.matches_local(datetime(2026, 1, 5, 8, 15, tzinfo=SHANGHAI))  # 周一
    assert not cron.matches_local(datetime(2026, 1, 5, 8, 14, tzinfo=SHANGHAI))
    assert not cron.matches_local(datetime(2026, 1, 5, 9, 15, tzinfo=SHANGHAI))
    assert not cron.matches_local(datetime(2026, 1, 3, 8, 15, tzinfo=SHANGHAI))  # 周六

    sunday = parse_cron("0 0 * * 7")
    assert sunday.matches_local(datetime(2026, 1, 4, 0, 0, tzinfo=SHANGHAI))
    assert not sunday.matches_local(datetime(2026, 1, 5, 0, 0, tzinfo=SHANGHAI))

    leap = parse_cron("0 0 29 2 *")
    assert leap.matches_local(datetime(2024, 2, 29, 0, 0, tzinfo=SHANGHAI))
    assert not leap.matches_local(datetime(2024, 2, 28, 0, 0, tzinfo=SHANGHAI))
    assert not leap.matches_local(datetime(2024, 3, 29, 0, 0, tzinfo=SHANGHAI))


@pytest.mark.parametrize(
    "expr",
    [
        "0 8 * * 8",
        "0 8 * * 5-1",
        "0 8 * 0 *",
        "0 8 32 * *",
        "0 8 * * 1/",
        "0 8 * * 1,,2",
        "** * * * *",
        "0 8 * * * *",
        "0 8 * * 1-",
        "0 8 * * x",
    ],
)
def test_cron_rejects_malformed_edge_fields(expr: str) -> None:
    with pytest.raises(ScheduleError):
        CronExpression(expr)


def test_parse_when_aware_naive_and_invalid_inputs() -> None:
    kind, cron, run_at, nxt = parse_when(
        "2026-01-02T00:00:00+00:00", "Asia/Shanghai", now=BASE
    )
    assert kind is ScheduleKind.ONCE and cron is None
    assert run_at == nxt == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)

    kind, cron, run_at, nxt = parse_when(
        "2026-01-02T08:00:00", "Asia/Shanghai", now=BASE
    )
    assert kind is ScheduleKind.ONCE and cron is None
    assert run_at == nxt == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)

    kind, cron, run_at, nxt = parse_when("0 8 * * *", "Asia/Shanghai", now=BASE)
    assert kind is ScheduleKind.CRON and cron == "0 8 * * *"
    assert run_at is None and nxt == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    for when, tz in (
        ("", "Asia/Shanghai"),
        ("   ", "Asia/Shanghai"),
        ("2026-01-01T00:00:00+08:00", "Asia/Shanghai"),
        ("not-a-time", "Asia/Shanghai"),
        ("0 8 * * *", "Mars/Olympus"),
    ):
        with pytest.raises(ScheduleError):
            parse_when(when, tz, now=BASE)


def test_next_cron_run_returns_utc() -> None:
    nxt = next_cron_run("0 8 * * *", "Asia/Shanghai", BASE)
    assert nxt == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def test_schedule_view_from_task_hides_approval_internals() -> None:
    moment = utcnow()
    task = ScheduledTask(
        id="task-1",
        name="晨间调温",
        action_skill="set_switch",
        action_args={"target": "light", "on": True},
        schedule_kind=ScheduleKind.CRON,
        cron="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="tester",
        created_at=moment,
        updated_at=moment,
        next_run_at=moment,
        approval_status=ApprovalStatus.APPROVED,
        approval_policy_hash="secret-policy-hash",
        approval_estop_generation=7,
        approved_by="alice",
        approved_at=moment,
        approval_reason="内部授权理由",
    )
    view = ScheduleView.from_task(task)
    data = view.model_dump(mode="json")
    assert data["id"] == "task-1"
    assert data["action_args"] == {"target": "light", "on": True}
    assert data["approval_status"] == ApprovalStatus.APPROVED.value
    assert data["approved_by"] == "alice"
    assert "approval_policy_hash" not in data
    assert "approval_estop_generation" not in data
    assert "approval_reason" not in data


def test_schedule_store_invalid_timezone_and_missing_lookups(tmp_path: Path) -> None:
    with pytest.raises(ScheduleError):
        ScheduleStore(tmp_path / "bad.db", timezone="Mars/Olympus")

    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    assert store.get_task("missing") is None
    assert store.cancel_task("missing", actor="tester", now=BASE) is None
    assert store.list_runs("missing") == []
    assert store.get_write_grant("missing") is None
