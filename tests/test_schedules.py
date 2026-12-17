"""定时任务、无人值守授权、天气调温端到端（离线、假时钟）。"""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from fastapi.testclient import TestClient

from switchboard.agent.llm import LLMTurn, ToolCall
from switchboard.agent.session import AgentSession
from switchboard.cli import main as cli_main
from switchboard.config import build_runtime
from switchboard.devices.resolver import DeviceResolver, SignalConfig
from switchboard.errors import ScheduleError
from switchboard.models import ReceiptStatus, RiskLevel, utcnow
from switchboard.policy.engine import PolicyConfig
from switchboard.scheduling.cron import CronExpression, parse_cron
from switchboard.scheduling.models import ApprovalStatus, RunStatus, ScheduleKind
from switchboard.scheduling.runner import SchedulerRunner
from switchboard.scheduling.store import ScheduleStore, parse_when
from switchboard.server import create_app
from switchboard.settings import SchedulerSettings
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.schedule import (
    CancelScheduleArgs,
    CancelScheduleSkill,
    CreateScheduleArgs,
    CreateScheduleSkill,
    ListSchedulesArgs,
    ListSchedulesSkill,
)
from switchboard.skills.builtin.switch import SetSwitchSkill
from switchboard.skills.builtin.temperature import (
    ApplyWeatherSetpointSkill,
    GetWeatherSkill,
    SetTemperatureSkill,
)
from switchboard.skills.registry import SkillRegistry
from switchboard.transport.mock import MockTransportFactory
from switchboard.weather.config import (
    WeatherConfig,
    WeatherProviderKind,
    load_weather_config,
)
from switchboard.weather.service import MockWeatherProvider, WeatherService
from tests.support import (
    StaticLLM,
    command,
    fake_llm_config,
    make_resolver,
    make_rig,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SHANGHAI = ZoneInfo("Asia/Shanghai")
BASE = datetime(2026, 1, 1, 7, 0, tzinfo=SHANGHAI)  # 北京时间 07:00
FAR_FUTURE = datetime(2099, 1, 1, tzinfo=UTC)

TEMP_PROFILE = {
    "id": "board",
    "transport": {"kind": "mock", "initial": {"temp": 24.0}},
    "points": {
        "temp": {
            "kind": "holding_register",
            "address": 10,
            "dtype": "uint16",
            "scale": 0.1,
            "unit": "°C",
            "label": "送风温度设定",
            "writable": True,
            "min_value": 18,
            "max_value": 28,
            "min_interval": "100ms",
        }
    },
}

TEMP_SIGNALS = {
    "signals": {
        "supply_temp_setpoint": {
            "device": "board",
            "point": "temp",
            "label": "送风温度设定",
        }
    }
}


def _approve(
    store: ScheduleStore,
    task_id: str,
    *,
    now: datetime,
    policy_hash: str,
    expires: datetime = FAR_FUTURE,
):
    return store.approve_task(
        task_id,
        approved_by="tester",
        policy_confirm_hash=policy_hash,
        approval_expires_at=expires,
        now=now,
    )


def _require_confirm_policy(extra_rules: list[dict[str, Any]] | None = None) -> PolicyConfig:
    return PolicyConfig.model_validate(
        {
            "confirm_threshold": "high",
            "rules": [
                {
                    "id": "CF-all",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1", "r2", "dim"],
                    "risk_at_least": "low",
                    "reason": "测试确认",
                },
                *(extra_rules or []),
            ],
        }
    )


def _temp_weather_service(clock: dict[str, datetime]) -> WeatherService:
    base = load_weather_config("config/weather.yaml")
    assert base is not None
    config: WeatherConfig = base.model_copy(
        update={
            "provider": base.provider.model_copy(
                update={"kind": WeatherProviderKind.MOCK}
            ),
            "target_signal": "supply_temp_setpoint",
        }
    )
    return WeatherService(
        config, MockWeatherProvider(), now=lambda: clock["now"]
    )


def _schedule_skills() -> SkillRegistry:
    return SkillRegistry(
        [
            CreateScheduleSkill(),
            ListSchedulesSkill(),
            CancelScheduleSkill(),
            ApplyWeatherSetpointSkill(),
            GetWeatherSkill(),
            SetTemperatureSkill(),
            SetSwitchSkill(),
        ]
    )


# --------------------------------------------------------------------------- #
# cron 与时间解析
# --------------------------------------------------------------------------- #


def test_cron_next_run_uses_shanghai_timezone() -> None:
    cron = parse_cron("0 8 * * *")
    before = datetime(2026, 1, 1, 7, 59, 30, tzinfo=SHANGHAI)
    nxt = cron.next_after(before, SHANGHAI)
    assert nxt == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert nxt.astimezone(SHANGHAI).hour == 8
    # 恰好 08:00:00 时严格取下一次（次日），不会重复触发当天
    exactly = datetime(2026, 1, 1, 8, 0, 0, tzinfo=SHANGHAI)
    assert cron.next_after(exactly, SHANGHAI) == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)


def test_cron_supports_weekdays_lists_ranges_and_steps() -> None:
    # 工作日 09:30（2026-01-02 是周五）
    cron = parse_cron("30 9 * * 1-5")
    friday = datetime(2026, 1, 2, 8, 0, tzinfo=SHANGHAI)
    nxt = cron.next_after(friday, SHANGHAI)
    assert nxt.astimezone(SHANGHAI) == datetime(2026, 1, 2, 9, 30, tzinfo=SHANGHAI)
    # 周五 09:30 之后跳到下周一
    after = datetime(2026, 1, 2, 10, 0, tzinfo=SHANGHAI)
    nxt = cron.next_after(after, SHANGHAI)
    assert nxt.astimezone(SHANGHAI) == datetime(2026, 1, 5, 9, 30, tzinfo=SHANGHAI)

    every_10_min = parse_cron("*/10 * * * *")
    start = datetime(2026, 1, 1, 8, 2, tzinfo=SHANGHAI)
    assert every_10_min.next_after(start, SHANGHAI).astimezone(SHANGHAI).minute == 10
    listed = parse_cron("0 8,20 * * 0,7")
    sunday = datetime(2026, 1, 4, 9, 0, tzinfo=SHANGHAI)  # 周日
    assert listed.next_after(sunday, SHANGHAI).astimezone(SHANGHAI).hour == 20


@pytest.mark.parametrize(
    "expr",
    [
        "",
        "* * * *",
        "60 8 * * *",
        "0 24 * * *",
        "0 8 0 * *",
        "0 8 * 13 *",
        "x y z a b",
        "*/0 * * * *",
    ],
)
def test_invalid_cron_rejected(expr: str) -> None:
    with pytest.raises(ScheduleError):
        CronExpression(expr)


def test_parse_when_supports_cron_and_once_with_timezone() -> None:
    kind, cron, run_at, nxt = parse_when("0 8 * * *", "Asia/Shanghai", now=BASE)
    assert kind is ScheduleKind.CRON and cron == "0 8 * * *" and run_at is None
    assert nxt.astimezone(SHANGHAI) == datetime(2026, 1, 1, 8, 0, tzinfo=SHANGHAI)

    kind, cron, run_at, nxt = parse_when("2026-01-02T08:00:00", "Asia/Shanghai", now=BASE)
    assert kind is ScheduleKind.ONCE and cron is None
    assert run_at == nxt == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)

    with pytest.raises(ScheduleError):
        parse_when("2025-12-31T08:00:00+08:00", "Asia/Shanghai", now=BASE)
    with pytest.raises(ScheduleError):
        parse_when("not-a-time", "Asia/Shanghai", now=BASE)


# --------------------------------------------------------------------------- #
# 存储生命周期、错失补跑、恢复
# --------------------------------------------------------------------------- #


def test_store_lifecycle_pending_approve_cancel(tmp_path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    task = store.create_task(
        name="晨间调温",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="agent:test",
        catch_up_grace_s=1800,
        now=BASE,
    )
    assert task.approval_status is ApprovalStatus.PENDING
    assert store.get_write_grant(task.id) is None
    assert task.next_run_at is not None
    assert task.next_run_at.astimezone(SHANGHAI).hour == 8

    approved = _approve(store, task.id, now=BASE, policy_hash="hash-1")
    assert approved.approval_status is ApprovalStatus.APPROVED
    assert approved.approval_policy_hash == "hash-1"
    assert approved.approved_by == "tester"
    grant = store.get_write_grant(task.id)
    assert grant is not None
    assert grant.confirm_policy_hash == "hash-1"
    assert grant.estop_generation == 0

    cancelled = store.cancel_task(task.id, actor="test", now=BASE)
    assert cancelled is not None and cancelled.approval_status is ApprovalStatus.REVOKED
    assert store.get_write_grant(task.id) is None
    with pytest.raises(ScheduleError):
        _approve(store, task.id, now=BASE, policy_hash="hash-1")
    assert store.cancel_task("missing", actor="test") is None


def test_store_approval_expiry_blocks_claim(tmp_path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    task = store.create_task(
        name="t",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
    )
    _approve(
        store,
        task.id,
        now=BASE,
        policy_hash="h",
        expires=BASE + timedelta(hours=1),
    )
    # 08:00 的下一执行在有效期内；到 09:00 再次评估时授权已过期
    assert store.claim_due_tasks(BASE + timedelta(hours=1, minutes=10)) == []
    after = store.get_task(task.id)
    assert after is not None
    assert after.approval_status is ApprovalStatus.EXPIRED
    assert after.enabled is False
    assert after.last_status == RunStatus.MISSED.value

    # 任务自身到期
    task2 = store.create_task(
        name="t2",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="test",
        expires_at=BASE + timedelta(days=1),
        now=BASE,
    )
    _approve(store, task2.id, now=BASE, policy_hash="h")
    # 晚上 22:00 已超过任务 expires_at（次日 07:00）前的调度？次日 08:00 > expires 07:00
    assert store.claim_due_tasks(BASE + timedelta(days=1, hours=15)) == []
    after2 = store.get_task(task2.id)
    assert after2 is not None and after2.approval_status is ApprovalStatus.EXPIRED


def test_store_missed_run_skips_and_advances(tmp_path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    task = store.create_task(
        name="t",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="test",
        catch_up_grace_s=1800,
        now=BASE,
    )
    _approve(store, task.id, now=BASE, policy_hash="h")
    late = BASE + timedelta(hours=3, minutes=5)  # 10:05，已超过 30 分钟宽限
    assert store.claim_due_tasks(late) == []
    runs = store.list_runs(task.id)
    assert len(runs) == 1
    assert runs[0].status is RunStatus.MISSED
    after = store.get_task(task.id)
    assert after is not None
    assert after.last_status == RunStatus.MISSED.value
    assert after.enabled is True and after.next_run_at is not None
    assert (
        after.next_run_at.astimezone(SHANGHAI)
        == datetime(2026, 1, 2, 8, 0, tzinfo=SHANGHAI)
    )


def test_store_once_missed_is_disabled(tmp_path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    task = store.create_task(
        name="一次性",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="2026-01-01T08:00:00+08:00",
        timezone="Asia/Shanghai",
        created_by="test",
        catch_up_grace_s=60,
        now=BASE,
    )
    _approve(store, task.id, now=BASE, policy_hash="h")
    assert store.claim_due_tasks(BASE + timedelta(hours=2)) == []
    after = store.get_task(task.id)
    assert after is not None
    assert after.enabled is False and after.next_run_at is None
    assert after.last_status == RunStatus.MISSED.value


def test_store_claim_and_interrupted_recovery_no_duplicate(tmp_path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    task = store.create_task(
        name="t",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
    )
    _approve(store, task.id, now=BASE, policy_hash="h")
    due = datetime(2026, 1, 1, 0, 0, 5, tzinfo=UTC)  # 08:00:05 上海
    claimed = store.claim_due_tasks(due)
    assert len(claimed) == 1
    fresh, run = claimed[0]
    assert run.status is RunStatus.RUNNING
    assert fresh.running_since is not None
    assert fresh.enabled is True
    assert fresh.next_run_at is not None
    assert fresh.next_run_at.astimezone(SHANGHAI).day == 2
    # 正在执行期间再 tick 不会重复领取
    assert store.claim_due_tasks(due + timedelta(seconds=30)) == []

    assert store.recover_interrupted_runs(now=due + timedelta(seconds=40)) == 1
    recovered = store.get_task(task.id)
    assert recovered is not None and recovered.running_since is None
    runs = store.list_runs(task.id)
    assert len(runs) == 1 and runs[0].status is RunStatus.FAILED
    # 恢复后也不会补跑刚被中断的那一次（下一次执行在次日）
    assert store.claim_due_tasks(due + timedelta(seconds=50)) == []


# --------------------------------------------------------------------------- #
# 网关任务授权
# --------------------------------------------------------------------------- #


async def test_task_grant_skips_confirmation_but_not_range_or_policy_changes(tmp_path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    policy = _require_confirm_policy()
    gateway, registry, _ = make_rig(policy_config=policy)
    await registry.connect_all()
    gateway.set_grant_verifier(store.get_write_grant)

    task = store.create_task(
        name="授权",
        action_skill="set_switch",
        action_args={"target": "light", "on": True},
        when="2026-01-02T08:00:00+08:00",
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
    )
    _approve(
        store,
        task.id,
        now=BASE,
        policy_hash=gateway.policy.confirm_policy_fingerprint(),
    )
    # 普通调用仍需要确认
    normal = await gateway.write(command("r1", True))
    assert normal.status is ReceiptStatus.CONFIRM_PENDING
    # 有效任务授权只跳过确认，写入/回读正常
    applied = await gateway.write(command("r1", True), grant_id=task.id)
    assert applied.status is ReceiptStatus.APPLIED
    assert applied.verified is True
    assert applied.decision is not None and task.id in applied.decision.reason
    reading = await gateway.read("board", "r1")
    assert reading.value is True

    # 授权不能绕过量程
    out_of_range = await gateway.write(
        command("dim", 150), risk=RiskLevel.LOW, grant_id=task.id
    )
    assert out_of_range.status is ReceiptStatus.REJECTED
    assert out_of_range.decision is not None

    # 撤销后授权立即失效
    store.cancel_task(task.id, actor="test", now=BASE)
    revoked = await gateway.write(command("r2", True), grant_id=task.id)
    assert revoked.status is ReceiptStatus.CONFIRM_PENDING

    # 新的确认规则改变确认策略指纹，旧批准失效
    task2 = store.create_task(
        name="授权2",
        action_skill="set_switch",
        action_args={"target": "lamp", "on": True},
        when="2026-01-02T08:00:00+08:00",
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
    )
    _approve(
        store,
        task2.id,
        now=BASE,
        policy_hash=gateway.policy.confirm_policy_fingerprint(),
    )
    gateway.policy.reload(
        _require_confirm_policy(
            [
                {
                    "id": "CF-new",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r2"],
                    "risk_at_least": "low",
                    "reason": "新确认规则",
                }
            ]
        )
    )
    changed = await gateway.write(command("r2", True), grant_id=task2.id)
    assert changed.status is ReceiptStatus.CONFIRM_PENDING


async def test_estop_generation_invalidates_task_grant_even_after_reset(tmp_path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    policy = _require_confirm_policy()
    gateway, registry, _ = make_rig(policy_config=policy)
    await registry.connect_all()
    gateway.set_grant_verifier(store.get_write_grant)
    task = store.create_task(
        name="授权",
        action_skill="set_switch",
        action_args={"target": "light", "on": True},
        when="2026-01-02T08:00:00+08:00",
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
    )
    _approve(
        store,
        task.id,
        now=BASE,
        policy_hash=gateway.policy.confirm_policy_fingerprint(),
    )
    await gateway.emergency_stop(actor="test-estop")
    generation, revoked = store.register_estop(actor="test-estop", reason="急停")
    assert gateway.halted and gateway.estop_generation == 1
    assert (generation, revoked) == (1, 1)
    assert store.get_write_grant(task.id) is None
    # 急停期间即使带授权也拒绝
    blocked = await gateway.write(command("r1", True), grant_id=task.id)
    assert blocked.status is ReceiptStatus.REJECTED
    gateway.reset_estop()
    await asyncio.sleep(0.25)  # 过 r1 的 200ms 最小写入间隔
    after_reset = await gateway.write(command("r1", True), grant_id=task.id)
    assert after_reset.status is ReceiptStatus.CONFIRM_PENDING
    assert (await gateway.read("board", "r1")).value is False
    # 复位后重新批准（新的共享急停代次）立即可以无人值守执行，
    # 不依赖批准进程的内存代次，跨进程 CLI 批准同样有效。
    reapproved = _approve(
        store,
        task.id,
        now=BASE,
        policy_hash=gateway.policy.confirm_policy_fingerprint(),
    )
    assert reapproved.approval_estop_generation == 1
    again = await gateway.write(command("r1", True), grant_id=task.id)
    assert again.status is ReceiptStatus.APPLIED
    assert (await gateway.read("board", "r1")).value is True


# --------------------------------------------------------------------------- #
# 执行器
# --------------------------------------------------------------------------- #


async def test_runner_weather_task_runs_unattended_with_catch_up_and_deadband(tmp_path) -> None:
    clock = {"now": BASE.astimezone(UTC)}
    weather = _temp_weather_service(clock)
    policy = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "R-temp",
                    "type": "range",
                    "device": "board",
                    "points": ["temp"],
                    "min": 18,
                    "max": 28,
                }
            ]
        }
    )
    gateway, registry, _ = make_rig(profile=TEMP_PROFILE, policy_config=policy)
    await registry.connect_all()
    resolver = DeviceResolver(SignalConfig.model_validate(TEMP_SIGNALS), registry)
    skills = _schedule_skills()
    audit = gateway.audit
    store = ScheduleStore(tmp_path / "schedules.db")
    runner = SchedulerRunner(
        store=store,
        gateway=gateway,
        shadow=gateway.shadow,
        registry=registry,
        resolver=resolver,
        skills=skills,
        audit=audit,
        settings=SchedulerSettings(enabled=True, poll_interval_s=5),
        weather=weather,
        now=lambda: clock["now"],
    )
    task = store.create_task(
        name="每日天气调温",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="agent:test",
        catch_up_grace_s=1800,
        expires_at=FAR_FUTURE,
        now=BASE,
    )
    # 未批准：即使到点也不执行
    clock["now"] = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)  # 08:10 上海
    assert await runner.tick() == []
    assert (await gateway.read("board", "temp")).value == 24.0

    _approve(
        store,
        task.id,
        now=BASE,
        policy_hash=gateway.policy.confirm_policy_fingerprint(),
    )
    runs = await runner.tick()
    assert len(runs) == 1 and runs[0].status is RunStatus.SUCCEEDED
    assert (await gateway.read("board", "temp")).value == 26.0
    stored = store.list_runs(task.id)
    assert len(stored) == 1 and stored[0].status is RunStatus.SUCCEEDED
    assert "宁波市海曙区" in stored[0].detail
    events = [record.event for record in audit.recent(100) if record.kind == "event"]
    assert "schedule_fired" in events and "schedule_succeeded" in events
    command_records = [r for r in audit.recent(100) if r.kind == "command"]
    assert command_records[-1].actor == f"scheduler:{task.id}"
    assert "按天气调温" in command_records[-1].reason

    # 同一时刻再次 tick 不重复
    assert await runner.tick() == []
    # 次日：已达死区，成功但不再写设备
    clock["now"] = datetime(2026, 1, 2, 0, 0, 30, tzinfo=UTC)
    runs = await runner.tick()
    assert len(runs) == 1 and runs[0].status is RunStatus.SUCCEEDED
    assert "未写入" in runs[0].detail
    assert len(store.list_runs(task.id)) == 2
    assert (await gateway.read("board", "temp")).value == 26.0


async def test_runner_confirm_task_executes_via_grant_and_blocks_after_policy_change(
    tmp_path,
) -> None:
    policy = _require_confirm_policy()
    gateway, registry, _ = make_rig(policy_config=policy)
    await registry.connect_all()
    store = ScheduleStore(tmp_path / "schedules.db")
    gateway.set_grant_verifier(store.get_write_grant)
    skills = _schedule_skills()
    runner = SchedulerRunner(
        store=store,
        gateway=gateway,
        shadow=gateway.shadow,
        registry=registry,
        resolver=make_resolver(registry),
        skills=skills,
        audit=gateway.audit,
        settings=SchedulerSettings(enabled=True, poll_interval_s=5),
        now=lambda: BASE.astimezone(UTC),
    )
    first = store.create_task(
        name="早晨开灯",
        action_skill="set_switch",
        action_args={"target": "light", "on": True},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="agent:test",
        expires_at=FAR_FUTURE,
        now=BASE,
    )
    second = store.create_task(
        name="九点开灯二",
        action_skill="set_switch",
        action_args={"target": "lamp", "on": True},
        when="0 9 * * *",
        timezone="Asia/Shanghai",
        created_by="agent:test",
        expires_at=FAR_FUTURE,
        now=BASE,
    )
    for task in (first, second):
        _approve(
            store,
            task.id,
            now=BASE,
            policy_hash=gateway.policy.confirm_policy_fingerprint(),
            )

    runs = await runner.tick(datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC))  # 08:00:30 上海
    assert len(runs) == 1 and runs[0].status is RunStatus.SUCCEEDED
    assert (await gateway.read("board", "r1")).value is True

    # 策略热更新新增确认规则后，第二天的旧授权失效：不写设备、任务需重新批准
    gateway.policy.reload(
        _require_confirm_policy(
            [
                {
                    "id": "CF-lamp-new",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r2"],
                    "risk_at_least": "low",
                    "reason": "新增确认",
                }
            ]
        )
    )
    runs = await runner.tick(datetime(2026, 1, 1, 1, 0, 30, tzinfo=UTC))  # 09:00:30 上海
    assert len(runs) == 1 and runs[0].status is RunStatus.NEEDS_REAPPROVAL
    assert (await gateway.read("board", "r2")).value is False
    after = store.get_task(second.id)
    assert after is not None and after.approval_status is ApprovalStatus.NEEDS_REAPPROVAL
    assert store.get_write_grant(second.id) is None


async def test_runner_estop_pauses_all_tasks_and_requires_reapproval(tmp_path) -> None:
    policy = _require_confirm_policy()
    gateway, registry, _ = make_rig(policy_config=policy)
    await registry.connect_all()
    store = ScheduleStore(tmp_path / "schedules.db")
    gateway.set_grant_verifier(store.get_write_grant)
    runner = SchedulerRunner(
        store=store,
        gateway=gateway,
        shadow=gateway.shadow,
        registry=registry,
        resolver=make_resolver(registry),
        skills=_schedule_skills(),
        audit=gateway.audit,
        settings=SchedulerSettings(enabled=True, poll_interval_s=5),
        weather=None,
        now=lambda: datetime(2026, 1, 1, 2, 0, 30, tzinfo=UTC),
    )
    task = store.create_task(
        name="十点开灯",
        action_skill="set_switch",
        action_args={"target": "light", "on": True},
        when="0 10 * * *",
        timezone="Asia/Shanghai",
        created_by="agent:test",
        expires_at=FAR_FUTURE,
        now=BASE,
    )
    _approve(
        store,
        task.id,
        now=BASE,
        policy_hash=gateway.policy.confirm_policy_fingerprint(),
    )
    await gateway.emergency_stop(actor="test-estop")
    # 急停期间调度器 tick 不执行任何任务，并把已批准任务全部标成待重新批准
    assert await runner.tick(datetime(2026, 1, 1, 2, 0, 30, tzinfo=UTC)) == []
    paused = store.get_task(task.id)
    assert paused is not None and paused.approval_status is ApprovalStatus.NEEDS_REAPPROVAL
    gateway.reset_estop()
    # 复位后旧任务不会自动续跑，到点也不会被领取
    assert await runner.tick(datetime(2026, 1, 1, 2, 0, 35, tzinfo=UTC)) == []
    assert (await gateway.read("board", "r1")).value is False
    assert store.list_runs(task.id) == []


async def test_runner_weather_failure_records_failed_without_write(tmp_path) -> None:
    class BrokenWeather(MockWeatherProvider):
        async def fetch(self, config, now):  # type: ignore[no-untyped-def]
            from switchboard.errors import WeatherError

            raise WeatherError("模拟天气源故障")

    clock = {"now": BASE.astimezone(UTC)}
    base = load_weather_config("config/weather.yaml")
    assert base is not None
    config = base.model_copy(update={"target_signal": "supply_temp_setpoint"})
    weather = WeatherService(config, BrokenWeather(), now=lambda: clock["now"])
    policy = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "R-temp",
                    "type": "range",
                    "device": "board",
                    "points": ["temp"],
                    "min": 18,
                    "max": 28,
                }
            ]
        }
    )
    gateway, registry, _ = make_rig(profile=TEMP_PROFILE, policy_config=policy)
    await registry.connect_all()
    resolver = DeviceResolver(SignalConfig.model_validate(TEMP_SIGNALS), registry)
    store = ScheduleStore(tmp_path / "schedules.db")
    runner = SchedulerRunner(
        store=store,
        gateway=gateway,
        shadow=gateway.shadow,
        registry=registry,
        resolver=resolver,
        skills=_schedule_skills(),
        audit=gateway.audit,
        settings=SchedulerSettings(enabled=True, poll_interval_s=5),
        weather=weather,
        now=lambda: clock["now"],
    )
    task = store.create_task(
        name="每日天气调温",
        action_skill="apply_weather_setpoint",
        action_args={},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="agent:test",
        expires_at=FAR_FUTURE,
        now=BASE,
    )
    _approve(
        store,
        task.id,
        now=BASE,
        policy_hash=gateway.policy.confirm_policy_fingerprint(),
    )
    clock["now"] = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)
    runs = await runner.tick()
    assert len(runs) == 1 and runs[0].status is RunStatus.FAILED
    assert "天气不可用" in runs[0].detail
    assert (await gateway.read("board", "temp")).value == 24.0
    assert "schedule_failed" in [
        record.event for record in gateway.audit.recent(100) if record.kind == "event"
    ]


# --------------------------------------------------------------------------- #
# Agent 工具（创建只能待批准）
# --------------------------------------------------------------------------- #


async def test_create_list_cancel_schedule_skills(tmp_path) -> None:
    clock = {"now": BASE.astimezone(UTC)}
    weather = _temp_weather_service(clock)
    policy = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "R-temp",
                    "type": "range",
                    "device": "board",
                    "points": ["temp"],
                    "min": 18,
                    "max": 28,
                }
            ]
        }
    )
    gateway, registry, _ = make_rig(profile=TEMP_PROFILE, policy_config=policy)
    await registry.connect_all()
    resolver = DeviceResolver(SignalConfig.model_validate(TEMP_SIGNALS), registry)
    skills = _schedule_skills()
    store = ScheduleStore(tmp_path / "schedules.db")
    # create_schedule 的“现在”来自真实 utcnow（cron 下次时间按真实时间算），
    # 用天气服务同款假时钟仅影响天气；这里只需校验任务落库为待批准。
    ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        resolver,
        weather=weather,
        schedules=store,
        skill_registry=skills,
        session_id="test",
    )
    result = await CreateScheduleSkill().run(
        CreateScheduleArgs(
            name="每天八点天气调温",
            skill="apply_weather_setpoint",
            when="0 8 * * *",
            catch_up_grace_min=30,
            expires_days=30,
        ),
        ctx,
    )
    assert result.ok, result.summary
    assert result.data["needs_approval"] is True
    task_id = result.data["task"]["id"]
    assert result.data["task"]["approval_status"] == "pending_approval"
    assert "待人工批准" in result.summary
    assert store.get_write_grant(task_id) is None

    # 动作、参数、计划相同的任务已存在（例如启动自动规划的同名语义任务）时不重复创建
    duplicate = await CreateScheduleSkill().run(
        CreateScheduleArgs(
            name="每天早上八点按天气调温",
            skill="apply_weather_setpoint",
            when="0 8 * * *",
            catch_up_grace_min=30,
            expires_days=30,
        ),
        ctx,
    )
    assert duplicate.ok, duplicate.summary
    assert duplicate.data["created"] is False
    assert duplicate.data["duplicate"] is True
    assert duplicate.data["task"]["id"] == task_id
    assert "未重复创建" in duplicate.summary
    assert "待人工批准" in duplicate.summary
    assert len(store.list_tasks()) == 1

    listed = await ListSchedulesSkill().run(ListSchedulesArgs(), ctx)
    assert listed.ok and task_id in listed.summary
    assert listed.data["tasks"][0]["approval_status"] == "pending_approval"
    # 给模型看的摘要用中文，不直接暴露内部技能名/状态枚举
    assert "待人工批准" in listed.summary
    assert "按天气调温" in listed.summary
    assert "pending_approval" not in listed.summary
    assert "apply_weather_setpoint" not in listed.summary

    # 缺少参数 / 目标类型错误在创建时就被拒绝，不落库
    missing_temp = await CreateScheduleSkill().run(
        CreateScheduleArgs(
            name="缺温度",
            skill="set_temperature",
            when="0 8 * * *",
            target="supply_temp_setpoint",
        ),
        ctx,
    )
    assert not missing_temp.ok and "temperature_c" in missing_temp.summary
    wrong_target = await CreateScheduleSkill().run(
        CreateScheduleArgs(
            name="错目标",
            skill="set_switch",
            when="0 8 * * *",
            target="supply_temp_setpoint",
            on=True,
        ),
        ctx,
    )
    assert not wrong_target.ok
    bad_when = await CreateScheduleSkill().run(
        CreateScheduleArgs(
            name="坏时间",
            skill="apply_weather_setpoint",
            when="not-a-time",
        ),
        ctx,
    )
    assert not bad_when.ok
    assert len(store.list_tasks()) == 1

    cancelled = await CancelScheduleSkill().run(
        CancelScheduleArgs(task_id=task_id, confirm=True), ctx
    )
    assert cancelled.ok
    assert store.get_task(task_id) is not None
    after = store.get_task(task_id)
    assert after is not None and after.approval_status is ApprovalStatus.REVOKED
    assert "不会再执行" in cancelled.summary


async def test_schedule_skills_fail_cleanly_when_disabled(tmp_path) -> None:
    # 未注入 scheduler / weather 的上下文
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = SkillContext(
        gateway, gateway.shadow, registry, make_resolver(registry), session_id="test"
    )
    failed = await CreateScheduleSkill().run(
        CreateScheduleArgs(
            name="x",
            skill="apply_weather_setpoint",
            when="0 8 * * *",
        ),
        ctx,
    )
    assert not failed.ok and "未启用" in failed.summary
    assert not (await ListSchedulesSkill().run(ListSchedulesArgs(), ctx)).ok
    assert not (
        await CancelScheduleSkill().run(CancelScheduleArgs(task_id="x"), ctx)
    ).ok


async def test_agent_tool_create_schedule_stays_pending_and_prompt_has_time(tmp_path) -> None:
    class ScriptedLLM:
        def __init__(self) -> None:
            self._turns = [
                LLMTurn(
                    tool_calls=[
                        ToolCall(
                            id="t1",
                            name="create_schedule",
                            arguments={
                                "name": "每天八点天气调温",
                                "skill": "apply_weather_setpoint",
                                "when": "0 8 * * *",
                            },
                        )
                    ]
                ),
                LLMTurn(text="任务已创建，等待你批准后才会执行。"),
            ]
            self.calls: list[dict[str, Any]] = []

        async def complete(self, *, system, messages, tools):  # type: ignore[no-untyped-def]
            self.calls.append(
                {"system": system, "messages": [dict(m) for m in messages], "tools": tools}
            )
            return self._turns.pop(0)

    clock = {"now": BASE.astimezone(UTC)}
    weather = _temp_weather_service(clock)
    policy = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "R-temp",
                    "type": "range",
                    "device": "board",
                    "points": ["temp"],
                    "min": 18,
                    "max": 28,
                }
            ]
        }
    )
    gateway, registry, _ = make_rig(profile=TEMP_PROFILE, policy_config=policy)
    await registry.connect_all()
    resolver = DeviceResolver(SignalConfig.model_validate(TEMP_SIGNALS), registry)
    skills = _schedule_skills()
    store = ScheduleStore(tmp_path / "schedules.db")
    llm = ScriptedLLM()
    session = AgentSession(
        llm=llm,
        skills=skills,
        registry=registry,
        resolver=resolver,
        gateway=gateway,
        shadow=gateway.shadow,
        weather=weather,
        schedules=store,
        session_id="test",
    )
    answer = await session.send("每天早上八点按天气调温")
    assert "等待你批准" in answer
    assert "当前时间" in llm.calls[0]["system"]
    assert "Asia/Shanghai" in llm.calls[0]["system"]
    assert "待人工批准" in llm.calls[0]["system"]
    assert any(tool["name"] == "create_schedule" for tool in llm.calls[0]["tools"])
    tool_block = llm.calls[1]["messages"][-1]["content"][0]
    assert "is_error" not in tool_block
    payload = json.loads(tool_block["content"])
    assert payload["ok"] is True
    assert payload["data"]["needs_approval"] is True
    tasks = store.list_tasks()
    assert len(tasks) == 1 and tasks[0].approval_status is ApprovalStatus.PENDING
    assert session.pending_confirmations == []


# --------------------------------------------------------------------------- #
# HTTP API
# --------------------------------------------------------------------------- #


def _make_schedule_api(tmp_path: Path):
    target = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", target)
    weather_path = target / "weather.yaml"
    weather = yaml.safe_load(weather_path.read_text(encoding="utf-8"))
    weather["provider"]["kind"] = "mock"
    weather_path.write_text(
        yaml.safe_dump(weather, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    db_path = tmp_path / "schedules.db"
    (target / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\n"
        "audit:\n  enabled: false\n"
        "history:\n  enabled: false\n"
        "scheduler:\n  enabled: true\n"
        f"  path: {json.dumps(db_path.as_posix())}\n"
        "  timezone: Asia/Shanghai\n  poll_interval_s: 60\n  approval_ttl_days: 30\n"
        "server:\n  bind: 127.0.0.1\n  port: 8080\n  token_env: SWITCHBOARD_TOKEN\n",
        encoding="utf-8",
    )
    runtime = build_runtime(target, factory=MockTransportFactory())
    app = create_app(runtime, fake_llm_config())
    return app, runtime


def _api_task(runtime, name: str = "API 测试任务"):
    now = utcnow()
    when = (now + timedelta(hours=1)).astimezone(SHANGHAI).replace(microsecond=0).isoformat()
    assert runtime.scheduler_store is not None
    return runtime.scheduler_store.create_task(
        name=name,
        action_skill="set_temperature",
        action_args={"target": "fresh_air_unit_1_temp_setpoint", "temperature_c": 25},
        when=when,
        timezone="Asia/Shanghai",
        created_by="agent:test",
        expires_at=now + timedelta(days=2),
        now=now,
    )


def test_schedules_http_list_approve_cancel_estop_and_runs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app, runtime = _make_schedule_api(tmp_path)
    with TestClient(app) as client:
        initial = client.get("/api/schedules")
        assert initial.status_code == 200
        body = initial.json()
        assert body["enabled"] is True and body["running"] is True
        assert body["timezone"] == "Asia/Shanghai"

        task = _api_task(runtime)
        listed = client.get("/api/schedules").json()
        assert [item["id"] for item in listed["tasks"]] == [task.id]
        assert listed["tasks"][0]["approval_status"] == "pending_approval"

        approved = client.post(f"/api/schedules/{task.id}/approve", json={"approved_by": "护士长"})
        assert approved.status_code == 200
        approved_task = approved.json()["task"]
        assert approved_task["approval_status"] == "approved"
        assert approved_task["approved_by"] == "护士长"
        assert approved_task["next_run_at"] is not None

        # 再次批准也是允许的（例如续期），但已取消任务不能批准
        runs = client.get(f"/api/schedules/{task.id}/runs")
        assert runs.status_code == 200 and runs.json()["runs"] == []
        missing = client.post("/api/schedules/sch_missing/approve", json={})
        assert missing.status_code == 400

        cancelled = client.delete(f"/api/schedules/{task.id}")
        assert cancelled.status_code == 200
        assert cancelled.json()["task"]["approval_status"] == "revoked"
        refused = client.post(f"/api/schedules/{task.id}/approve", json={})
        assert refused.status_code == 400
        again = client.delete(f"/api/schedules/{task.id}").json()["task"]
        assert again["approval_status"] == "revoked"

        # 急停使所有已批准任务失去授权；复位后仍是待重新批准，不会自动跑
        second = _api_task(runtime, "急停测试")
        assert client.post(f"/api/schedules/{second.id}/approve", json={}).status_code == 200
        estop = client.post("/api/estop")
        assert estop.status_code == 200 and estop.json()["halted"] is True
        after_estop = client.get("/api/schedules").json()
        current = next(item for item in after_estop["tasks"] if item["id"] == second.id)
        assert current["approval_status"] == "needs_reapproval"
        halted_approve = client.post(f"/api/schedules/{second.id}/approve", json={})
        assert halted_approve.status_code == 409
        assert client.post("/api/resume").json()["halted"] is False
        # 解除急停后可以人工重新批准（新一轮急停代次）
        reapproved = client.post(f"/api/schedules/{second.id}/approve", json={})
        assert reapproved.status_code == 200
        assert reapproved.json()["task"]["approval_status"] == "approved"
        assert client.get("/api/schedules/sch_missing/runs").status_code == 404


def test_cli_schedule_list_approve_cancel(tmp_path: Path, capsys) -> None:
    _, runtime = _make_schedule_api(tmp_path)
    task = _api_task(runtime, "CLI 任务")
    config_dir = str(tmp_path / "config")
    store = runtime.scheduler_store
    assert store is not None

    assert cli_main(["schedule", "list", "--config", config_dir]) == 0
    out = capsys.readouterr().out
    assert task.id in out and "pending_approval" in out

    approve_args = [
        "schedule",
        "approve",
        task.id,
        "--by",
        "cli-test",
        "--config",
        config_dir,
    ]
    assert cli_main(approve_args) == 0
    approved = store.get_task(task.id)
    assert approved is not None and approved.approval_status is ApprovalStatus.APPROVED
    assert approved.approved_by == "cli-test"
    assert "已批准" in capsys.readouterr().out

    assert cli_main(["schedule", "cancel", task.id, "--config", config_dir]) == 0
    revoked = store.get_task(task.id)
    assert revoked is not None and revoked.approval_status is ApprovalStatus.REVOKED
    assert store.get_write_grant(task.id) is None

    assert cli_main(["schedule", "approve", task.id, "--config", config_dir]) == 1
    assert "操作失败" in capsys.readouterr().err


def test_schedules_api_disabled_when_store_missing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    target = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", target)
    (target / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\n"
        "audit:\n  enabled: false\n"
        "history:\n  enabled: false\n"
        "scheduler:\n  enabled: false\n"
        "server:\n  bind: 127.0.0.1\n  port: 8080\n  token_env: SWITCHBOARD_TOKEN\n",
        encoding="utf-8",
    )
    runtime = build_runtime(target, factory=MockTransportFactory())
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        body = client.get("/api/schedules").json()
        assert body["enabled"] is False and body["tasks"] == []
        assert client.delete("/api/schedules/x").status_code == 404
