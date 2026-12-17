"""低优先级留存/时间戳审查项回归：调度运行/历史事件清理与任务实际时刻。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import BaseModel

from switchboard.history import HistoryStore
from switchboard.models import SkillResult
from switchboard.scheduling.models import (
    RunStatus,
    ScheduledTask,
    ScheduleKind,
    ScheduleRun,
)
from switchboard.scheduling.runner import SchedulerRunner
from switchboard.scheduling.store import ScheduleStore
from switchboard.settings import SchedulerSettings
from switchboard.skills.registry import SkillRegistry

SHANGHAI_BASE = datetime(2026, 1, 1, 7, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
DUE = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)  # 北京时间 08:00:30
FAR_FUTURE = datetime(2099, 1, 1, tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _insert_run(
    store: ScheduleStore,
    *,
    run_id: str,
    task_id: str,
    started_at: datetime,
    status: RunStatus = RunStatus.SUCCEEDED,
) -> None:
    finished = None if status is RunStatus.RUNNING else started_at
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO schedule_runs"
            " (id, task_id, scheduled_for, started_at, finished_at, status, detail, result)"
            " VALUES (?, ?, ?, ?, ?, ?, '', '{}')",
            (
                run_id,
                task_id,
                _iso(started_at),
                _iso(started_at),
                _iso(finished) if finished is not None else None,
                status.value,
            ),
        )
        conn.commit()


def _create_approved(store: ScheduleStore) -> ScheduledTask:
    task = store.create_task(
        name="每日任务",
        action_skill="set_switch",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="test",
        now=SHANGHAI_BASE,
    )
    store.approve_task(
        task.id,
        approved_by="tester",
        policy_confirm_hash="h",
        approval_expires_at=FAR_FUTURE,
        now=SHANGHAI_BASE,
    )
    return task


# --------------------------------------------------------------------------- #
# ScheduleStore：schedule_runs 留存清理
# --------------------------------------------------------------------------- #


def test_schedule_store_prune_runs_keeps_recent_per_task_and_running(
    tmp_path: Path,
) -> None:
    store = ScheduleStore(
        tmp_path / "schedules.db",
        runs_keep_per_task=2,
        runs_retention_days=30,
    )
    now = datetime(2026, 6, 1, tzinfo=UTC)
    for task_id, count in (("t1", 5), ("t2", 3), ("t3", 2)):
        for index in range(count):
            _insert_run(
                store,
                run_id=f"{task_id}-{index}",
                task_id=task_id,
                started_at=now - timedelta(days=index + 1),
            )
    # 远早于保留期的 running 行仍不能删除。
    _insert_run(
        store,
        run_id="t1-running-old",
        task_id="t1",
        started_at=now - timedelta(days=400),
        status=RunStatus.RUNNING,
    )

    deleted = store.prune_runs(now=now)

    assert deleted == 4  # t1 删 3 条、t2 删 1 条、t3 不删
    with sqlite3.connect(store.path) as conn:
        rows = conn.execute(
            "SELECT id, status, started_at FROM schedule_runs ORDER BY id"
        ).fetchall()
    by_id = {row[0]: (row[1], row[2]) for row in rows}
    assert "t1-running-old" in by_id
    assert by_id["t1-running-old"][0] == RunStatus.RUNNING.value
    # 每个任务保留 started_at 最新的两条已完成记录。
    assert {key for key in by_id if key.startswith("t1-") and key != "t1-running-old"} == {
        "t1-0",
        "t1-1",
    }
    assert {key for key in by_id if key.startswith("t2-")} == {"t2-0", "t2-1"}
    assert {key for key in by_id if key.startswith("t3-")} == {"t3-0", "t3-1"}


def test_schedule_store_prune_runs_enforces_age_regardless_of_keep(
    tmp_path: Path,
) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    now = datetime(2026, 6, 1, tzinfo=UTC)
    _insert_run(
        store,
        run_id="ancient",
        task_id="t1",
        started_at=now - timedelta(days=100),
    )
    _insert_run(
        store,
        run_id="recent",
        task_id="t1",
        started_at=now - timedelta(days=1),
    )

    assert store.prune_runs(keep_per_task=10, retention_days=30, now=now) == 1
    remaining = store.list_runs("t1")
    assert [run.id for run in remaining] == ["recent"]


def test_schedule_store_claim_periodically_prunes_old_runs(tmp_path: Path) -> None:
    store = ScheduleStore(
        tmp_path / "schedules.db",
        runs_keep_per_task=2,
        runs_retention_days=3650,
    )
    task = _create_approved(store)
    for index in range(4):
        _insert_run(
            store,
            run_id=f"old-{index}",
            task_id=task.id,
            started_at=DUE - timedelta(minutes=index + 5),
        )
    _insert_run(
        store,
        run_id="old-running",
        task_id=task.id,
        started_at=DUE - timedelta(days=1),
        status=RunStatus.RUNNING,
    )

    claimed = store.claim_due_tasks(DUE)
    assert len(claimed) == 1
    with sqlite3.connect(store.path) as conn:
        finished = conn.execute(
            "SELECT id FROM schedule_runs WHERE task_id = ? AND status <> ?"
            " ORDER BY started_at DESC",
            (task.id, RunStatus.RUNNING.value),
        ).fetchall()
        running = conn.execute(
            "SELECT id FROM schedule_runs WHERE task_id = ? AND status = ?",
            (task.id, RunStatus.RUNNING.value),
        ).fetchall()
    assert [row[0] for row in finished] == ["old-0", "old-1"]
    assert {row[0] for row in running} == {"old-running", claimed[0][1].id}

    # 一小时内的下一次领取不再重复清理；超过间隔后会再次清理。
    _insert_run(
        store,
        run_id="late-extra",
        task_id=task.id,
        started_at=DUE - timedelta(minutes=30),
    )
    assert store.claim_due_tasks(DUE + timedelta(minutes=1)) == []
    with sqlite3.connect(store.path) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM schedule_runs WHERE id = 'late-extra'"
            ).fetchone()[0]
            == 1
        )
    assert store.claim_due_tasks(DUE + timedelta(hours=2)) == []
    with sqlite3.connect(store.path) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM schedule_runs WHERE id = 'late-extra'"
            ).fetchone()[0]
            == 0
        )


def test_schedule_store_prune_failure_does_not_block_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    task = _create_approved(store)

    def broken_prune(**kwargs: Any) -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "prune_runs", broken_prune)
    claimed = store.claim_due_tasks(DUE)

    assert len(claimed) == 1
    assert claimed[0][0].id == task.id


def test_finish_run_updates_actual_started_at(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    task = _create_approved(store)
    _, run = store.claim_due_tasks(DUE)[0]
    assert run.started_at == DUE

    store.finish_run(
        run.id,
        task.id,
        status=RunStatus.SUCCEEDED,
        detail="ok",
        now=DUE + timedelta(seconds=5),
        started_at=DUE + timedelta(seconds=2),
    )
    stored = store.list_runs(task.id)
    assert len(stored) == 1
    assert stored[0].started_at == DUE + timedelta(seconds=2)
    assert stored[0].finished_at == DUE + timedelta(seconds=5)


# --------------------------------------------------------------------------- #
# HistoryDatabase / HistoryStore：history_events 留存清理
# --------------------------------------------------------------------------- #


def test_history_log_event_prunes_to_keep_limit(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path, events_keep=3)
    for index in range(6):
        store.log_change(
            actor="test",
            action="touch",
            target=f"s{index}",
            detail="d",
        )
    with store.db.connect() as conn:
        targets = [
            row["target"]
            for row in conn.execute(
                "SELECT target FROM history_events ORDER BY ts, id"
            ).fetchall()
        ]
    assert targets == ["s3", "s4", "s5"]


def test_history_events_prune_by_age_at_startup_and_explicit(tmp_path: Path) -> None:
    root = tmp_path / "history"
    store = HistoryStore(root)
    now = datetime(2026, 6, 1, tzinfo=UTC)
    with store.db.connect() as conn:
        conn.execute(
            "INSERT INTO history_events (ts, actor, action, target, detail)"
            " VALUES (?, 'test', 'old', 's0', '')",
            (_iso(now - timedelta(days=100)),),
        )
    # 显式清理：超期事件被删除，返回删除条数。
    deleted = store.db.prune_events(retention_days=30, now=now)
    assert deleted == 1
    with store.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM history_events").fetchone()[0] == 0

    # 启动清理：重新构造时清理超期事件，但保留近期事件。
    real_now = datetime.now(UTC)
    with store.db.connect() as conn:
        conn.execute(
            "INSERT INTO history_events (ts, actor, action, target, detail)"
            " VALUES (?, 'test', 'old2', 's1', '')",
            (_iso(real_now - timedelta(days=100)),),
        )
        conn.execute(
            "INSERT INTO history_events (ts, actor, action, target, detail)"
            " VALUES (?, 'test', 'fresh', 's2', '')",
            (_iso(real_now - timedelta(days=1)),),
        )
    HistoryStore(root, events_retention_days=30)
    with store.db.connect() as conn:
        actions = [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM history_events ORDER BY id"
            ).fetchall()
        ]
    assert actions == ["fresh"]


def test_history_event_prune_failure_does_not_lose_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = HistoryStore(tmp_path, events_keep=2)

    def broken_prune(*args: Any, **kwargs: Any) -> int:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(store.db, "_prune_events_in_tx", broken_prune)
    store.log_change(actor="test", action="rename_session", target="s1", detail="x")

    with store.db.connect() as conn:
        rows = conn.execute(
            "SELECT action, target FROM history_events ORDER BY id"
        ).fetchall()
    assert [(row["action"], row["target"]) for row in rows] == [
        ("rename_session", "s1")
    ]


# --------------------------------------------------------------------------- #
# SchedulerRunner：每个任务使用各自真实开始/结束时刻
# --------------------------------------------------------------------------- #


class _Args(BaseModel):
    pass


class _ClockAdvancingSkill:
    name = "set_switch"
    args_model = _Args

    def __init__(self, clock: dict[str, datetime], delta: timedelta) -> None:
        self.clock = clock
        self.delta = delta
        self.runs = 0

    async def run(self, args: Any, ctx: Any) -> SkillResult:
        self.runs += 1
        self.clock["now"] = self.clock["now"] + self.delta
        return SkillResult.success("ok")


class _FakeStore:
    def __init__(self, claimed: list[tuple[ScheduledTask, ScheduleRun]]) -> None:
        self.claimed = claimed
        self.heartbeats: list[datetime] = []
        self.claims: list[datetime] = []
        self.finished: list[dict[str, Any]] = []

    def heartbeat(self, now: datetime | None = None) -> None:
        if now is not None:
            self.heartbeats.append(now)

    def claim_due_tasks(
        self, now: datetime | None = None, *, limit: int = 20
    ) -> list[tuple[ScheduledTask, ScheduleRun]]:
        if now is not None:
            self.claims.append(now)
        return list(self.claimed)

    def finish_run(
        self,
        run_id: str,
        task_id: str,
        *,
        status: RunStatus,
        detail: str,
        result: dict[str, Any] | None = None,
        now: datetime | None = None,
        started_at: datetime | None = None,
    ) -> None:
        self.finished.append(
            {
                "run_id": run_id,
                "task_id": task_id,
                "status": status,
                "now": now,
                "started_at": started_at,
            }
        )

    def require_reapproval_for_all(self, **kwargs: Any) -> int:
        return 0


def _task(task_id: str) -> ScheduledTask:
    return ScheduledTask(
        id=task_id,
        name=task_id,
        action_skill="set_switch",
        action_args={},
        schedule_kind=ScheduleKind.CRON,
        cron="* * * * *",
        timezone="Asia/Shanghai",
        created_by="test",
        created_at=DUE,
        updated_at=DUE,
    )


def _run(run_id: str, task_id: str) -> ScheduleRun:
    return ScheduleRun(
        id=run_id,
        task_id=task_id,
        scheduled_for=DUE - timedelta(minutes=1),
        started_at=DUE,
        status=RunStatus.RUNNING,
    )


async def test_runner_uses_per_task_real_timestamps_while_claiming_at_tick() -> None:
    clock = {"now": DUE + timedelta(seconds=2)}
    skill = _ClockAdvancingSkill(clock, timedelta(seconds=5))
    first_task = _task("task-1")
    second_task = _task("task-2")
    store = _FakeStore(
        [
            (first_task, _run("run-1", first_task.id)),
            (second_task, _run("run-2", second_task.id)),
        ]
    )
    runner = SchedulerRunner(
        store=store,  # type: ignore[arg-type]
        gateway=SimpleNamespace(halted=False),  # type: ignore[arg-type]
        shadow=SimpleNamespace(),  # type: ignore[arg-type]
        registry=SimpleNamespace(),  # type: ignore[arg-type]
        resolver=SimpleNamespace(),  # type: ignore[arg-type]
        skills=SkillRegistry([skill]),  # type: ignore[arg-type]
        audit=SimpleNamespace(record_event=lambda *a, **k: True),  # type: ignore[arg-type]
        settings=SchedulerSettings(enabled=True, poll_interval_s=5),
        now=lambda: clock["now"],
    )

    runs = await runner.tick(DUE)

    assert store.claims == [DUE]
    assert store.heartbeats == [DUE]
    assert [run.status for run in runs] == [RunStatus.SUCCEEDED, RunStatus.SUCCEEDED]
    # 到期判定用 DUE；实际开始/结束时刻来自假时钟并随任务推进。
    assert runs[0].started_at == DUE + timedelta(seconds=2)
    assert runs[0].finished_at == DUE + timedelta(seconds=7)
    assert runs[1].started_at == DUE + timedelta(seconds=7)
    assert runs[1].finished_at == DUE + timedelta(seconds=12)
    assert runs[0].started_at != DUE and runs[1].started_at != DUE
    assert [(item["run_id"], item["started_at"], item["now"]) for item in store.finished] == [
        ("run-1", DUE + timedelta(seconds=2), DUE + timedelta(seconds=7)),
        ("run-2", DUE + timedelta(seconds=7), DUE + timedelta(seconds=12)),
    ]
