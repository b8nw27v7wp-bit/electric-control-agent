"""开关与调节类 Skill。

参数一律是**信号名**（`fresh_supply_fan_enable`、`fresh_air_valve_setpoint`），
不是设备 id 或点名。信号到 `(device, point)` 的翻译由 `DeviceResolver` 完成。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from switchboard.errors import SignalError
from switchboard.models import DeviceCommand, RiskLevel, SkillResult
from switchboard.skills.base import Skill, SkillContext
from switchboard.skills.builtin._helpers import summarize_receipts


class SetSwitchArgs(BaseModel):
    target: str = Field(
        description="信号名，如 fresh_supply_fan_enable。不确定时先调用 list_devices"
    )
    on: bool = Field(description="true 启动/打开，false 停止/关闭")


class SetSwitchSkill(Skill[SetSwitchArgs]):
    name = "set_switch"
    description = (
        "打开或关闭单个开关量设备（泵、风机、机组的启停，或照明/插座回路通断）。"
        "用户要求开启、关闭、启动或停止某个设备/回路时使用。target 用 list_devices 里列出的信号名。"
    )
    risk = RiskLevel.LOW
    args_model = SetSwitchArgs

    async def run(self, args: SetSwitchArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)

        try:
            device, spec = ctx.resolve(args.target)
        except SignalError as exc:
            return SkillResult.failure(str(exc))

        if not spec.kind.is_bit:
            return SkillResult.failure(
                f"{args.target} 是数值量而不是开关量，请改用 set_level。"
            )

        action = "打开" if args.on else "关闭"
        receipt = await ctx.write(
            DeviceCommand(
                device_id=device.id,
                point=spec.name,
                value=args.on,
                actor=ctx.actor,
                reason=f"{action}{ctx.label(args.target)}（信号 {args.target}）",
            ),
            risk=self.risk,
        )
        # names 按**点位**索引（回执里存的是点位），值用信号别名做展示
        ok, summary = summarize_receipts(
            [receipt], names={spec.name: ctx.label(args.target)}
        )
        return SkillResult(
            ok=ok,
            summary=summary,
            receipts=[receipt],
            data={"signal": args.target, "status": receipt.status.value},
        )


class SetLevelArgs(BaseModel):
    target: str = Field(
        description="信号名，如 fresh_air_valve_setpoint。不确定时先调用 list_devices"
    )
    percent: float = Field(ge=0, le=100, description="目标百分比，0 为全关，100 为全开")


class SetLevelSkill(Skill[SetLevelArgs]):
    name = "set_level"
    description = (
        "把阀门开度、风量、调光、调速这类数值量设定到某个百分比。用户说调到百分之几、"
        "开一半、调到最大时使用。target 用 list_devices 里列出的信号名。"
    )
    risk = RiskLevel.LOW
    args_model = SetLevelArgs

    async def run(self, args: SetLevelArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)

        try:
            device, spec = ctx.resolve(args.target)
        except SignalError as exc:
            return SkillResult.failure(str(exc))

        if spec.kind.is_bit:
            return SkillResult.failure(
                f"{args.target} 是开关量而不是数值量，请改用 set_switch。"
            )
        # 百分比只能用于真正的百分比调节量（开度/风量/调光/调速）：
        # 必须带 '%' 单位与完整量程；温度设定点（°C）等其它工程值请用
        # set_temperature 等专用 Skill，避免把 50% 误写成 23℃。
        if spec.unit != "%":
            return SkillResult.failure(
                f"{args.target} 的单位是 {spec.unit!r} 而不是 '%'，不能用百分比设定；"
                "温度设定点请用 set_temperature。"
            )
        if spec.min_value is None or spec.max_value is None:
            return SkillResult.failure(
                f"{args.target} 没有配置 min/max 量程，无法把百分比换算成工程值。"
            )

        low = spec.min_value
        high = spec.max_value
        target_value = round(low + (high - low) * (args.percent / 100.0), 3)

        receipt = await ctx.write(
            DeviceCommand(
                device_id=device.id,
                point=spec.name,
                value=target_value,
                actor=ctx.actor,
                reason=f"将 {ctx.label(args.target)} 调到 {args.percent:g}%",
            ),
            risk=self.risk,
        )
        # names 按**点位**索引（回执里存的是点位），值用信号别名做展示
        ok, summary = summarize_receipts(
            [receipt], names={spec.name: ctx.label(args.target)}
        )
        return SkillResult(
            ok=ok,
            summary=summary,
            receipts=[receipt],
            data={
                "signal": args.target,
                "status": receipt.status.value,
                "target": target_value,
            },
        )
