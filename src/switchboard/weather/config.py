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

from switchboard.errors import ScheduleError, WeatherError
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
    weather_code: int = Field(default=1, ge=0, le=99)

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


class WeatherDisplayConfig(BaseModel):
    """对话框右上角天气展示配置（`weather.yaml` 的 `display` 段）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    show: bool = True
    #: 前端轮询 `/api/weather` 的周期（秒）。服务端天气缓存默认 10 分钟。
    refresh_s: float = Field(default=600.0, ge=30, le=3600)


class WeatherAutoPlanConfig(BaseModel):
    """天气自动任务规划模板（`weather.yaml` 的 `auto_plan` 段）。

    `serve` 启动时若 `runtime.yaml` 的 `scheduler.auto_plan_weather` 也为真，
    会按此模板幂等创建一条**待人工批准**的 `apply_weather_setpoint` 定时任务；
    绝不自动批准。Agent / CLI / `POST /api/schedules/plan` 也可主动触发。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    enabled: bool = False
    name: str = Field(default="每日天气调温", min_length=1, max_length=80)
    when: str = Field(default="0 8 * * *", min_length=1, max_length=120)
    catch_up_grace_min: int = Field(default=30, ge=0, le=1440)
    expires_days: int = Field(default=30, ge=1, le=365)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("auto_plan.name 不能为空")
        return stripped

    @field_validator("when")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        text = " ".join(value.split())
        if not text:
            raise ValueError("auto_plan.when 不能为空")
        # 延迟导入：scheduling 包初始化时会导入 weather.service → weather.config，
        # 模块顶层互相导入会形成循环。
        from switchboard.scheduling.cron import parse_cron

        try:
            parse_cron(text)
        except ScheduleError as exc:
            raise ValueError(f"auto_plan.when 必须是合法的 5 字段 cron: {exc}") from exc
        return text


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
    display: WeatherDisplayConfig = Field(default_factory=WeatherDisplayConfig)
    auto_plan: WeatherAutoPlanConfig = Field(default_factory=WeatherAutoPlanConfig)

    cache_ttl_s: float = Field(default=600.0, gt=0, le=86400)
    max_age_s: float = Field(default=21600.0, gt=0, le=86400)

    metric: WeatherMetric = WeatherMetric.TODAY_MAX_C
    target_signal: str = Field(min_length=1)
    #: 可选：一次天气调温覆盖的多台温度设定点；必须包含 target_signal。
    #: 留空时只写 target_signal（向后兼容单点配置）。
    target_signals: list[str] = Field(default_factory=list, max_length=32)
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

    @field_validator("target_signals")
    @classmethod
    def _valid_target_signals(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value]
        if any(not item for item in cleaned):
            raise ValueError("target_signals 不能包含空信号名")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("target_signals 不能重复")
        return cleaned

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
        if self.target_signals and self.target_signal not in self.target_signals:
            raise ValueError("target_signals 必须包含 target_signal")
        return self

    @property
    def effective_target_signals(self) -> tuple[str, ...]:
        """实际参与天气调温的信号列表（单点配置回退为 `target_signal`）。"""
        if not self.target_signals:
            return (self.target_signal,)
        # model_copy 等绕过校验的路径可能造成不一致：以主信号为准，避免误写。
        if self.target_signal not in self.target_signals:
            return (self.target_signal,)
        return tuple(self.target_signals)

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

    def public_dict(self) -> dict[str, object]:
        """给 HTTP / 前端展示用的纯数值摘要（不含上游原始文本）。"""
        return {
            "location": self.location_name,
            "temperature_c": self.temperature_c,
            "feels_like_c": self.feels_like_c,
            "humidity_percent": self.humidity_percent,
            "today_max_c": self.today_max_c,
            "today_min_c": self.today_min_c,
            "condition": self.condition,
            "weather_code": self.weather_code,
            "forecast_date": self.forecast_date.isoformat(),
            "fetched_at": self.fetched_at.isoformat(),
            "source": self.source,
            "cached": self.cached,
        }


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
