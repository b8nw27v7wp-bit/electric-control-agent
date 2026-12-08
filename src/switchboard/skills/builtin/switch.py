"""开关与调节类 Skill。

参数一律是**信号名**（`living_light`、`main_dimmer`），不是设备 id 或点名。
信号到 `(device, point)` 的翻译由 `DeviceResolver` 完成。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from switchboard.errors import SignalError
from switchboard.models import DeviceCommand, RiskLevel, SkillResult
from switchboard.skills.base import Skill, SkillContext
from switchboard.skills.builtin._helpers import summarize_receipts


class SetSwitchArgs(BaseModel):
    target: str = Field(description="信号名，如 living_light。不确定时先调用 list_devices")
    on: bool = Field(description="true 打开，false 关闭")


class SetSwitchSkill(Skill[SetSwitchArgs]):
    name = "set_switch"
    description = (
        "打开或关闭单个开关回路。用户要求开灯、关灯、给某个插座通电或断电、"
        "改变某个回路的通断状态时使用。target 用 list_devices 里列出的信号名。"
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
        receipt = await ctx.gateway.write(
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
    target: str = Field(description="信号名，如 main_dimmer")
    percent: float = Field(ge=0, le=100, description="目标百分比，0 为全关，100 为全开")


class SetLevelSkill(Skill[SetLevelArgs]):
    name = "set_level"
    description = (
        "把调光、调速、调功率类回路设定到某个百分比。用户说调暗一点、"
        "开到一半、亮度调到 30% 时使用。"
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

        # 百分比 → 工程值。档案没写量程时按 0..100 理解。
        low = spec.min_value if spec.min_value is not None else 0.0
        high = spec.max_value if spec.max_value is not None else 100.0
        target_value = round(low + (high - low) * (args.percent / 100.0), 3)

        receipt = await ctx.gateway.write(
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
