"""功能补充用例：影子状态、SSE 广播器与内置 Skill 的输入/输出契约。"""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from switchboard.devices.profile import PointSpec
from switchboard.models import (
    CommandReceipt,
    DeviceCommand,
    PointReading,
    Quality,
    ReceiptStatus,
    RiskLevel,
)
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin._helpers import (
    describe_value,
    percent_to_engineering,
    summarize_receipts,
)
from switchboard.skills.builtin.emergency import EmergencyStopArgs, EmergencyStopSkill
from switchboard.skills.builtin.meter import (
    ListDevicesArgs,
    ListDevicesSkill,
    ReadMeterArgs,
    ReadMeterSkill,
)
from switchboard.skills.builtin.scene import SetSceneArgs, SetSceneSkill
from switchboard.skills.builtin.switch import (
    SetLevelArgs,
    SetLevelSkill,
    SetSwitchArgs,
    SetSwitchSkill,
)
from switchboard.skills.builtin.temperature import (
    GetWeatherArgs,
    GetWeatherSkill,
    SetTemperatureArgs,
)
from switchboard.state.poller import StatePoller
from switchboard.state.shadow import ShadowState
from switchboard.state.stream import ShadowBroadcaster
from switchboard.weather.config import WeatherConfig, WeatherSnapshot
from switchboard.weather.service import WeatherProvider, WeatherService
from tests.support import PROFILE, make_context, make_resolver, make_rig, scene_config

NOW = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)


def test_shadow_aged_snapshot_and_describe() -> None:
    clock = [1000.0]
    shadow = ShadowState(clock=lambda: clock[0])
    reading = PointReading(
        device_id="board",
        point="dim",
        value=40,
        unit="%",
        read_at=NOW,
        read_mono=1000.0,
    )
    shadow.update(reading)
    good = shadow.aged("board", "dim", timedelta(seconds=5), now=NOW)
    assert good is not None and good.quality is Quality.GOOD

    clock[0] = 1006.0
    stale = shadow.aged("board", "dim", timedelta(seconds=5), now=NOW)
    assert stale is not None and stale.quality is Quality.STALE
    assert shadow.aged("missing", "p", timedelta(seconds=5)) is None

    shadow.update(
        PointReading(
            device_id="board",
            point="err",
            value=1,
            quality=Quality.ERROR,
            read_at=NOW,
            read_mono=1000.0,
        )
    )
    error = shadow.aged("board", "err", timedelta(seconds=1), now=NOW)
    assert error is not None and error.quality is Quality.ERROR

    nested_clock = [1000.0]
    snapshot_shadow = ShadowState(clock=lambda: nested_clock[0])
    snapshot_shadow.update(reading)
    snapshot_shadow.update(
        PointReading(
            device_id="board",
            point="err",
            value=1,
            quality=Quality.ERROR,
            read_at=NOW,
            read_mono=1000.0,
        )
    )
    nested_clock[0] = 1006.0
    snapshot = snapshot_shadow.snapshot(now=NOW)
    assert snapshot[("board", "dim")].quality is Quality.STALE
    assert snapshot[("board", "err")].quality is Quality.ERROR
    fresh = snapshot_shadow.snapshot(
        {("board", "dim"): timedelta(seconds=10)}, now=NOW
    )
    assert fresh[("board", "dim")].quality is Quality.GOOD

    wall_shadow = ShadowState()
    wall_shadow.update(
        PointReading(
            device_id="board",
            point="dim",
            value=40,
            unit="%",
            read_at=NOW - timedelta(seconds=2),
        )
    )
    described = wall_shadow.describe(now=NOW)
    assert "board.dim = 40 % [good, 2.0s 前]" in described
    assert ShadowState().describe() == "（影子状态为空）"


def test_shadow_future_reading_stale_and_listener_dedupe() -> None:
    shadow = ShadowState()
    events: list[Any] = []
    shadow.add_listener(events.append)
    shadow.add_listener(events.append)  # 重复注册只保留一份
    future = PointReading(
        device_id="board",
        point="p",
        value=1,
        read_at=NOW + timedelta(seconds=10),
    )
    shadow.update(future)
    assert len(events) == 1
    aged = shadow.aged("board", "p", timedelta(seconds=5), now=NOW)
    assert aged is not None and aged.quality is Quality.STALE

    shadow.remove_listener(lambda _event: None)  # 未注册的回调静默忽略
    shadow.forget("unknown-device")
    assert len(events) == 1


def test_poller_validation_and_point_dedup() -> None:
    gateway, _, _ = make_rig()
    poller = StatePoller(
        gateway,
        [("board", "r1"), ("board", "r1"), ("board", "r2")],
        interval_s=0.5,
    )
    assert poller.points == (("board", "r1"), ("board", "r2"))
    assert poller.interval_s == 0.5
    assert not poller.running
    poller.pause()
    poller.resume()
    with pytest.raises(ValueError):
        StatePoller(gateway, [], interval_s=0)


async def test_broadcaster_validation_and_closed_stream() -> None:
    with pytest.raises(ValueError):
        ShadowBroadcaster(ShadowState(), queue_max=0)
    with pytest.raises(ValueError):
        ShadowBroadcaster(ShadowState(), heartbeat_s=0)

    broadcaster = ShadowBroadcaster(ShadowState())
    stream = broadcaster.stream()
    assert broadcaster.subscribers == 1
    await stream.aclose()
    assert broadcaster.subscribers == 0
    await stream.aclose()  # 幂等

    broadcaster.close()
    broadcaster.close()  # 幂等
    assert broadcaster.closed is True
    closed_stream = broadcaster.stream()
    with pytest.raises(StopAsyncIteration):
        await anext(closed_stream)
    assert broadcaster.subscribers == 0


def test_describe_value_and_summarize_receipts_statuses() -> None:
    assert describe_value(None) == "未知"
    assert describe_value(True) == "开"
    assert describe_value(False) == "关"
    assert describe_value(12) == "12"
    assert summarize_receipts([]) == (False, "没有产生任何命令。")

    def receipt(status: ReceiptStatus, **overrides: Any) -> CommandReceipt:
        values: dict[str, Any] = {
            "command_id": "c1",
            "status": status,
            "device_id": "board",
            "point": "r1",
            "requested": True,
            "final": None,
            "detail": "",
            "warning": "",
        }
        values.update(overrides)
        return CommandReceipt(**values)

    applied = receipt(ReceiptStatus.APPLIED, final=True)
    ok, text = summarize_receipts([applied], {"r1": "测试灯"})
    assert ok and "测试灯 → 开：成功，回读 开" in text

    pending = receipt(ReceiptStatus.CONFIRM_PENDING)
    assert summarize_receipts([pending]) == (
        False,
        "board.r1 → 开：需要二次确认（请在操作界面确认）。",
    )

    mismatch = receipt(ReceiptStatus.VERIFY_MISMATCH, warning="并发写入", detail="设备未变化")
    ok, text = summarize_receipts([mismatch])
    assert not ok and "执行后回读不一致 —— 并发写入" in text

    mismatch_fallback = receipt(ReceiptStatus.VERIFY_MISMATCH, detail="设备未变化")
    assert "执行后回读不一致 —— 设备未变化" in summarize_receipts([mismatch_fallback])[1]

    unverified = receipt(ReceiptStatus.UNVERIFIED, detail="回读失败")
    assert "写入已发出但回读未校验 —— 回读失败" in summarize_receipts([unverified])[1]

    rejected = receipt(ReceiptStatus.REJECTED, detail="超出量程")
    assert "被拒绝 —— 超出量程" in summarize_receipts([rejected])[1]

    failed = receipt(ReceiptStatus.FAILED, detail="写入失败")
    assert "执行失败 —— 写入失败" in summarize_receipts([failed])[1]

    ok, text = summarize_receipts([applied, rejected], {"r1": "测试灯"})
    assert not ok and "被拒绝" in text and "成功" in text


def test_percent_to_engineering_validation() -> None:
    percent = PointSpec.model_validate(
        {
            "name": "valve",
            "kind": "holding_register",
            "address": 0,
            "dtype": "uint16",
            "unit": "%",
            "min_value": 10,
            "max_value": 20,
        }
    )
    assert percent_to_engineering(percent, 0, name="valve") == 10.0
    assert percent_to_engineering(percent, 50, name="valve") == 15.0
    assert percent_to_engineering(percent, 100, name="valve") == 20.0

    bit = PointSpec.model_validate(
        {"name": "sw", "kind": "coil", "address": 0, "dtype": "bool"}
    )
    with pytest.raises(ValueError, match="开关量"):
        percent_to_engineering(bit, 50, name="sw")

    temp = PointSpec.model_validate(
        {
            "name": "t",
            "kind": "holding_register",
            "address": 0,
            "dtype": "uint16",
            "unit": "°C",
            "min_value": 18,
            "max_value": 28,
        }
    )
    with pytest.raises(ValueError, match="单位"):
        percent_to_engineering(temp, 50, name="t")

    no_range = PointSpec.model_validate(
        {
            "name": "v",
            "kind": "holding_register",
            "address": 0,
            "dtype": "uint16",
            "unit": "%",
        }
    )
    with pytest.raises(ValueError, match="量程"):
        percent_to_engineering(no_range, 50, name="v")


def test_skill_arg_models_reject_lax_coercions() -> None:
    with pytest.raises(ValidationError):
        SetSwitchArgs(target="light", on=1)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SetSwitchArgs(target="light", on="off")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SetLevelArgs(target="dimmer", percent=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SetLevelArgs(target="dimmer", percent="50")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SetLevelArgs(target="dimmer", percent=101)
    with pytest.raises(ValidationError):
        SetTemperatureArgs(target="temp", temperature_c=float("nan"))
    with pytest.raises(ValidationError):
        SetTemperatureArgs(target="temp", temperature_c="25")  # type: ignore[arg-type]


async def test_list_devices_skill_with_and_without_scenes() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry, scenes=scene_config())
    result = await ListDevicesSkill().run(ListDevicesArgs(), ctx)
    assert result.ok
    assert result.data["devices"] == ["board"]
    assert "light" in result.data["signals"]
    assert "away" in result.data["scenes"]
    assert "## 设备" in result.summary
    assert "## 信号" in result.summary
    assert "## 场景" in result.summary
    assert "离家" in result.summary

    plain_ctx = make_context(gateway, registry)
    plain = await ListDevicesSkill().run(ListDevicesArgs(), plain_ctx)
    assert plain.data["scenes"] == []
    assert "（未配置场景）" in plain.summary


async def test_read_meter_skill_validation_multi_and_degraded() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    empty = await ReadMeterSkill().run(ReadMeterArgs(targets=[]), ctx)
    assert not empty.ok and "targets 不能为空" in empty.summary
    unknown = await ReadMeterSkill().run(ReadMeterArgs(targets=["ghost"]), ctx)
    assert not unknown.ok and "没有叫" in unknown.summary

    result = await ReadMeterSkill().run(
        ReadMeterArgs(targets=["light", "dimmer"]), ctx
    )
    assert result.ok and result.data["degraded"] is False
    assert [item["signal"] for item in result.data["readings"]] == ["light", "dimmer"]
    for item in result.data["readings"]:
        assert {"signal", "value", "unit", "quality", "read_at"} <= set(item)
    assert "light = False" in result.summary

    factory.created[0].offline = True
    degraded = await ReadMeterSkill().run(ReadMeterArgs(targets=["light"]), ctx)
    assert degraded.ok and degraded.data["degraded"] is True
    assert "error" in degraded.summary


async def test_set_switch_and_set_level_skills_validate_targets() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    wrong_kind = await SetSwitchSkill().run(
        SetSwitchArgs(target="dimmer", on=True), ctx
    )
    assert not wrong_kind.ok and "数值量" in wrong_kind.summary
    unknown = await SetSwitchSkill().run(
        SetSwitchArgs(target="ghost", on=True), ctx
    )
    assert not unknown.ok and "没有叫" in unknown.summary

    switched = await SetSwitchSkill().run(
        SetSwitchArgs(target="light", on=True), ctx
    )
    assert switched.ok
    assert switched.data == {"signal": "light", "status": "applied"}
    assert gateway.shadow.get("board", "r1").value is True

    bad_level = await SetLevelSkill().run(
        SetLevelArgs(target="light", percent=50), ctx
    )
    assert not bad_level.ok and "开关量" in bad_level.summary
    unknown_level = await SetLevelSkill().run(
        SetLevelArgs(target="ghost", percent=50), ctx
    )
    assert not unknown_level.ok and "没有叫" in unknown_level.summary

    leveled = await SetLevelSkill().run(
        SetLevelArgs(target="dimmer", percent=30), ctx
    )
    assert leveled.ok and leveled.data["target"] == 30.0
    assert float(gateway.shadow.get("board", "dim").value) == 30.0


async def test_scene_skill_unknown_and_success_data() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry, scenes=scene_config())

    missing = await SetSceneSkill().run(SetSceneArgs(scene="missing"), ctx)
    assert not missing.ok
    assert "away" in missing.summary and "night" in missing.summary

    result = await SetSceneSkill().run(SetSceneArgs(scene="away"), ctx)
    assert result.ok
    assert result.data == {
        "scene": "away",
        "label": "离家",
        "applied": 2,
        "total": 2,
    }
    assert [receipt.point for receipt in result.receipts] == ["r1", "dim"]


async def test_emergency_stop_skill_rejects_unknown_and_stops_known_device() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    ghost = await EmergencyStopSkill().run(
        EmergencyStopArgs(device_id="ghost"), ctx
    )
    assert not ghost.ok and "没有设备" in ghost.summary
    assert gateway.estop_generation == 0

    result = await EmergencyStopSkill().run(
        EmergencyStopArgs(device_id="board", reason="测试急停"), ctx
    )
    assert result.ok
    assert result.data == {"total": 3, "failed": 0}
    assert all(receipt.emergency for receipt in result.receipts)
    assert gateway.estop_generation == 1


class _FixedWeatherProvider(WeatherProvider):
    def __init__(self, snapshot: WeatherSnapshot) -> None:
        self.snapshot = snapshot

    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        return self.snapshot


async def test_get_weather_skill_optional_fields_and_missing_service() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    no_weather = SkillContext(
        gateway, gateway.shadow, registry, make_resolver(registry)
    )
    missing = await GetWeatherSkill().run(GetWeatherArgs(), no_weather)
    assert not missing.ok and "未配置天气服务" in missing.summary

    config = WeatherConfig.model_validate(
        {
            "location_name": "测试地点",
            "target_signal": "temp_setpoint",
            "default_target_c": 22.0,
        }
    )
    snapshot = WeatherSnapshot(
        location_name="测试地点",
        temperature_c=20.0,
        feels_like_c=None,
        humidity_percent=None,
        today_max_c=25.0,
        today_min_c=15.0,
        weather_code=None,
        forecast_date=date(2026, 12, 17),
        fetched_at=NOW,
        source="test",
    )
    service = WeatherService(
        config, _FixedWeatherProvider(snapshot), now=lambda: NOW
    )
    ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        make_resolver(registry),
        weather=service,
        session_id="test",
    )
    result = await GetWeatherSkill().run(GetWeatherArgs(), ctx)
    assert result.ok
    assert "测试地点：未知，当前 20℃" in result.summary
    assert "体感" not in result.summary and "湿度" not in result.summary
    assert "数据来源：外部天气源" in result.summary
    assert "来源 test" not in result.summary
    assert result.data["source"] == "test"
    assert result.data["feels_like_c"] is None
    assert result.data["humidity_percent"] is None
    assert set(result.data) >= {
        "location",
        "temperature_c",
        "today_max_c",
        "today_min_c",
        "condition",
        "forecast_date",
        "fetched_at",
        "source",
        "cached",
    }


# --------------------------------------------------------------------------- #
# 最小变位间隔的有界等待重试（SkillContext）
# --------------------------------------------------------------------------- #


async def test_skill_write_waits_out_short_min_interval_and_retries() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)
    skill = SetSwitchSkill()

    first = await skill.run(SetSwitchArgs(target="light", on=True), ctx)
    assert first.ok

    started = asyncio.get_running_loop().time()
    second = await skill.run(SetSwitchArgs(target="light", on=False), ctx)
    elapsed = asyncio.get_running_loop().time() - started

    assert second.ok, second.summary
    assert second.receipts[0].status is ReceiptStatus.APPLIED
    assert gateway.shadow.get("board", "r1").value is False
    # 档案 min_interval=200ms：等待后重试，而不是立刻把拒绝丢给模型
    assert elapsed >= 0.18


async def test_skill_write_does_not_wait_for_long_min_interval() -> None:
    profile = copy.deepcopy(PROFILE)
    profile["points"]["r1"]["min_interval"] = "30s"
    gateway, registry, _ = make_rig(profile=profile)
    await registry.connect_all()
    ctx = make_context(gateway, registry)
    skill = SetSwitchSkill()

    first = await skill.run(SetSwitchArgs(target="light", on=True), ctx)
    assert first.ok

    started = asyncio.get_running_loop().time()
    second = await skill.run(SetSwitchArgs(target="light", on=False), ctx)
    elapsed = asyncio.get_running_loop().time() - started

    assert not second.ok
    assert second.receipts[0].status is ReceiptStatus.REJECTED
    assert second.receipts[0].decision is not None
    assert second.receipts[0].decision.rule_id == "min_interval"
    assert elapsed < 1.0, "超过等待上限的间隔不应阻塞工具调用"
    assert gateway.shadow.get("board", "r1").value is True


async def test_skill_write_many_retries_only_interval_rejected_commands() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    first = await ctx.write(
        DeviceCommand(device_id="board", point="r1", value=True, actor="test"),
        risk=RiskLevel.LOW,
    )
    assert first.ok

    commands = [
        DeviceCommand(device_id="board", point="r1", value=False, actor="test"),
        DeviceCommand(device_id="board", point="dim", value=30, actor="test"),
    ]
    receipts = await ctx.write_many(commands, risk=RiskLevel.LOW)

    assert all(receipt.status is ReceiptStatus.APPLIED for receipt in receipts)
    assert len({receipt.command_id for receipt in receipts}) == 2
    assert gateway.shadow.get("board", "r1").value is False
    assert gateway.shadow.get("board", "dim").value == 30
