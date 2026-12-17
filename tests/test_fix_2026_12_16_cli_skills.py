"""代码审查 2026-12-16 修复回归：CLI 与内置 Skill。

覆盖：stop 未知设备不置位急停闩锁、set --dry-run 与真实写入看到同一目标点质量、
policy check 缺文件/坏场景自检、场景 percent 与定时任务 set_level 的单位/量程校验、
schedule approve 并发急停兜底与审计降级退出码、SQLite 阻塞调用下放线程、
历史 hours 过滤、Skill 参数严格类型、next_run 时区展示、--no-verify 作用域、
CLI 先校验后连接 + try/finally stop、确认 token 数值规范化、急停 Skill 契约。
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import ValidationError
from support import (
    PROFILE,
    make_context,
    make_resolver,
    make_rig,
)

from switchboard import cli
from switchboard.config import build_runtime
from switchboard.devices.profile import PointSpec
from switchboard.devices.resolver import DeviceResolver, SignalConfig
from switchboard.errors import ProfileError, ProtocolError
from switchboard.estop_state import SqliteEstopState
from switchboard.history import ChatEntry, ChatSessionSummary, ChatSessionView
from switchboard.models import (
    DataType,
    PointKind,
    ReceiptStatus,
    Scene,
    SceneConfig,
    SceneStep,
    utcnow,
)
from switchboard.policy.audit import AuditLog
from switchboard.scheduling.models import ApprovalStatus
from switchboard.scheduling.store import ScheduleStore
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.emergency import EmergencyStopArgs, EmergencyStopSkill
from switchboard.skills.builtin.history_data import (
    QueryHistoryArgs,
    QueryHistorySkill,
    UpdateHistoryArgs,
)
from switchboard.skills.builtin.scene import SetSceneArgs, SetSceneSkill
from switchboard.skills.builtin.schedule import (
    CancelScheduleArgs,
    CreateScheduleArgs,
    CreateScheduleSkill,
    ListSchedulesArgs,
    ListSchedulesSkill,
)
from switchboard.skills.builtin.switch import (
    SetLevelArgs,
    SetLevelSkill,
    SetSwitchArgs,
    SetSwitchSkill,
)
from switchboard.skills.builtin.temperature import SetTemperatureArgs
from switchboard.skills.registry import SkillRegistry
from switchboard.transport.mock import MockTransport, MockTransportFactory

ROOT = Path(__file__).resolve().parent.parent
SHANGHAI = ZoneInfo("Asia/Shanghai")


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


def _temp_config(tmp_path: Path, *, scheduler_db: Path | None = None) -> Path:
    """复制仓库 config，改成 pull / 审计与历史关闭的临时配置。"""
    target = tmp_path / "config"
    shutil.copytree(ROOT / "config", target)
    runtime: dict[str, Any] = {
        "state_refresh": {"mode": "pull"},
        "audit": {"enabled": False},
        "history": {"enabled": False},
        "server": {
            "bind": "127.0.0.1",
            "port": 8080,
            "token_env": "SWITCHBOARD_TOKEN",
        },
    }
    if scheduler_db is not None:
        runtime["scheduler"] = {
            "enabled": True,
            "path": scheduler_db.as_posix(),
            "timezone": "Asia/Shanghai",
            "poll_interval_s": 60,
            "approval_ttl_days": 30,
        }
    else:
        runtime["scheduler"] = {"enabled": False}
    (target / "runtime.yaml").write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return target


def _create_task(
    store: ScheduleStore,
    *,
    when: str = "0 8 * * *",
    now: datetime | None = None,
    action_skill: str = "set_switch",
    action_args: dict[str, Any] | None = None,
) -> str:
    task = store.create_task(
        name="测试任务",
        action_skill=action_skill,
        action_args=action_args or {"target": "light", "on": True},
        when=when,
        timezone="Asia/Shanghai",
        created_by="agent:test",
        now=now or utcnow(),
    )
    return task.id


def _approve(store: ScheduleStore, task_id: str) -> None:
    now = utcnow()
    store.approve_task(
        task_id,
        approved_by="tester",
        policy_confirm_hash="hash",
        approval_expires_at=now + timedelta(days=30),
        now=now,
    )


# --------------------------------------------------------------------------- #
# 1. stop 未知设备/无输出点设备：先校验，不置位共享急停闩锁
# --------------------------------------------------------------------------- #


def test_cli_stop_unknown_device_does_not_latch_or_revoke(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "schedules.db"
    cfg = _temp_config(tmp_path, scheduler_db=db_path)
    store = ScheduleStore(db_path, timezone="Asia/Shanghai")
    task_id = _create_task(store)
    _approve(store, task_id)

    code = cli.main(["stop", "--device", "typo", "--config", str(cfg)])

    assert code == 2
    assert "配置错误" in capsys.readouterr().err
    assert not SqliteEstopState(db_path.parent / "estop_state.db").snapshot().halted
    task = store.get_task(task_id)
    assert task is not None and task.approval_status is ApprovalStatus.APPROVED


def test_cli_stop_device_without_outputs_does_not_latch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "schedules.db"
    cfg = _temp_config(tmp_path, scheduler_db=db_path)
    (cfg / "devices" / "sensor_only.yaml").write_text(
        """
id: sensor_only
name: 只有传感器
transport:
  kind: mock
points:
  temp:
    kind: input_register
    address: 0
    dtype: uint16
    writable: false
""",
        encoding="utf-8",
    )
    store = ScheduleStore(db_path, timezone="Asia/Shanghai")
    task_id = _create_task(store)
    _approve(store, task_id)

    code = cli.main(["stop", "--device", "sensor_only", "--config", str(cfg)])

    assert code == 2
    assert "没有可急停" in capsys.readouterr().err
    assert not SqliteEstopState(db_path.parent / "estop_state.db").snapshot().halted
    task = store.get_task(task_id)
    assert task is not None and task.approval_status is ApprovalStatus.APPROVED


# --------------------------------------------------------------------------- #
# 2. set --dry-run 与真实写入必须看到同一目标点质量
# --------------------------------------------------------------------------- #


class _TargetFailTransport(MockTransport):
    """探测点读成功，但目标点（holding register 8）读返回从站异常码。"""

    async def read(self, kind: Any, address: int, count: int) -> list[int]:
        if kind is PointKind.HOLDING_REGISTER and address == 8:
            raise ProtocolError("从站返回异常码 1")
        return await super().read(kind, address, count)


class _FailingReadFactory(MockTransportFactory):
    def __call__(self, config: Any) -> Any:
        transport = _TargetFailTransport(config)
        self.created.append(transport)
        return transport


def test_cli_dry_run_denies_when_target_point_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _temp_config(tmp_path)
    real_build = build_runtime
    factory = _FailingReadFactory()

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        return real_build(*args, factory=factory, **kwargs)

    monkeypatch.setattr(cli, "build_runtime", wrapped)

    dry = cli.main(
        [
            "set",
            "fresh_air_plant",
            "air_valve_1_setpoint",
            "60",
            "--dry-run",
            "--config",
            str(cfg),
        ]
    )
    out = capsys.readouterr().out
    assert dry == 1
    assert "deny" in out and "device_state" in out

    real = cli.main(
        [
            "set",
            "fresh_air_plant",
            "air_valve_1_setpoint",
            "60",
            "--config",
            str(cfg),
        ]
    )
    out = capsys.readouterr().out
    assert real == 1
    assert "被拒绝" in out
    assert all(transport.write_log == [] for transport in factory.created)


# --------------------------------------------------------------------------- #
# 3. policy check 自检语义：缺策略文件 / 坏场景引用都不算通过
# --------------------------------------------------------------------------- #


def test_policy_check_rejects_missing_policy_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _temp_config(tmp_path)
    (cfg / "policy.yaml").unlink()

    code = cli.main(["policy", "check", "--config", str(cfg)])

    captured = capsys.readouterr()
    assert code == 2
    assert "策略校验通过" not in captured.out
    assert "policy.yaml" in captured.err


def test_policy_check_rejects_scene_with_unknown_signal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _temp_config(tmp_path)
    scenes = cfg / "scenes.yaml"
    scenes.write_text(
        scenes.read_text(encoding="utf-8")
        + "\n  bad_scene_for_test:\n"
        + "    label: 坏场景\n"
        + "    steps:\n"
        + "      - signal: no_such_signal_for_test\n"
        + "        state: true\n",
        encoding="utf-8",
    )

    code = cli.main(["policy", "check", "--config", str(cfg)])

    captured = capsys.readouterr()
    assert code == 2
    assert "策略校验通过" not in captured.out


def test_policy_check_still_passes_valid_config(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli.main(["policy", "check", "--config", str(ROOT / "config")])
    assert code == 0
    assert "策略校验通过" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# 4. 场景 percent 步骤：单位/量程与 set_level 同一套 fail-closed 校验
# --------------------------------------------------------------------------- #


async def _run_scene_with_profile(profile: dict[str, Any], signal: str) -> Any:
    gateway, registry, factory = make_rig(profile=profile)
    await registry.connect_all()
    scenes = SceneConfig(
        scenes={
            "bad": Scene(steps=[SceneStep(signal=signal, percent=50.0)]),
        }
    )
    ctx = make_context(gateway, registry, scenes=scenes)
    result = await SetSceneSkill().run(SetSceneArgs(scene="bad"), ctx)
    return result, factory.created[0].write_log


async def test_scene_percent_rejects_non_percent_unit() -> None:
    profile = copy.deepcopy(PROFILE)
    profile["points"]["dim"].update({"unit": "°C", "min_value": 18, "max_value": 28})
    result, write_log = await _run_scene_with_profile(profile, "dimmer")
    assert not result.ok
    assert "°C" in result.summary
    assert write_log == []


async def test_scene_percent_rejects_missing_range() -> None:
    profile = copy.deepcopy(PROFILE)
    profile["points"]["dim"].update({"unit": "%"})
    profile["points"]["dim"].pop("min_value")
    profile["points"]["dim"].pop("max_value")
    result, write_log = await _run_scene_with_profile(profile, "dimmer")
    assert not result.ok
    assert "量程" in result.summary
    assert write_log == []


# --------------------------------------------------------------------------- #
# 5. create_schedule(set_level) 创建期拒绝非 % / 无量程目标
# --------------------------------------------------------------------------- #


def _schedule_ctx(tmp_path: Path, profile: dict[str, Any], signals: dict[str, Any]):
    gateway, registry, _ = make_rig(profile=profile)
    resolver = DeviceResolver(SignalConfig.model_validate(signals), registry)
    store = ScheduleStore(tmp_path / "schedules.db")
    ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        resolver,
        schedules=store,
        skill_registry=SkillRegistry(
            [CreateScheduleSkill(), ListSchedulesSkill(), SetLevelSkill(), SetSwitchSkill()]
        ),
        session_id="test",
    )
    return ctx, store


async def test_create_schedule_set_level_rejects_bad_targets(tmp_path: Path) -> None:
    profile = copy.deepcopy(PROFILE)
    profile["points"]["temp_setpoint"] = {
        "kind": "holding_register",
        "address": 20,
        "dtype": "uint16",
        "min_value": 18,
        "max_value": 28,
        "unit": "°C",
    }
    profile["points"]["raw_reg"] = {
        "kind": "holding_register",
        "address": 21,
        "dtype": "uint16",
        "unit": "%",
    }
    signals = {
        "signals": {
            "dimmer": {"device": "board", "point": "dim"},
            "temp_setpoint": {"device": "board", "point": "temp_setpoint"},
            "raw_reg": {"device": "board", "point": "raw_reg"},
        }
    }
    ctx, store = _schedule_ctx(tmp_path, profile, signals)

    for target in ("temp_setpoint", "raw_reg"):
        result = await CreateScheduleSkill().run(
            CreateScheduleArgs(
                name="坏目标",
                skill="set_level",
                when="0 8 * * *",
                target=target,
                percent=50,
            ),
            ctx,
        )
        assert not result.ok, target
        assert store.list_tasks() == []

    good = await CreateScheduleSkill().run(
        CreateScheduleArgs(
            name="好目标",
            skill="set_level",
            when="0 8 * * *",
            target="dimmer",
            percent=50,
        ),
        ctx,
    )
    assert good.ok
    assert len(store.list_tasks()) == 1


# --------------------------------------------------------------------------- #
# 6. schedule approve 竞态兜底 & 审计降级退出码
# --------------------------------------------------------------------------- #


def test_cli_schedule_approve_revokes_when_estop_latches_during_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "schedules.db"
    cfg = _temp_config(tmp_path, scheduler_db=db_path)
    store = ScheduleStore(db_path, timezone="Asia/Shanghai")
    task_id = _create_task(store)

    original = ScheduleStore.approve_task

    def approve_then_estop(self: ScheduleStore, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        SqliteEstopState(Path(self.path).parent / "estop_state.db").latch(utcnow())
        return result

    monkeypatch.setattr(ScheduleStore, "approve_task", approve_then_estop)

    code = cli.main(
        ["schedule", "approve", task_id, "--config", str(cfg)]
    )

    assert code == 1
    assert "急停" in capsys.readouterr().err
    after = store.get_task(task_id)
    assert after is not None
    assert after.approval_status is ApprovalStatus.NEEDS_REAPPROVAL
    assert store.get_write_grant(task_id) is None


async def test_create_schedule_set_temperature_validates_range(tmp_path: Path) -> None:
    profile = copy.deepcopy(PROFILE)
    profile["points"]["temp_setpoint"] = {
        "kind": "holding_register",
        "address": 20,
        "dtype": "uint16",
        "min_value": 18,
        "max_value": 28,
        "unit": "°C",
    }
    ctx, store = _schedule_ctx(
        tmp_path,
        profile,
        {"signals": {"temp": {"device": "board", "point": "temp_setpoint"}}},
    )
    from switchboard.skills.builtin.temperature import SetTemperatureSkill

    ctx.skill_registry._skills["set_temperature"] = SetTemperatureSkill()
    skill = CreateScheduleSkill()
    bad = await skill.run(
        CreateScheduleArgs(
            name="越界温度",
            skill="set_temperature",
            when="0 8 * * *",
            target="temp",
            temperature_c=35,
        ),
        ctx,
    )
    assert not bad.ok
    assert store.list_tasks() == []
    good = await skill.run(
        CreateScheduleArgs(
            name="合理温度",
            skill="set_temperature",
            when="0 8 * * *",
            target="temp",
            temperature_c=24.5,
        ),
        ctx,
    )
    assert good.ok, good.summary
    assert len(store.list_tasks()) == 1


def test_cli_schedule_approve_revokes_when_estop_cycles_during_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """批准期间急停后已复位：闩锁看似未生效，但代次已前进，批准仍必须撤销。"""
    db_path = tmp_path / "schedules.db"
    cfg = _temp_config(tmp_path, scheduler_db=db_path)
    store = ScheduleStore(db_path, timezone="Asia/Shanghai")
    task_id = _create_task(store)
    original = ScheduleStore.approve_task

    def approve_then_cycle(self: ScheduleStore, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        state = SqliteEstopState(Path(self.path).parent / "estop_state.db")
        state.latch(utcnow())
        state.reset()
        return result

    monkeypatch.setattr(ScheduleStore, "approve_task", approve_then_cycle)

    code = cli.main(["schedule", "approve", task_id, "--config", str(cfg)])

    assert code == 1
    assert "急停" in capsys.readouterr().err
    after = store.get_task(task_id)
    assert after is not None
    assert after.approval_status is ApprovalStatus.NEEDS_REAPPROVAL
    assert store.get_write_grant(task_id) is None


def test_cli_schedule_audit_failure_is_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "schedules.db"
    cfg = _temp_config(tmp_path, scheduler_db=db_path)
    store = ScheduleStore(db_path, timezone="Asia/Shanghai")
    approve_id = _create_task(store)
    cancel_id = _create_task(store)

    monkeypatch.setattr(AuditLog, "record_event", lambda *a, **k: False)

    code = cli.main(["schedule", "approve", approve_id, "--config", str(cfg)])
    err = capsys.readouterr().err
    assert code == 1
    assert "审计降级" in err

    code = cli.main(["schedule", "cancel", cancel_id, "--config", str(cfg)])
    err = capsys.readouterr().err
    assert code == 1
    assert "审计降级" in err
    cancelled = store.get_task(cancel_id)
    assert cancelled is not None and cancelled.approval_status is ApprovalStatus.REVOKED


def test_cli_schedule_sqlite_error_is_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "schedules.db"
    cfg = _temp_config(tmp_path, scheduler_db=db_path)
    store = ScheduleStore(db_path, timezone="Asia/Shanghai")
    task_id = _create_task(store)

    def boom(self: ScheduleStore, *args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ScheduleStore, "approve_task", boom)

    code = cli.main(["schedule", "approve", task_id, "--config", str(cfg)])

    err = capsys.readouterr().err
    assert code == 1
    assert "操作失败" in err
    assert "Traceback" not in err


# --------------------------------------------------------------------------- #
# 7. 下次执行时间按任务时区展示（Skill 摘要与 CLI）
# --------------------------------------------------------------------------- #


def test_cli_schedule_shows_local_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "schedules.db"
    cfg = _temp_config(tmp_path, scheduler_db=db_path)
    store = ScheduleStore(db_path, timezone="Asia/Shanghai")
    task_id = _create_task(store, when="0 8 * * *")

    assert cli.main(["schedule", "list", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "T08:00:00+08:00" in out
    assert "T00:00:00+00:00" not in out

    assert cli.main(["schedule", "approve", task_id, "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "T08:00:00+08:00" in out


async def test_schedule_skill_summaries_show_local_time(tmp_path: Path) -> None:
    ctx, store = _schedule_ctx(tmp_path, copy.deepcopy(PROFILE), {
        "signals": {"light": {"device": "board", "point": "r1"}}
    })
    created = await CreateScheduleSkill().run(
        CreateScheduleArgs(
            name="每天八点开灯",
            skill="set_switch",
            when="0 8 * * *",
            target="light",
            on=True,
        ),
        ctx,
    )
    assert created.ok, created.summary
    assert "T08:00:00+08:00" in created.summary
    assert created.data["next_runs"][0].endswith("T08:00:00+08:00")

    listed = await ListSchedulesSkill().run(ListSchedulesArgs(), ctx)
    assert listed.ok
    assert "T08:00:00+08:00" in listed.summary
    assert "T00:00:00+00:00" not in listed.summary


# --------------------------------------------------------------------------- #
# 8. query_history(kind=sessions/session, hours=...) 时间窗过滤
# --------------------------------------------------------------------------- #


class _HistoryFake:
    def __init__(self) -> None:
        now = utcnow()
        self.old = now - timedelta(hours=5)
        self.new = now - timedelta(minutes=5)
        self._sessions = [
            ChatSessionSummary(
                session_id="s-new",
                title="新会话",
                created_at=self.new,
                updated_at=self.new,
                provider="fake",
                model="m",
                message_count=1,
            ),
            ChatSessionSummary(
                session_id="s-old",
                title="旧会话",
                created_at=self.old,
                updated_at=self.old,
                provider="fake",
                model="m",
                message_count=1,
            ),
        ]
        self._record = ChatSessionView(
            session_id="s-new",
            title="新会话",
            created_at=self.old,
            updated_at=self.new,
            provider="fake",
            model="m",
            messages=[
                ChatEntry(role="user", text="很久以前的消息", ts=self.old),
                ChatEntry(role="assistant", text="刚刚的消息", ts=self.new),
            ],
        )

    def list_sessions(self, limit: int = 30) -> list[ChatSessionSummary]:
        return self._sessions[:limit]

    def load_session(self, session_id: str) -> ChatSessionView | None:
        return self._record if session_id == "s-new" else None


async def test_query_history_hours_filters_sessions_and_messages() -> None:
    gateway, registry, _ = make_rig()
    fake = _HistoryFake()
    ctx = make_context(gateway, registry, history=fake)

    sessions = await QueryHistorySkill().run(
        QueryHistoryArgs(kind="sessions", hours=1), ctx
    )
    assert sessions.ok
    assert [item["session_id"] for item in sessions.data["sessions"]] == ["s-new"]
    assert "s-old" not in sessions.summary
    assert "最近 1 小时" in sessions.summary

    session = await QueryHistorySkill().run(
        QueryHistoryArgs(kind="session", session_id="s-new", hours=1), ctx
    )
    assert session.ok
    assert "刚刚的消息" in session.summary
    assert "很久以前的消息" not in session.summary
    assert len(session.data["messages"]) == 1


# --------------------------------------------------------------------------- #
# 9. Skill 内 SQLite 调用不阻塞事件循环
# --------------------------------------------------------------------------- #


async def test_query_history_does_not_block_event_loop() -> None:
    gate = threading.Event()
    entered = threading.Event()

    class _SlowCatalog:
        def list_sessions(self, limit: int = 30) -> list[Any]:
            entered.set()
            gate.wait(timeout=5)
            return []

    gateway, registry, _ = make_rig()
    ctx = make_context(gateway, registry, history=_SlowCatalog())
    task = asyncio.create_task(
        QueryHistorySkill().run(QueryHistoryArgs(kind="sessions"), ctx)
    )
    await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), timeout=2)
    # 工作线程阻塞期间事件循环必须还能继续调度其它协程。
    await asyncio.wait_for(asyncio.sleep(0.02), timeout=0.5)
    assert not task.done()
    gate.set()
    result = await asyncio.wait_for(task, timeout=2)
    assert result.ok


async def test_list_schedules_does_not_block_event_loop() -> None:
    gate = threading.Event()
    entered = threading.Event()

    class _SlowStore:
        def list_tasks(self, *, include_disabled: bool = True, limit: int = 100):
            entered.set()
            gate.wait(timeout=5)
            return []

    gateway, registry, _ = make_rig()
    ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        make_resolver(registry),
        schedules=_SlowStore(),
        session_id="test",
    )
    task = asyncio.create_task(ListSchedulesSkill().run(ListSchedulesArgs(), ctx))
    await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), timeout=2)
    await asyncio.wait_for(asyncio.sleep(0.02), timeout=0.5)
    assert not task.done()
    gate.set()
    result = await asyncio.wait_for(task, timeout=2)
    assert result.ok


# --------------------------------------------------------------------------- #
# 10. Skill 参数模型拒绝 bool/str 静默强转
# --------------------------------------------------------------------------- #


def test_skill_arg_models_reject_lax_coercions() -> None:
    with pytest.raises(ValidationError):
        SetLevelArgs(target="x", percent=True)
    with pytest.raises(ValidationError):
        SetLevelArgs(target="x", percent="50")
    assert SetLevelArgs(target="x", percent=50).percent == 50.0

    with pytest.raises(ValidationError):
        SetSwitchArgs(target="x", on="off")
    with pytest.raises(ValidationError):
        SetSwitchArgs(target="x", on=1)
    assert SetSwitchArgs(target="x", on=True).on is True

    with pytest.raises(ValidationError):
        SetTemperatureArgs(target="x", temperature_c=True)
    with pytest.raises(ValidationError):
        SetTemperatureArgs(target="x", temperature_c="25")
    assert SetTemperatureArgs(target="x", temperature_c=25).temperature_c == 25.0

    with pytest.raises(ValidationError):
        CreateScheduleArgs(
            name="x", skill="set_temperature", when="0 8 * * *", temperature_c=True
        )
    with pytest.raises(ValidationError):
        CreateScheduleArgs(
            name="x", skill="set_level", when="0 8 * * *", percent="50"
        )
    with pytest.raises(ValidationError):
        CreateScheduleArgs(
            name="x", skill="set_switch", when="0 8 * * *", on="true"
        )
    with pytest.raises(ValidationError):
        CreateScheduleArgs(
            name="x", skill="set_switch", when="0 8 * * *", catch_up_grace_min=True
        )

    with pytest.raises(ValidationError):
        QueryHistoryArgs(kind="energy", hours=True)
    with pytest.raises(ValidationError):
        QueryHistoryArgs(kind="energy", hours="1")
    with pytest.raises(ValidationError):
        QueryHistoryArgs(kind="energy", limit=True)
    assert QueryHistoryArgs(kind="energy", hours=1).hours == 1.0

    with pytest.raises(ValidationError):
        CancelScheduleArgs(task_id="x", confirm="false")
    with pytest.raises(ValidationError):
        UpdateHistoryArgs(action="delete_session", session_id="s", confirm="true")


# --------------------------------------------------------------------------- #
# 11. --no-verify 只属于 set/chat
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "argv",
    [
        ["stop", "--no-verify"],
        ["serve", "--no-verify"],
        ["devices", "--no-verify"],
        ["read", "d", "p", "--no-verify"],
        ["selftest", "--no-verify"],
        ["models", "--no-verify"],
        ["policy", "check", "--no-verify"],
        ["schedule", "list", "--no-verify"],
        ["audit", "--no-verify"],
    ],
)
def test_no_verify_rejected_for_other_commands(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli._build_parser().parse_args(argv)
    assert excinfo.value.code == 2


def test_no_verify_accepted_for_set_and_chat() -> None:
    parser = cli._build_parser()
    assert parser.parse_args(["set", "d", "p", "1", "--no-verify"]).no_verify is True
    assert parser.parse_args(["chat", "--no-verify"]).no_verify is True


# --------------------------------------------------------------------------- #
# 12. CLI 先校验设备/点位与参数，再连接运行时；异常路径也 stop()
# --------------------------------------------------------------------------- #


class _FakeRegistry:
    def __init__(self, *, reject: bool = False) -> None:
        self.reject = reject

    def get(self, device_id: str) -> Any:
        raise ProfileError(f"没有设备 {device_id!r}")

    def describe(self) -> str:
        return "devices-ok"


class _FakeRuntime:
    def __init__(self, *, reject_get: bool = False, estop_error: bool = False) -> None:
        self.registry = _FakeRegistry(reject=reject_get)
        self.started = False
        self.stopped = False
        self.estop_error = estop_error

        class _Gateway:
            async def emergency_stop(inner, **kwargs: Any) -> Any:
                raise RuntimeError("boom")

        self.gateway = _Gateway()

    async def start(self, *, prewarm: bool = True) -> dict[str, str | None]:
        self.started = True
        return {}

    async def stop(self) -> None:
        self.stopped = True


def test_cli_devices_does_not_start_runtime(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeRuntime()

    async def forbidden_start(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("devices 不应连接/启动运行时")

    fake.start = forbidden_start  # type: ignore[method-assign]
    monkeypatch.setattr(cli, "build_runtime", lambda *a, **k: fake)

    assert cli.main(["devices", "--config", "x"]) == 0
    assert "devices-ok" in capsys.readouterr().out


def test_cli_read_set_reject_unknown_device_before_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (
        ["read", "typo", "pt", "--config", "x"],
        ["set", "typo", "pt", "1", "--config", "x"],
    ):
        fake = _FakeRuntime(reject_get=True)
        monkeypatch.setattr(
            cli, "build_runtime", lambda *a, _fake=fake, **k: _fake
        )
        assert cli.main(argv) == 2
        assert fake.started is False
        assert "配置错误" in capsys.readouterr().err


def test_cli_stop_stops_runtime_in_finally_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeRuntime(estop_error=True)
    monkeypatch.setattr(cli, "build_runtime", lambda *a, **k: fake)

    with pytest.raises(RuntimeError, match="boom"):
        cli.main(["stop", "--config", "x"])
    assert fake.started is True
    assert fake.stopped is True


# --------------------------------------------------------------------------- #
# 13. CLI 数值解析按 dtype 归一化 & 拒绝超范围大整数
# --------------------------------------------------------------------------- #


def test_cli_parse_value_normalizes_by_dtype_and_rejects_huge_int() -> None:
    uint_spec = PointSpec(
        name="p",
        kind=PointKind.HOLDING_REGISTER,
        address=0,
        dtype=DataType.UINT16,
        scale=0.1,
        min_value=18,
        max_value=28,
    )
    from_int = cli._parse_value("26", uint_spec)
    from_float = cli._parse_value("26.0", uint_spec)
    assert from_int == from_float == 26
    assert isinstance(from_int, int) and isinstance(from_float, int)

    f32_spec = PointSpec(
        name="p", kind=PointKind.HOLDING_REGISTER, address=0, dtype=DataType.FLOAT32
    )
    a = cli._parse_value("26", f32_spec)
    b = cli._parse_value("26.0", f32_spec)
    assert a == b == 26.0
    assert isinstance(a, float) and isinstance(b, float)

    with pytest.raises(ProfileError):
        cli._parse_value("9" * 400, uint_spec)
    with pytest.raises(ProfileError):
        cli._parse_value("nan", f32_spec)
    with pytest.raises(ProfileError):
        cli._parse_value("1e400", f32_spec)


# --------------------------------------------------------------------------- #
# 14. EmergencyStopSkill：未知设备不抛异常、不置位闩锁；actor 透传
# --------------------------------------------------------------------------- #


async def test_emergency_skill_unknown_device_is_failure_without_latch() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    result = await EmergencyStopSkill().run(
        EmergencyStopArgs(device_id="typo"), ctx
    )

    assert not result.ok
    assert "typo" in result.summary
    assert not gateway.halted
    assert len(gateway.audit) == 0


async def test_emergency_skill_device_without_outputs_is_failure_without_latch() -> None:
    profile = copy.deepcopy(PROFILE)
    for point in profile["points"].values():
        point["emergency_stop"] = False
    gateway, registry, _ = make_rig(profile=profile)
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    result = await EmergencyStopSkill().run(
        EmergencyStopArgs(device_id="board"), ctx
    )

    assert not result.ok
    assert "没有可急停" in result.summary
    assert not gateway.halted
    assert len(gateway.audit) == 0


async def test_emergency_skill_uses_caller_actor() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        make_resolver(registry),
        session_id="test",
        actor="cli:estop-test",
    )

    result = await EmergencyStopSkill().run(EmergencyStopArgs(), ctx)

    assert result.ok
    assert result.receipts and all(
        receipt.status is ReceiptStatus.APPLIED for receipt in result.receipts
    )
    records = list(gateway.audit)
    assert records and all(record.actor == "cli:estop-test" for record in records)


# --------------------------------------------------------------------------- #
# 15. 收口：CLI 兜底校验异常；`stop` 跳过急停前的同步调度库初始化
# --------------------------------------------------------------------------- #


def test_cli_main_turns_validation_error_into_config_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    error = ValidationError.from_exception_data(
        "DeviceCommand",
        [{"type": "missing", "loc": ("value",), "input": {}}],
    )

    async def boom(args: argparse.Namespace) -> int:
        raise error

    monkeypatch.setattr(cli, "_dispatch", boom)
    code = cli.main(["devices", "--config", "x"])
    assert code == 2
    assert "配置错误" in capsys.readouterr().err


def test_cli_stop_builds_runtime_without_scheduler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    fake = _FakeRuntime(estop_error=True)

    def fake_build(*args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake

    monkeypatch.setattr(cli, "build_runtime", fake_build)
    with pytest.raises(RuntimeError, match="boom"):
        cli.main(["stop", "--config", "x"])
    assert captured.get("include_scheduler") is False
    assert captured.get("verify_readback") is True


def test_build_runtime_include_scheduler_false_skips_store_creation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "schedules.db"
    cfg = _temp_config(tmp_path, scheduler_db=db_path)
    rt = build_runtime(
        cfg, factory=MockTransportFactory(), include_scheduler=False
    )
    try:
        assert rt.scheduler_store is None
        assert not db_path.exists(), "急停路径不应在置位闩锁前同步初始化调度库"
        # 共享急停状态仍独立配置，跨进程代次作废不依赖调度库在线。
        assert rt.gateway._shared_estop is not None  # noqa: SLF001
    finally:
        asyncio.run(rt.stop())
