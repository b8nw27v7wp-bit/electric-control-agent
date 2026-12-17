"""`config/weather.yaml` 的模型与装载。

天气是外部不可信输入：所有数值在装载/解析时校验有限性与合理范围，
目标温度由规则表确定性计算并夹在配置的合法区间内，不交给模型自由发挥。
"""

from __future__ import annotations

import math
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from switchboard.errors import WeatherError
from switchboard.models import utcnow

WEATHER_FILENAME = "weather.yaml"


class WeatherMetric(StrEnum):
    """用哪个天气数值决定设定温度。"""

    TODAY_MAX_C = "today_max_c"
    TODAY_MIN_C = "today_min_c"
    CURRENT_TEMPERATURE_C = "current_temperature_c"


class WeatherProviderKind(StrEnum):
    OPEN_METEO = "open_meteo"
    MOCK = "mock"


class MockWeatherValues(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    temperature_c: float = 28.0
    today_max_c: float = 31.0
    today_min_c: float = 24.0
    humidity_percent: float = Field(default=65.0, ge=0, le=100)
    weather_code: int = 1

    @field_validator(
        "temperature_c", "today_max_c", "today_min_c", "humidity_percent"
    )
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("模拟天气数值必须是有限数")
        return value


class WeatherProviderConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: WeatherProviderKind = WeatherProviderKind.OPEN_METEO
    latitude: float = Field(default=29.859, ge=-90, le=90)
    longitude: float = Field(default=121.551, ge=-180, le=180)
    timeout_s: float = Field(default=10.0, gt=0, le=60)
    mock: MockWeatherValues = Field(default_factory=MockWeatherValues)

    @field_validator("latitude", "longitude", "timeout_s")
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("天气提供方数值必须是有限数")
        return value


class WeatherRule(BaseModel):
    """一条阈值规则：室外指标 >= min_outdoor_c 时采用 target_c。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    min_outdoor_c: float
    target_c: float

    @field_validator("min_outdoor_c", "target_c")
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("天气规则数值必须是有限数")
        return value


class WeatherConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: WeatherProviderConfig = Field(default_factory=WeatherProviderConfig)
    location_name: str = Field(min_length=1)
    timezone: str = "Asia/Shanghai"

    cache_ttl_s: float = Field(default=600.0, gt=0, le=86400)
    max_age_s: float = Field(default=21600.0, gt=0, le=86400)

    metric: WeatherMetric = WeatherMetric.TODAY_MAX_C
    target_signal: str = Field(min_length=1)
    deadband_c: float = Field(default=0.3, ge=0)
    min_target_c: float = 18.0
    max_target_c: float = 28.0
    outdoor_min_c: float = -30.0
    outdoor_max_c: float = 55.0

    rules: list[WeatherRule] = Field(default_factory=list)
    default_target_c: float

    @field_validator(
        "cache_ttl_s",
        "max_age_s",
        "deadband_c",
        "min_target_c",
        "max_target_c",
        "outdoor_min_c",
        "outdoor_max_c",
        "default_target_c",
    )
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("天气配置数值必须是有限数")
        return value

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"未知时区 {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _check_ranges(self) -> WeatherConfig:
        if self.cache_ttl_s > self.max_age_s:
            raise ValueError(
                f"cache_ttl_s={self.cache_ttl_s} 不能大于 max_age_s={self.max_age_s}："
                "缓存不能比允许的最大天气年龄更久"
            )
        if self.min_target_c >= self.max_target_c:
            raise ValueError("min_target_c 必须小于 max_target_c")
        if self.outdoor_min_c >= self.outdoor_max_c:
            raise ValueError("outdoor_min_c 必须小于 outdoor_max_c")
        for label, value in (
            ("default_target_c", self.default_target_c),
            *[(f"rules[{i}].target_c", rule.target_c) for i, rule in enumerate(self.rules)],
        ):
            if not (self.min_target_c <= value <= self.max_target_c):
                raise ValueError(
                    f"{label}={value} 不在目标温度区间 "
                    f"{self.min_target_c}..{self.max_target_c} 内"
                )
        thresholds = [rule.min_outdoor_c for rule in self.rules]
        if len(set(thresholds)) != len(thresholds):
            raise ValueError("rules 的 min_outdoor_c 不能重复")
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class WeatherSnapshot(BaseModel):
    """一次有效的天气读数。`fetched_at` 是服务端取数时刻（UTC）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    location_name: str
    temperature_c: float
    feels_like_c: float | None = None
    humidity_percent: float | None = Field(default=None, ge=0, le=100)
    today_max_c: float
    today_min_c: float
    weather_code: int | None = None
    forecast_date: date
    fetched_at: datetime = Field(default_factory=utcnow)
    source: str
    cached: bool = False

    @field_validator("temperature_c", "today_max_c", "today_min_c", "feels_like_c")
    @classmethod
    def _finite(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("天气数值必须是有限数")
        return value

    def metric_value(self, metric: WeatherMetric) -> float:
        if metric is WeatherMetric.TODAY_MAX_C:
            return self.today_max_c
        if metric is WeatherMetric.TODAY_MIN_C:
            return self.today_min_c
        return self.temperature_c

    @property
    def condition(self) -> str:
        return condition_text(self.weather_code)


def condition_text(code: int | None) -> str:
    """WMO 天气代码的简短中文描述（未知代码不编造，返回「未知天气」）。"""
    if code is None:
        return "未知"
    if code == 0:
        return "晴"
    if code in {1, 2}:
        return "多云"
    if code == 3:
        return "阴"
    if code in {45, 48}:
        return "雾"
    if code in {51, 53, 55, 56, 57}:
        return "毛毛雨"
    if code in {61, 63, 65, 66, 67, 80, 81, 82}:
        return "雨"
    if code in {71, 73, 75, 77, 85, 86}:
        return "雪"
    if code in {95, 96, 99}:
        return "雷雨"
    return "未知天气"


def load_weather_config(path: str | Path) -> WeatherConfig | None:
    """装载天气配置；文件不存在返回 None（未配置天气能力）。"""
    config_path = Path(path)
    if not config_path.exists():
        return None
    try:
        raw: Any = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise WeatherError(f"{config_path.name} 无法读取: {exc}") from exc
    if not isinstance(raw, dict):
        raise WeatherError(f"{config_path.name} 顶层必须是映射（mapping）")
    try:
        return WeatherConfig.model_validate(raw)
    except Exception as exc:
        raise WeatherError(f"{config_path.name} 非法: {exc}") from exc
