"""温度设定与天气调温类 Skill。

- `set_temperature`：把温度设定点写成指定摄氏度（工程值），经网关校验与回读。
- `get_weather`：只读，返回天气数值、数据时间与来源。
- `apply_weather_setpoint`：读取天气 → 按配置规则计算目标温度 → 经网关写设定点。
  天气失败、规则越界、当前设定已满足死区时不会写入。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from switchboard.errors import SignalError, WeatherError
from switchboard.models import (
    DeviceCommand,
    PointReading,
    Quality,
    RiskLevel,
    SkillResult,
)
from switchboard.skills.base import Skill, SkillContext
from switchboard.skills.builtin._helpers import StrictNumber, summarize_receipts
from switchboard.weather.config import WeatherSnapshot
from switchboard.weather.service import TargetDecision, compute_target_c

_TEMPERATURE_UNITS = frozenset({"°C", "℃"})


def _is_temperature_setpoint(unit: str | None, writable: bool) -> bool:
    return writable and unit in _TEMPERATURE_UNITS


def _weather_source_label(snapshot: WeatherSnapshot) -> str:
    """给模型/用户看的数据来源说明：用中文描述，不直接暴露内部提供方标识。"""
    source = (snapshot.source or "").strip().lower()
    if source.startswith("mock"):
        label = "演示天气源"
    elif source.startswith("open_meteo"):
        label = "实时天气服务"
    elif source:
        label = "外部天气源"
    else:
        label = "未知来源"
    if snapshot.cached:
        label += "（缓存数据）"
    return label


def _weather_data(snapshot: WeatherSnapshot) -> dict[str, object]:
    return {
        "location": snapshot.location_name,
        "temperature_c": snapshot.temperature_c,
        "feels_like_c": snapshot.feels_like_c,
        "humidity_percent": snapshot.humidity_percent,
        "today_max_c": snapshot.today_max_c,
        "today_min_c": snapshot.today_min_c,
        "condition": snapshot.condition,
        "forecast_date": snapshot.forecast_date.isoformat(),
        "fetched_at": snapshot.fetched_at.isoformat(),
        "source": snapshot.source,
        "cached": snapshot.cached,
    }


class SetTemperatureArgs(BaseModel):
    target: str = Field(
        description=(
            "温度设定点信号名，如 fresh_air_unit_1_temp_setpoint；"
            "不确定时先调用 list_devices"
        )
    )
    temperature_c: StrictNumber = Field(
        description="目标温度（摄氏度），必须在设备与策略允许范围内",
        allow_inf_nan=False,
    )


class SetTemperatureSkill(Skill[SetTemperatureArgs]):
    name = "set_temperature"
    description = (
        "把温度设定点设为指定摄氏度。用户说把温度调到某个度数时使用；"
        "target 必须是 list_devices 里列出的温度设定信号（不是只读温度传感器）。"
    )
    risk = RiskLevel.LOW
    args_model = SetTemperatureArgs

    async def run(self, args: SetTemperatureArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        try:
            device, spec = ctx.resolve(args.target)
        except SignalError as exc:
            return SkillResult.failure(str(exc))
        if not _is_temperature_setpoint(spec.unit, spec.effective_writable):
            return SkillResult.failure(
                f"{args.target} 不是可写的温度设定点（单位 {spec.unit!r}）；"
                "只读温度传感器不能用它设置。"
            )
        target = round(float(args.temperature_c), 2)
        receipt = await ctx.write(
            DeviceCommand(
                device_id=device.id,
                point=spec.name,
                value=target,
                actor=ctx.actor,
                reason=f"将 {ctx.label(args.target)} 设为 {target:g}℃（信号 {args.target}）",
            ),
            risk=self.risk,
        )
        ok, summary = summarize_receipts([receipt], names={spec.name: ctx.label(args.target)})
        return SkillResult(
            ok=ok,
            summary=summary,
            receipts=[receipt],
            data={
                "signal": args.target,
                "temperature_c": target,
                "status": receipt.status.value,
            },
        )


class GetWeatherArgs(BaseModel):
    """无参数：地点与规则由 config/weather.yaml 固定。"""


class GetWeatherSkill(Skill[GetWeatherArgs]):
    name = "get_weather"
    description = (
        "读取配置地点（config/weather.yaml 的 location_name）的当前天气与"
        "当天最高/最低气温。用户询问外面多少度、天气如何时使用；只读，不写任何设备。"
    )
    risk = RiskLevel.READ
    args_model = GetWeatherArgs

    async def run(self, args: GetWeatherArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        if ctx.weather is None:
            return SkillResult.failure("未配置天气服务（缺少 config/weather.yaml）。")
        try:
            snapshot = await ctx.weather.get_weather()
        except WeatherError as exc:
            return SkillResult.failure(str(exc))
        feels = (
            f"，体感 {snapshot.feels_like_c:g}℃" if snapshot.feels_like_c is not None else ""
        )
        humidity = (
            f"，湿度 {snapshot.humidity_percent:g}%"
            if snapshot.humidity_percent is not None
            else ""
        )
        summary = (
            f"{snapshot.location_name}：{snapshot.condition}，当前 {snapshot.temperature_c:g}℃"
            f"{feels}{humidity}；今天 {snapshot.today_min_c:g}~{snapshot.today_max_c:g}℃。"
            "数据来源：" + _weather_source_label(snapshot)
            + f"；数据时间 {snapshot.fetched_at.isoformat()}。"
        )
        return SkillResult.success(summary, data=_weather_data(snapshot))


class ApplyWeatherSetpointArgs(BaseModel):
    """无参数：目标信号、规则与地点均已配置。"""


class ApplyWeatherSetpointSkill(Skill[ApplyWeatherSetpointArgs]):
    name = "apply_weather_setpoint"
    description = (
        "按配置地点（config/weather.yaml 的 location_name）的天气与规则表，"
        "自动计算并设置温度设定点。"
        "用户要求根据天气调温，或定时任务到点时使用；天气不可用或当前设定已满足时不会写入。"
    )
    risk = RiskLevel.LOW
    args_model = ApplyWeatherSetpointArgs

    async def run(
        self, args: ApplyWeatherSetpointArgs, ctx: SkillContext
    ) -> SkillResult:
        args = self.require_args(args)
        if ctx.weather is None:
            return SkillResult.failure("未配置天气服务（缺少 config/weather.yaml）。")
        config = ctx.weather.config
        signals = config.effective_target_signals
        resolved: list[tuple[str, Any, Any]] = []
        for signal in signals:
            try:
                device, spec = ctx.resolve(signal)
            except SignalError as exc:
                return SkillResult.failure(f"天气调温目标信号不可用：{exc}")
            if not _is_temperature_setpoint(spec.unit, spec.effective_writable):
                return SkillResult.failure(
                    f"天气调温目标 {signal} 不是可写的温度设定点"
                    f"（单位 {spec.unit!r}）。"
                )
            resolved.append((signal, device, spec))

        try:
            snapshot = await ctx.weather.get_weather()
            decision: TargetDecision = compute_target_c(snapshot, config)
        except WeatherError as exc:
            return SkillResult.failure(f"未写入：{exc}")

        target_c = decision.target_c
        cached = "（缓存）" if snapshot.cached else ""
        commands: list[DeviceCommand] = []
        command_signals: list[str] = []
        names: dict[str, str | None] = {}
        previous_values: dict[str, object] = {}
        skipped_targets: list[str] = []
        current_first: PointReading | None = None
        for signal, device, spec in resolved:
            current = await ctx.read(device.id, spec.name)
            if signal == signals[0]:
                current_first = current
            previous_values[signal] = current.value
            label = ctx.label(signal)
            names[spec.name] = label
            if (
                current.quality is Quality.GOOD
                and isinstance(current.value, (int, float))
                and not isinstance(current.value, bool)
                and abs(float(current.value) - target_c) < config.deadband_c
            ):
                skipped_targets.append(label)
                continue
            commands.append(
                DeviceCommand(
                    device_id=device.id,
                    point=spec.name,
                    value=target_c,
                    actor=ctx.actor,
                    reason=(
                        f"按天气调温：{snapshot.location_name} {decision.explain()}；"
                        f"天气 {snapshot.fetched_at.isoformat()} {snapshot.source}{cached}"
                    ),
                )
            )
            command_signals.append(signal)

        base_data: dict[str, object] = {
            "signal": config.target_signal,
            "signals": list(signals),
            "target_c": target_c,
            "weather": _weather_data(snapshot),
            "decision": decision.model_dump(mode="json"),
            "decision_explanation": decision.explain(),
            "skipped_targets": skipped_targets,
        }
        if not commands:
            current_value = (
                current_first.value
                if current_first is not None
                and current_first.quality is Quality.GOOD
                and isinstance(current_first.value, (int, float))
                and not isinstance(current_first.value, bool)
                else None
            )
            base_data.update(
                {
                    "skipped": True,
                    "skip_reason": "within_deadband",
                    "current_c": float(current_value) if current_value is not None else None,
                    "status": "skipped",
                }
            )
            if len(resolved) == 1 and current_value is not None:
                summary = (
                    f"{snapshot.location_name} {decision.explain()}；"
                    f"当前设定已是 {float(current_value):g}℃（差值小于死区 "
                    f"{config.deadband_c:g}℃），未写入。"
                )
            else:
                summary = (
                    f"{snapshot.location_name} {decision.explain()}；"
                    f"全部 {len(resolved)} 台目标设定已在死区 {config.deadband_c:g}℃ 内，"
                    "未写入。"
                )
            return SkillResult(ok=True, summary=summary, data=base_data)

        receipts = await ctx.write_many(commands, risk=self.risk)
        ok, summary = summarize_receipts(receipts, names)
        skip_note = (
            f"（{len(skipped_targets)} 台已在死区内跳过："
            f"{'、'.join(skipped_targets)}）"
            if skipped_targets
            else ""
        )
        base_data.update(
            {
                "skipped": False,
                "previous_c": previous_values.get(config.target_signal),
                "previous": previous_values,
                "written_signals": command_signals,
                "status": receipts[0].status.value,
                "statuses": [receipt.status.value for receipt in receipts],
            }
        )
        return SkillResult(
            ok=ok,
            summary=(
                f"{snapshot.location_name} {decision.explain()}；{summary}{skip_note}"
            ),
            receipts=receipts,
            data=base_data,
        )
