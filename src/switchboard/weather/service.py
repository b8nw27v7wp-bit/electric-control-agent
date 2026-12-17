"""天气读取、缓存与目标温度计算。

契约：
- 天气是外部输入，只接受有限数值与合法日期；网页/接口的文本不进入 LLM 上下文。
- 取数失败时最多退回 `max_age_s` 内且属于当地当天的缓存；否则抛 `WeatherError`，
  调用方必须放弃写入，不能猜一个温度。
- 目标温度是纯函数结果（`compute_target_c`），不依赖模型或随机性。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from switchboard.errors import WeatherError
from switchboard.models import utcnow
from switchboard.weather.config import (
    WEATHER_FILENAME,
    WeatherConfig,
    WeatherMetric,
    WeatherProviderConfig,
    WeatherProviderKind,
    WeatherRule,
    WeatherSnapshot,
    load_weather_config,
)

logger = logging.getLogger(__name__)

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
#: 向前/向后允许的服务端时钟偏差，超过就认为天气数据时间不可信。
_CLOCK_SKEW_S = 300.0


class TargetDecision(BaseModel):
    """确定性调温规则的计算结果，附带可审计的依据。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target_c: float
    metric: WeatherMetric
    metric_value_c: float
    rule_min_outdoor_c: float | None = None
    raw_target_c: float
    clamped: bool = False

    def explain(self) -> str:
        rule = (
            f"命中阈值 ≥{self.rule_min_outdoor_c:g}℃"
            if self.rule_min_outdoor_c is not None
            else "低于全部阈值，采用默认值"
        )
        clamp = "，按允许区间夹取" if self.clamped else ""
        return (
            f"{self.metric.value}={self.metric_value_c:g}℃ → "
            f"目标 {self.target_c:g}℃（{rule}{clamp}）"
        )


class WeatherProvider:
    """天气提供方协议。测试可替换为任意返回 `WeatherSnapshot` 的实现。"""

    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        raise NotImplementedError


class MockWeatherProvider(WeatherProvider):
    """不联网的固定天气，用于离线演示和自动测试。"""

    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        values = config.provider.mock
        local_date = now.astimezone(config.tz).date()
        return WeatherSnapshot(
            location_name=config.location_name,
            temperature_c=values.temperature_c,
            feels_like_c=values.temperature_c,
            humidity_percent=values.humidity_percent,
            today_max_c=values.today_max_c,
            today_min_c=values.today_min_c,
            weather_code=values.weather_code,
            forecast_date=local_date,
            fetched_at=now,
            source="mock",
        )


def format_coordinate(value: float, *, positive: str, negative: str) -> str:
    return f"{abs(value):g}{positive if value >= 0 else negative}"


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WeatherError(f"天气响应字段 {field} 不是数值")
    number = float(value)
    if not math.isfinite(number):
        raise WeatherError(f"天气响应字段 {field} 不是有限数值")
    return number


def parse_open_meteo(
    payload: Any, config: WeatherConfig, *, now: datetime
) -> WeatherSnapshot:
    """解析 Open-Meteo 响应；形状不符或字段非法时抛 `WeatherError`。"""
    if not isinstance(payload, dict):
        raise WeatherError("天气响应顶层不是对象")
    current = payload.get("current")
    daily = payload.get("daily")
    if not isinstance(current, dict) or not isinstance(daily, dict):
        raise WeatherError("天气响应缺少 current/daily 数据")
    times = daily.get("time")
    if not isinstance(times, list) or not times or not isinstance(times[0], str):
        raise WeatherError("天气响应缺少当地日期")
    try:
        forecast_date = date.fromisoformat(times[0])
    except ValueError as exc:
        raise WeatherError("天气响应的当地日期格式非法") from exc
    highs = daily.get("temperature_2m_max")
    lows = daily.get("temperature_2m_min")
    if not isinstance(highs, list) or not highs or not isinstance(lows, list) or not lows:
        raise WeatherError("天气响应缺少当天最高/最低气温")
    humidity_raw = current.get("relative_humidity_2m")
    humidity = _number(humidity_raw, "relative_humidity_2m") if humidity_raw is not None else None
    if humidity is not None and not (0 <= humidity <= 100):
        raise WeatherError("天气响应湿度越界")
    feels_raw = current.get("apparent_temperature")
    code_raw = current.get("weather_code")
    code: int | None = None
    if code_raw is not None:
        if isinstance(code_raw, bool) or not isinstance(code_raw, (int, float)):
            raise WeatherError("天气响应 weather_code 不是整数")
        code_number = float(code_raw)
        if not math.isfinite(code_number) or not code_number.is_integer():
            raise WeatherError("天气响应 weather_code 不是有限整数")
        code = int(code_number)
    provider = config.provider
    coordinates = (
        f"{format_coordinate(provider.latitude, positive='N', negative='S')},"
        f"{format_coordinate(provider.longitude, positive='E', negative='W')}"
    )
    return WeatherSnapshot(
        location_name=config.location_name,
        temperature_c=_number(current.get("temperature_2m"), "temperature_2m"),
        feels_like_c=(
            _number(feels_raw, "apparent_temperature") if feels_raw is not None else None
        ),
        humidity_percent=humidity,
        today_max_c=_number(highs[0], "temperature_2m_max"),
        today_min_c=_number(lows[0], "temperature_2m_min"),
        weather_code=code,
        forecast_date=forecast_date,
        fetched_at=now,
        source=f"open_meteo@{coordinates}",
    )


class OpenMeteoWeatherProvider(WeatherProvider):
    """Open-Meteo 当前天气 + 当天最高/最低温（无需 API key）。"""

    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确指引
            raise WeatherError(
                "未安装 httpx，无法访问天气接口；请安装 weather 可选依赖"
            ) from exc
        params: dict[str, str | int | float] = {
            "latitude": config.provider.latitude,
            "longitude": config.provider.longitude,
            "current": (
                "temperature_2m,relative_humidity_2m,"
                "apparent_temperature,weather_code"
            ),
            "daily": "temperature_2m_max,temperature_2m_min",
            "timezone": config.timezone,
            "forecast_days": 1,
            "temperature_unit": "celsius",
        }
        try:
            async with httpx.AsyncClient(timeout=config.provider.timeout_s) as client:
                response = await client.get(OPEN_METEO_URL, params=params)
                response.raise_for_status()
                payload: Any = response.json()
        except WeatherError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网络/解析错误统一归一化为天气失败
            raise WeatherError(f"访问 Open-Meteo 失败: {type(exc).__name__}: {exc}") from exc
        return parse_open_meteo(payload, config, now=now)


class WeatherService:
    """带缓存与新鲜度约束的天气读取入口。"""

    def __init__(
        self,
        config: WeatherConfig,
        provider: WeatherProvider | None = None,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._config = config
        self._provider = provider or self._default_provider(config.provider)
        self._now = now or utcnow
        self._cache: WeatherSnapshot | None = None
        self._lock = asyncio.Lock()

    @property
    def config(self) -> WeatherConfig:
        return self._config

    @staticmethod
    def _default_provider(provider: WeatherProviderConfig) -> WeatherProvider:
        if provider.kind is WeatherProviderKind.MOCK:
            return MockWeatherProvider()
        return OpenMeteoWeatherProvider()

    def _age_s(self, snapshot: WeatherSnapshot, now: datetime) -> float:
        fetched = snapshot.fetched_at
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=UTC)
        return (now - fetched).total_seconds()

    def _usable(self, snapshot: WeatherSnapshot, now: datetime, limit_s: float) -> bool:
        local_date = now.astimezone(self._config.tz).date()
        if snapshot.forecast_date != local_date:
            return False
        age = self._age_s(snapshot, now)
        return -_CLOCK_SKEW_S <= age <= limit_s

    async def get_weather(self, *, force: bool = False) -> WeatherSnapshot:
        """取当前天气与当天预报；优先缓存，失败时仅在新鲜度阈值内退回缓存。"""
        async with self._lock:
            now = self._now()
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            cached = self._cache
            fresh_ttl = min(self._config.cache_ttl_s, self._config.max_age_s)
            if (
                not force
                and cached is not None
                and self._usable(cached, now, fresh_ttl)
            ):
                return cached.model_copy(update={"cached": True})
            try:
                snapshot = await self._provider.fetch(self._config, now)
                if not self._usable(snapshot, now, self._config.max_age_s):
                    raise WeatherError("天气提供方返回的数据已过期或不属于当地当天")
            except Exception as exc:  # noqa: BLE001 - 外部数据故障一律 fail-closed
                if cached is not None and self._usable(cached, now, self._config.max_age_s):
                    logger.warning("天气取数失败，使用新鲜度阈值内的缓存：%s", exc)
                    return cached.model_copy(update={"cached": True})
                if isinstance(exc, WeatherError):
                    raise WeatherError(f"天气不可用：{exc}") from exc
                raise WeatherError(
                    f"天气不可用：{type(exc).__name__}: {exc}"
                ) from exc
            self._cache = snapshot
            return snapshot


def compute_target_c(snapshot: WeatherSnapshot, config: WeatherConfig) -> TargetDecision:
    """按规则表把天气读数换算成目标温度。

    室外指标越界、非有限或规则异常时抛 `WeatherError`，由调用方放弃写入。
    """
    value = snapshot.metric_value(config.metric)
    if not math.isfinite(value):
        raise WeatherError("天气指标不是有限数值")
    if not (config.outdoor_min_c <= value <= config.outdoor_max_c):
        raise WeatherError(
            f"室外指标 {value:g}℃ 超出合理范围 "
            f"{config.outdoor_min_c:g}..{config.outdoor_max_c:g}℃，拒绝据此调温"
        )
    matched: WeatherRule | None = None
    for rule in sorted(config.rules, key=lambda item: item.min_outdoor_c, reverse=True):
        if value >= rule.min_outdoor_c:
            matched = rule
            break
    raw = matched.target_c if matched is not None else config.default_target_c
    target = min(max(raw, config.min_target_c), config.max_target_c)
    return TargetDecision(
        target_c=round(target, 2),
        metric=config.metric,
        metric_value_c=value,
        rule_min_outdoor_c=matched.min_outdoor_c if matched is not None else None,
        raw_target_c=raw,
        clamped=raw != target,
    )


def build_weather_service(config_dir: str | Path) -> WeatherService | None:
    """从配置目录构造天气服务；没有 weather.yaml 时返回 None。"""
    config = load_weather_config(Path(config_dir) / WEATHER_FILENAME)
    if config is None:
        return None
    return WeatherService(config)



