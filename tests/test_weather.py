"""天气读取、规则计算与温度设定 Skill（全离线，不访问外网）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from switchboard.config import build_runtime
from switchboard.devices.resolver import DeviceResolver, SignalConfig
from switchboard.errors import WeatherError
from switchboard.models import DeviceCommand, ReceiptStatus, RiskLevel
from switchboard.policy.engine import PolicyConfig
from switchboard.settings import (
    AuditSettings,
    HistorySettings,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
)
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.temperature import (
    ApplyWeatherSetpointArgs,
    ApplyWeatherSetpointSkill,
    GetWeatherArgs,
    GetWeatherSkill,
    SetTemperatureArgs,
    SetTemperatureSkill,
)
from switchboard.transport.mock import MockTransportFactory
from switchboard.weather.config import (
    WeatherConfig,
    WeatherProviderKind,
    WeatherRule,
    WeatherSnapshot,
    load_weather_config,
)
from switchboard.weather.service import (
    MockWeatherProvider,
    WeatherProvider,
    WeatherService,
    compute_target_c,
    parse_open_meteo,
)
from tests.support import make_rig

NOW = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)  # 北京时间 08:00

TEMP_PROFILE = {
    "id": "board",
    "transport": {
        "kind": "mock",
        "initial": {
            "temp": 24.0,
            "temp_sensor": 22.0,
            "temp_hi": 26.0,
        },
    },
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
        },
        "temp_hi": {
            "kind": "holding_register",
            "address": 11,
            "dtype": "uint16",
            "scale": 0.1,
            "unit": "°C",
            "label": "高温设定",
            "writable": True,
            "min_value": 18,
            "max_value": 28,
            "min_interval": "100ms",
        },
        "temp_sensor": {
            "kind": "input_register",
            "address": 0,
            "dtype": "uint16",
            "scale": 0.1,
            "unit": "°C",
            "label": "送风温度",
            "writable": False,
        },
    },
}

TEMP_SIGNALS = {
    "signals": {
        "supply_temp_setpoint": {
            "device": "board",
            "point": "temp",
            "label": "送风温度设定",
        },
        "supply_temp_hi_setpoint": {
            "device": "board",
            "point": "temp_hi",
            "label": "高温设定",
        },
        "supply_temp_sensor": {
            "device": "board",
            "point": "temp_sensor",
            "label": "送风温度读数",
        },
    }
}


def _weather_config(**overrides: Any) -> WeatherConfig:
    base = load_weather_config("config/weather.yaml")
    assert base is not None
    updates: dict[str, Any] = {
        "provider": base.provider.model_copy(
            update={"kind": WeatherProviderKind.MOCK}
        ),
        "target_signal": "supply_temp_setpoint",
        "cache_ttl_s": 600,
        "max_age_s": 21600,
    }
    updates.update(overrides)
    return base.model_copy(update=updates)


def _temp_context(
    *,
    weather: WeatherService | None,
    temp_initial: float = 24.0,
    temp_hi_initial: float = 26.0,
    rules_extra: list[dict[str, Any]] | None = None,
):
    policy = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "R-temp",
                    "type": "range",
                    "device": "board",
                    "points": ["temp", "temp_hi"],
                    "min": 18,
                    "max": 28,
                },
                *(rules_extra or []),
            ]
        }
    )
    profile = {
        **TEMP_PROFILE,
        "transport": {
            "kind": "mock",
            "initial": {
                **TEMP_PROFILE["transport"]["initial"],
                "temp": temp_initial,
                "temp_hi": temp_hi_initial,
            },
        },
    }
    gateway, registry, _ = make_rig(profile=profile, policy_config=policy)
    resolver = DeviceResolver(SignalConfig.model_validate(TEMP_SIGNALS), registry)
    ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        resolver,
        weather=weather,
        session_id="test",
    )
    return gateway, registry, ctx


class FailingProvider(WeatherProvider):
    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        raise WeatherError("模拟上游失败")


class CountingProvider(WeatherProvider):
    def __init__(self, *, fail_after: int | None = None) -> None:
        self.calls = 0
        self.fail_after = fail_after
        self._mock = MockWeatherProvider()

    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise WeatherError("模拟上游失败")
        return await self._mock.fetch(config, now)


def test_shipped_weather_config_is_ningbo_haishu_mock_free() -> None:
    config = load_weather_config("config/weather.yaml")
    assert config is not None
    assert config.location_name == "宁波市海曙区"
    assert config.timezone == "Asia/Shanghai"
    assert config.provider.kind is WeatherProviderKind.OPEN_METEO
    assert config.provider.latitude == pytest.approx(29.859)
    assert config.provider.longitude == pytest.approx(121.551)
    assert config.target_signal == "fresh_air_unit_1_temp_setpoint"
    decision = compute_target_c(
        WeatherSnapshot(
            location_name=config.location_name,
            temperature_c=28,
            today_max_c=31,
            today_min_c=24,
            forecast_date=NOW.date(),
            fetched_at=NOW,
            source="test",
        ),
        config,
    )
    assert decision.target_c == 26.0
    assert not decision.clamped


def test_parse_open_meteo_extracts_current_and_daily_values() -> None:
    config = load_weather_config("config/weather.yaml")
    assert config is not None
    payload = {
        "current": {
            "temperature_2m": 27.4,
            "relative_humidity_2m": 68,
            "apparent_temperature": 30.1,
            "weather_code": 1,
        },
        "daily": {
            "time": ["2026-12-15"],
            "temperature_2m_max": [33.2],
            "temperature_2m_min": [23.8],
        },
    }
    snap = parse_open_meteo(payload, config, now=NOW)
    assert snap.temperature_c == 27.4
    assert snap.feels_like_c == 30.1
    assert snap.humidity_percent == 68
    assert snap.today_max_c == 33.2
    assert snap.today_min_c == 23.8
    assert snap.forecast_date.isoformat() == "2026-12-15"
    assert snap.source.startswith("open_meteo@29.859N,121.551E")
    assert snap.condition == "多云"


@pytest.mark.parametrize(
    "payload",
    [
        "not a dict",
        {"current": {}, "daily": {}},
        {
            "current": {"temperature_2m": 20},
            "daily": {"time": ["2026-12-15"], "temperature_2m_max": [], "temperature_2m_min": [1]},
        },
        {
            "current": {"temperature_2m": float("nan")},
            "daily": {"time": ["2026-12-15"], "temperature_2m_max": [1], "temperature_2m_min": [1]},
        },
        {
            "current": {"temperature_2m": 20},
            "daily": {"time": ["bad-date"], "temperature_2m_max": [1], "temperature_2m_min": [1]},
        },
    ],
)
def test_parse_open_meteo_rejects_bad_shapes(payload: Any) -> None:
    config = load_weather_config("config/weather.yaml")
    assert config is not None
    with pytest.raises(WeatherError):
        parse_open_meteo(payload, config, now=NOW)


def test_target_rules_thresholds_default_and_clamp() -> None:
    config = _weather_config()
    base = WeatherSnapshot(
        location_name="宁波市海曙区",
        temperature_c=20,
        today_max_c=35,
        today_min_c=20,
        forecast_date=NOW.date(),
        fetched_at=NOW,
        source="test",
    )
    assert compute_target_c(base.model_copy(update={"today_max_c": 30}), config).target_c == 26
    assert compute_target_c(base.model_copy(update={"today_max_c": 29.9}), config).target_c == 24
    assert compute_target_c(base.model_copy(update={"today_max_c": 9.9}), config).target_c == 22
    clamped = _weather_config(
        rules=[WeatherRule(min_outdoor_c=30, target_c=28)],
        default_target_c=18,
        max_target_c=27,
    )
    decision = compute_target_c(base, clamped)
    assert decision.target_c == 27
    assert decision.clamped
    with pytest.raises(WeatherError):
        compute_target_c(base.model_copy(update={"today_max_c": 90}), config)


async def test_weather_service_caches_and_falls_back_within_max_age() -> None:
    config = _weather_config()
    clock = {"now": NOW}
    provider = CountingProvider(fail_after=1)
    service = WeatherService(config, provider, now=lambda: clock["now"])

    first = await service.get_weather()
    assert provider.calls == 1
    assert first.cached is False
    # TTL 内直接命中缓存，不访问上游
    clock["now"] = NOW + timedelta(seconds=120)
    cached = await service.get_weather()
    assert provider.calls == 1
    assert cached.cached is True
    # 超过 TTL 后上游失败：使用 max_age 内缓存
    clock["now"] = NOW + timedelta(minutes=20)
    fallback = await service.get_weather()
    assert provider.calls == 2
    assert fallback.cached is True
    assert fallback.today_max_c == 31.0
    # 超过 max_age 后上游仍失败：必须报错，不能猜温度
    clock["now"] = NOW + timedelta(hours=7)
    with pytest.raises(WeatherError):
        await service.get_weather()
    # 跨天后，即使缓存还在 max_age 内也不能用于今天
    clock["now"] = NOW + timedelta(days=1)
    with pytest.raises(WeatherError):
        await service.get_weather()


async def test_weather_service_without_cache_fails_closed() -> None:
    service = WeatherService(_weather_config(), FailingProvider(), now=lambda: NOW)
    with pytest.raises(WeatherError):
        await service.get_weather()


async def test_get_weather_skill_returns_timestamp_and_source() -> None:
    service = WeatherService(
        _weather_config(), CountingProvider(), now=lambda: NOW
    )
    _, registry, ctx = _temp_context(weather=service)
    await registry.connect_all()
    result = await GetWeatherSkill().run(GetWeatherArgs(), ctx)
    assert result.ok
    assert "宁波市海曙区" in result.summary
    assert "2026-12-15T00:00:00+00:00" in result.summary
    assert result.data["source"] == "mock"
    assert result.data["today_max_c"] == 31.0


async def test_apply_weather_setpoint_writes_26_and_skips_within_deadband() -> None:
    config = _weather_config()
    service = WeatherService(config, CountingProvider(), now=lambda: NOW)
    gateway, registry, ctx = _temp_context(weather=service)
    await registry.connect_all()
    before = len(gateway.audit.recent(100))

    first = await ApplyWeatherSetpointSkill().run(ApplyWeatherSetpointArgs(), ctx)
    assert first.ok, first.summary
    assert first.data["target_c"] == 26.0
    assert first.data["skipped"] is False
    assert first.receipts[0].verified is True
    reading = await gateway.read("board", "temp")
    assert float(reading.value) == 26.0
    assert "宁波市海曙区" in first.summary
    assert "26" in first.summary
    # 写入审计仍由网关产生，且命令理由记录了天气依据
    records = [r for r in gateway.audit.recent(100) if r.kind == "command"]
    assert len(records) == before + 1
    assert "按天气调温" in records[-1].reason
    assert "宁波市海曙区" in records[-1].reason
    assert len(gateway.audit.recent(100)) == before + 1

    second = await ApplyWeatherSetpointSkill().run(ApplyWeatherSetpointArgs(), ctx)
    assert second.ok
    assert second.data["skipped"] is True
    assert second.receipts == []
    assert len(gateway.audit.recent(100)) == before + 1


async def test_apply_weather_setpoint_adjusts_multiple_targets_with_deadband() -> None:
    config = _weather_config(
        target_signals=["supply_temp_setpoint", "supply_temp_hi_setpoint"]
    )
    assert config.effective_target_signals == (
        "supply_temp_setpoint",
        "supply_temp_hi_setpoint",
    )
    service = WeatherService(config, CountingProvider(), now=lambda: NOW)
    gateway, registry, ctx = _temp_context(
        weather=service, temp_initial=24.0, temp_hi_initial=24.0
    )
    await registry.connect_all()
    before = len(gateway.audit.recent(100))

    first = await ApplyWeatherSetpointSkill().run(ApplyWeatherSetpointArgs(), ctx)
    assert first.ok, first.summary
    assert first.data["target_c"] == 26.0
    assert first.data["signals"] == [
        "supply_temp_setpoint",
        "supply_temp_hi_setpoint",
    ]
    assert first.data["skipped"] is False
    assert len(first.receipts) == 2
    assert all(receipt.verified for receipt in first.receipts)
    assert float((await gateway.read("board", "temp")).value) == 26.0
    assert float((await gateway.read("board", "temp_hi")).value) == 26.0
    records = [r for r in gateway.audit.recent(100) if r.kind == "command"]
    assert len(records) == before + 2

    second = await ApplyWeatherSetpointSkill().run(ApplyWeatherSetpointArgs(), ctx)
    assert second.ok
    assert second.data["skipped"] is True
    assert second.receipts == []
    assert "全部 2 台" in second.summary


async def test_apply_weather_setpoint_skips_only_targets_within_deadband() -> None:
    config = _weather_config(
        target_signals=["supply_temp_setpoint", "supply_temp_hi_setpoint"]
    )
    service = WeatherService(config, CountingProvider(), now=lambda: NOW)
    # temp_hi 初值 26.0 已经等于目标 26.0，应在死区内跳过；temp 仍从 24 调至 26
    gateway, registry, ctx = _temp_context(
        weather=service, temp_initial=24.0, temp_hi_initial=26.0
    )
    await registry.connect_all()

    result = await ApplyWeatherSetpointSkill().run(ApplyWeatherSetpointArgs(), ctx)
    assert result.ok, result.summary
    assert len(result.receipts) == 1
    assert result.receipts[0].point == "temp"
    assert result.data["written_signals"] == ["supply_temp_setpoint"]
    assert len(result.data["skipped_targets"]) == 1
    assert "跳过" in result.summary
    assert float((await gateway.read("board", "temp")).value) == 26.0
    assert float((await gateway.read("board", "temp_hi")).value) == 26.0


def test_weather_config_target_signals_validation() -> None:
    base = load_weather_config("config/weather.yaml")
    assert base is not None
    assert base.effective_target_signals == (
        "fresh_air_unit_1_temp_setpoint",
        "fresh_air_unit_2_temp_setpoint",
        "ahu_1_temp_setpoint",
        "ahu_2_temp_setpoint",
    )
    with pytest.raises(ValueError, match="必须包含 target_signal"):
        WeatherConfig.model_validate(
            {
                "location_name": "x",
                "target_signal": "a",
                "target_signals": ["b"],
                "default_target_c": 22,
            }
        )
    with pytest.raises(ValueError, match="重复"):
        WeatherConfig.model_validate(
            {
                "location_name": "x",
                "target_signal": "a",
                "target_signals": ["a", "a"],
                "default_target_c": 22,
            }
        )
    single = WeatherConfig.model_validate(
        {
            "location_name": "x",
            "target_signal": "a",
            "default_target_c": 22,
        }
    )
    assert single.effective_target_signals == ("a",)


async def test_apply_weather_setpoint_does_not_write_on_weather_failure() -> None:
    service = WeatherService(_weather_config(), FailingProvider(), now=lambda: NOW)
    gateway, registry, ctx = _temp_context(weather=service)
    await registry.connect_all()
    result = await ApplyWeatherSetpointSkill().run(ApplyWeatherSetpointArgs(), ctx)
    assert not result.ok
    assert "未写入" in result.summary
    assert result.receipts == []
    reading = await gateway.read("board", "temp")
    assert float(reading.value) == 24.0


async def test_apply_weather_setpoint_respects_gateway_range_policy() -> None:
    # 规则算出 26，但现场策略把上限收紧到 25：网关必须拒绝
    config = _weather_config()
    service = WeatherService(config, CountingProvider(), now=lambda: NOW)
    gateway, registry, ctx = _temp_context(
        weather=service,
        rules_extra=[
            {
                "id": "R-tight",
                "type": "range",
                "device": "board",
                "points": ["temp"],
                "min": 18,
                "max": 25,
            }
        ],
    )
    await registry.connect_all()
    result = await ApplyWeatherSetpointSkill().run(ApplyWeatherSetpointArgs(), ctx)
    assert not result.ok
    assert result.receipts[0].status.value == "rejected"
    reading = await gateway.read("board", "temp")
    assert float(reading.value) == 24.0


async def test_set_temperature_skill_only_accepts_writable_temperature_setpoints() -> None:
    _, registry, ctx = _temp_context(weather=None)
    await registry.connect_all()

    bad_sensor = await SetTemperatureSkill().run(
        SetTemperatureArgs(target="supply_temp_sensor", temperature_c=25), ctx
    )
    assert not bad_sensor.ok
    assert "只读" in bad_sensor.summary

    too_hot = await SetTemperatureSkill().run(
        SetTemperatureArgs(target="supply_temp_setpoint", temperature_c=40), ctx
    )
    assert not too_hot.ok
    assert too_hot.receipts[0].status.value == "rejected"

    ok = await SetTemperatureSkill().run(
        SetTemperatureArgs(target="supply_temp_hi_setpoint", temperature_c=27.5), ctx
    )
    assert ok.ok
    assert ok.receipts[0].verified is True
    reading = await ctx.gateway.read("board", "temp_hi")
    assert float(reading.value) == 27.5


async def test_shipped_config_wires_temperature_setpoint_weather_and_policy() -> None:
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        history=HistorySettings(enabled=False),
        server=ServerSettings(),
        # scheduler 用默认 disabled，避免测试读写仓库里的 schedules 目录
    )
    rt = build_runtime("config", factory=MockTransportFactory(), settings=settings)
    assert rt.weather is not None
    assert rt.weather.config.location_name == "宁波市海曙区"
    signal = rt.weather.config.target_signal
    assert signal == "fresh_air_unit_1_temp_setpoint"
    device, spec = rt.resolver.resolve(signal)
    assert (device.id, spec.name) == ("fresh_air_plant", "fresh_air_unit_1_temp_setpoint")
    assert spec.effective_writable and spec.unit == "°C"
    assert (spec.min_value, spec.max_value) == (18, 28)
    assert spec.emergency_stop is False
    assert rt.weather.config.effective_target_signals == (
        "fresh_air_unit_1_temp_setpoint",
        "fresh_air_unit_2_temp_setpoint",
        "ahu_1_temp_setpoint",
        "ahu_2_temp_setpoint",
    )
    for target in rt.weather.config.effective_target_signals:
        _, target_spec = rt.resolver.resolve(target)
        assert target_spec.effective_writable and target_spec.unit == "°C"
    await rt.start()

    # 通过真实 policy.yaml 校验：25℃ 放行、35℃ 被量程拒绝
    applied = await rt.gateway.write(
        DeviceCommand(
            device_id="fresh_air_plant",
            point="fresh_air_unit_1_temp_setpoint",
            value=25.0,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert applied.status is ReceiptStatus.APPLIED
    readback = await rt.gateway.read("fresh_air_plant", "fresh_air_unit_1_temp_setpoint")
    assert float(readback.value) == 25.0
    rejected = await rt.gateway.write(
        DeviceCommand(
            device_id="fresh_air_plant",
            point="fresh_air_unit_1_temp_setpoint",
            value=35.0,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert rejected.status is ReceiptStatus.REJECTED
    # 急停不会把这个温度设定点写成 0 或最小值（它是调节量，不是执行机构）
    receipts = await rt.gateway.emergency_stop(actor="test-estop")
    assert not any(r.point == "fresh_air_unit_1_temp_setpoint" for r in receipts)
    assert (
        await rt.gateway.read("fresh_air_plant", "fresh_air_unit_1_temp_setpoint")
    ).value == 25.0
    await rt.stop()


async def test_weather_skill_without_weather_config_fails_cleanly() -> None:
    _, registry, ctx = _temp_context(weather=None)
    await registry.connect_all()
    assert not (await GetWeatherSkill().run(GetWeatherArgs(), ctx)).ok
    assert not (
        await ApplyWeatherSetpointSkill().run(ApplyWeatherSetpointArgs(), ctx)
    ).ok
