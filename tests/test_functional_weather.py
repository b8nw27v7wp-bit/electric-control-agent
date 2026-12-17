"""功能补充用例：天气配置、Open-Meteo 解析、目标温度规则与缓存服务。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from switchboard.errors import WeatherError
from switchboard.weather.config import (
    MockWeatherValues,
    WeatherConfig,
    WeatherMetric,
    WeatherProviderConfig,
    WeatherProviderKind,
    WeatherSnapshot,
    condition_text,
    load_weather_config,
)
from switchboard.weather.service import (
    MockWeatherProvider,
    TargetDecision,
    WeatherProvider,
    WeatherService,
    build_weather_service,
    compute_target_c,
    format_coordinate,
    parse_open_meteo,
)

NOW = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)  # 北京时间 2026-12-15 08:00


def _config(**overrides: Any) -> WeatherConfig:
    base: dict[str, Any] = {
        "location_name": "测试地点",
        "target_signal": "temp_setpoint",
        "default_target_c": 22.0,
    }
    base.update(overrides)
    return WeatherConfig.model_validate(base)


def _snapshot(**overrides: Any) -> WeatherSnapshot:
    base: dict[str, Any] = {
        "location_name": "测试地点",
        "temperature_c": 21.0,
        "today_max_c": 30.0,
        "today_min_c": 15.0,
        "forecast_date": NOW.date(),
        "fetched_at": NOW,
        "source": "test",
    }
    base.update(overrides)
    return WeatherSnapshot.model_validate(base)


class CountingProvider(MockWeatherProvider):
    def __init__(self, *, fail_after: int | None = None) -> None:
        self.calls = 0
        self.fail_after = fail_after

    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise WeatherError("模拟上游失败")
        return await super().fetch(config, now)


class SnapshotProvider(WeatherProvider):
    def __init__(self, snapshot: WeatherSnapshot) -> None:
        self.snapshot = snapshot
        self.calls = 0

    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        self.calls += 1
        return self.snapshot


def test_weather_config_defaults_and_provider_defaults() -> None:
    config = _config()
    assert config.timezone == "Asia/Shanghai"
    assert config.cache_ttl_s == 600.0
    assert config.max_age_s == 21600.0
    assert config.metric is WeatherMetric.TODAY_MAX_C
    assert config.min_target_c == 18.0 and config.max_target_c == 28.0
    assert config.provider.kind is WeatherProviderKind.OPEN_METEO
    assert config.provider.latitude == pytest.approx(29.859)
    assert config.provider.longitude == pytest.approx(121.551)
    assert config.tz is not None


@pytest.mark.parametrize(
    "overrides",
    [
        {"cache_ttl_s": 601, "max_age_s": 600},
        {"min_target_c": 28, "max_target_c": 28, "default_target_c": 28},
        {"outdoor_min_c": 40, "outdoor_max_c": 30},
        {"default_target_c": 29},
        {"rules": [{"min_outdoor_c": 30, "target_c": 30}]},
        {
            "rules": [
                {"min_outdoor_c": 30, "target_c": 24},
                {"min_outdoor_c": 30, "target_c": 23},
            ]
        },
        {"timezone": "Mars/Olympus"},
        {"cache_ttl_s": float("nan")},
        {"deadband_c": -1},
    ],
)
def test_weather_config_rejects_invalid_combinations(
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        _config(**overrides)


def test_weather_value_models_reject_invalid_inputs() -> None:
    with pytest.raises(ValidationError):
        MockWeatherValues(humidity_percent=101)
    with pytest.raises(ValidationError):
        MockWeatherValues(temperature_c=float("nan"))
    with pytest.raises(ValidationError):
        WeatherProviderConfig(latitude=91)
    with pytest.raises(ValidationError):
        WeatherProviderConfig(longitude=-181)
    with pytest.raises(ValidationError):
        WeatherProviderConfig(timeout_s=0)
    with pytest.raises(ValidationError):
        WeatherProviderConfig(timeout_s=float("inf"))
    with pytest.raises(ValidationError):
        WeatherSnapshot(
            location_name="x",
            temperature_c=float("nan"),
            today_max_c=1,
            today_min_c=0,
            forecast_date=NOW.date(),
            source="test",
        )


def test_condition_text_mapping() -> None:
    assert condition_text(None) == "未知"
    assert condition_text(0) == "晴"
    assert condition_text(1) == "多云"
    assert condition_text(2) == "多云"
    assert condition_text(3) == "阴"
    assert condition_text(45) == "雾"
    assert condition_text(48) == "雾"
    assert condition_text(53) == "毛毛雨"
    assert condition_text(65) == "雨"
    assert condition_text(80) == "雨"
    assert condition_text(71) == "雪"
    assert condition_text(86) == "雪"
    assert condition_text(95) == "雷雨"
    assert condition_text(99) == "雷雨"
    assert condition_text(123) == "未知天气"


def test_snapshot_metric_value_and_condition() -> None:
    snapshot = _snapshot(
        temperature_c=21.5,
        today_max_c=30.0,
        today_min_c=15.0,
        weather_code=61,
    )
    assert snapshot.metric_value(WeatherMetric.TODAY_MAX_C) == 30.0
    assert snapshot.metric_value(WeatherMetric.TODAY_MIN_C) == 15.0
    assert snapshot.metric_value(WeatherMetric.CURRENT_TEMPERATURE_C) == 21.5
    assert snapshot.condition == "雨"
    assert _snapshot(weather_code=None).condition == "未知"


def test_format_coordinate_signs() -> None:
    assert format_coordinate(29.859, positive="N", negative="S") == "29.859N"
    assert format_coordinate(-33.5, positive="N", negative="S") == "33.5S"
    assert format_coordinate(121.551, positive="E", negative="W") == "121.551E"
    assert format_coordinate(-70.25, positive="E", negative="W") == "70.25W"
    assert format_coordinate(0.0, positive="N", negative="S") == "0N"


def test_parse_open_meteo_minimal_payload_and_coordinates() -> None:
    config = _config(
        provider={"kind": "open_meteo", "latitude": -33.5, "longitude": -70.25}
    )
    payload = {
        "current": {"temperature_2m": 12.5},
        "daily": {
            "time": ["2026-12-15"],
            "temperature_2m_max": [18],
            "temperature_2m_min": [7],
        },
    }
    snapshot = parse_open_meteo(payload, config, now=NOW)
    assert snapshot.temperature_c == 12.5
    assert snapshot.feels_like_c is None
    assert snapshot.humidity_percent is None
    assert snapshot.weather_code is None
    assert snapshot.condition == "未知"
    assert snapshot.source == "open_meteo@33.5S,70.25W"
    assert snapshot.forecast_date == date(2026, 12, 15)


@pytest.mark.parametrize(
    "current",
    [
        {"temperature_2m": 20, "relative_humidity_2m": 101},
        {"temperature_2m": 20, "relative_humidity_2m": -1},
        {"temperature_2m": 20, "relative_humidity_2m": True},
        {"temperature_2m": 20, "weather_code": 12.5},
        {"temperature_2m": 20, "weather_code": True},
        {"temperature_2m": True},
        {"relative_humidity_2m": 50},
    ],
)
def test_parse_open_meteo_rejects_bad_current_fields(
    current: dict[str, Any],
) -> None:
    payload = {
        "current": current,
        "daily": {
            "time": ["2026-12-15"],
            "temperature_2m_max": [25],
            "temperature_2m_min": [15],
        },
    }
    with pytest.raises(WeatherError):
        parse_open_meteo(payload, _config(), now=NOW)


def test_parse_open_meteo_rejects_missing_daily_parts() -> None:
    for daily in (
        {"time": [], "temperature_2m_max": [1], "temperature_2m_min": [1]},
        {"time": ["2026-12-15"], "temperature_2m_max": [], "temperature_2m_min": [1]},
        {"time": ["2026-12-15"], "temperature_2m_max": [1]},
        {"time": [20261215], "temperature_2m_max": [1], "temperature_2m_min": [1]},
    ):
        with pytest.raises(WeatherError):
            parse_open_meteo(
                {"current": {"temperature_2m": 20}, "daily": daily},
                _config(),
                now=NOW,
            )


def test_compute_target_c_rule_order_and_metric_selection() -> None:
    config = _config(
        metric="today_max_c",
        rules=[
            {"min_outdoor_c": 10, "target_c": 26},
            {"min_outdoor_c": 30, "target_c": 24},
        ],
    )
    hot = compute_target_c(_snapshot(today_max_c=35), config)
    assert hot.target_c == 24.0
    assert hot.rule_min_outdoor_c == 30.0
    assert hot.metric is WeatherMetric.TODAY_MAX_C
    assert "命中阈值 ≥30℃" in hot.explain()
    assert not hot.clamped

    mild = compute_target_c(_snapshot(today_max_c=15), config)
    assert mild.target_c == 26.0
    assert mild.rule_min_outdoor_c == 10.0

    cool = compute_target_c(_snapshot(today_max_c=5), config)
    assert cool.target_c == 22.0
    assert cool.rule_min_outdoor_c is None
    assert "低于全部阈值" in cool.explain()

    current_config = _config(
        metric="current_temperature_c",
        rules=[{"min_outdoor_c": 20, "target_c": 25}],
    )
    current = compute_target_c(
        _snapshot(temperature_c=21.0, today_max_c=35.0), current_config
    )
    assert current.metric is WeatherMetric.CURRENT_TEMPERATURE_C
    assert current.metric_value_c == 21.0
    assert current.target_c == 25.0


def test_compute_target_c_boundaries_and_rejection() -> None:
    config = _config(outdoor_min_c=0, outdoor_max_c=40)
    for value in (0, 40):
        decision = compute_target_c(_snapshot(today_max_c=value), config)
        assert decision.target_c == config.default_target_c
    for value in (-0.1, 40.1):
        with pytest.raises(WeatherError, match="超出合理范围"):
            compute_target_c(_snapshot(today_max_c=value), config)


def test_target_decision_explain_marks_clamping() -> None:
    decision = TargetDecision(
        target_c=27.0,
        metric=WeatherMetric.TODAY_MAX_C,
        metric_value_c=35.0,
        rule_min_outdoor_c=30.0,
        raw_target_c=30.0,
        clamped=True,
    )
    text = decision.explain()
    assert "命中阈值 ≥30℃" in text
    assert "目标 27℃" in text
    assert "按允许区间夹取" in text


async def test_weather_service_cache_and_force_refresh() -> None:
    provider = CountingProvider()
    service = WeatherService(_config(), provider, now=lambda: NOW)

    first = await service.get_weather()
    assert provider.calls == 1
    assert first.cached is False

    cached = await service.get_weather()
    assert provider.calls == 1
    assert cached.cached is True

    forced = await service.get_weather(force=True)
    assert provider.calls == 2
    assert forced.cached is False


async def test_weather_service_rejects_wrong_day_stale_and_future_snapshots() -> None:
    cases = [
        _snapshot(forecast_date=NOW.date() - timedelta(days=1)),
        _snapshot(fetched_at=NOW - timedelta(hours=7)),
        _snapshot(fetched_at=NOW + timedelta(minutes=10)),
    ]
    for snapshot in cases:
        service = WeatherService(
            _config(), SnapshotProvider(snapshot), now=lambda: NOW
        )
        with pytest.raises(WeatherError):
            await service.get_weather()

    skewed = _snapshot(fetched_at=NOW + timedelta(minutes=4))
    provider = SnapshotProvider(skewed)
    service = WeatherService(_config(), provider, now=lambda: NOW)
    result = await service.get_weather()
    assert result is skewed
    assert provider.calls == 1


async def test_weather_service_falls_back_only_to_usable_cache() -> None:
    provider = CountingProvider(fail_after=1)
    clock = {"now": NOW}
    service = WeatherService(_config(), provider, now=lambda: clock["now"])
    await service.get_weather()

    # 缓存过期但仍在 max_age 内：上游失败时回退缓存
    clock["now"] = NOW + timedelta(minutes=20)
    fallback = await service.get_weather()
    assert fallback.cached is True
    assert provider.calls == 2

    # 换天后即使缓存年龄仍在 max_age 内也不能用
    clock["now"] = NOW + timedelta(days=1)
    with pytest.raises(WeatherError):
        await service.get_weather()


async def test_mock_weather_provider_uses_local_date_and_values() -> None:
    config = _config(
        provider={
            "kind": "mock",
            "mock": {
                "temperature_c": 20.5,
                "today_max_c": 25.0,
                "today_min_c": 15.0,
                "humidity_percent": 55,
                "weather_code": 2,
            },
        }
    )
    late_utc = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)  # 上海已是 12-16
    snapshot = await MockWeatherProvider().fetch(config, late_utc)
    assert snapshot.forecast_date == date(2026, 12, 16)
    assert snapshot.fetched_at == late_utc
    assert snapshot.source == "mock"
    assert snapshot.temperature_c == 20.5
    assert snapshot.feels_like_c == 20.5
    assert snapshot.humidity_percent == 55.0
    assert snapshot.weather_code == 2
    assert snapshot.condition == "多云"


def test_load_weather_config_edges_and_build_service(tmp_path: Path) -> None:
    assert load_weather_config(tmp_path / "missing.yaml") is None
    assert build_weather_service(tmp_path) is None

    bad_yaml = tmp_path / "weather.yaml"
    bad_yaml.write_text("location_name: [unclosed\n", encoding="utf-8")
    with pytest.raises(WeatherError):
        load_weather_config(bad_yaml)

    bad_yaml.write_text("- not-a-mapping\n", encoding="utf-8")
    with pytest.raises(WeatherError, match="映射"):
        load_weather_config(bad_yaml)

    bad_yaml.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(WeatherError):
        load_weather_config(bad_yaml)

    bad_yaml.write_text("location_name: 只有地点\n", encoding="utf-8")
    with pytest.raises(WeatherError):
        load_weather_config(bad_yaml)

    bad_yaml.write_text(
        """\
location_name: 测试地点
target_signal: temp_setpoint
default_target_c: 22
provider:
  kind: mock
""",
        encoding="utf-8",
    )
    service = build_weather_service(tmp_path)
    assert service is not None
    assert service.config.location_name == "测试地点"
