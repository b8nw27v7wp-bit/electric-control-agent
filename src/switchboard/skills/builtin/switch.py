"""开关与调节类 Skill。

参数一律是**信号名**（`fresh_air_unit_1_enable`、`air_valve_1_setpoint`），
不是设备 id 或点名。信号到 `(device, point)` 的翻译由 `DeviceResolver` 完成。
"""

from __future__ import annotations

from pydantic import BaseModel, Field, StrictBool

from switchboard.errors import SignalError
from switchboard.models import DeviceCommand, RiskLevel, SkillResult
from switchboard.skills.base import Skill, SkillContext
from switchboard.skills.builtin._helpers import (
    StrictNumber,
    percent_to_engineering,
    summarize_receipts,
)


class SetSwitchArgs(BaseModel):
    target: str = Field(
        description="信号名，如 fresh_air_unit_1_enable。不确定时先调用 list_devices"
    )
    #: StrictBool：拒绝 "off" / 1 这类被宽松校验静默转换的写法。
    on: StrictBool = Field(description="true 启动/打开，false 停止/关闭")


class SetSwitchSkill(Skill[SetSwitchArgs]):
    name = "set_switch"
    description = (
        "打开或关闭单个开关量设备（泵、风机、机组的启停，或照明/插座回路通断）。"
        "用户只要求开启、关闭、启动或停止一个设备/回路时使用；一次操作多台同类设备时改用 "
        "set_switches。target 用 list_devices 里列出的信号名。"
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


class SetSwitchesArgs(BaseModel):
    targets: list[str] = Field(
        min_length=1,
        max_length=32,
        description=(
            "要一起打开/关闭的开关量信号名列表，"
            "如 ['dhw_low_zone_pump_enable', 'dhw_high_zone_pump_enable']"
        ),
    )
    on: StrictBool = Field(description="true 启动/打开，false 停止/关闭")


class SetSwitchesSkill(Skill[SetSwitchesArgs]):
    name = "set_switches"
    description = (
        "一次打开或关闭多个开关量设备（如同时关闭 5 台热水泵、整组泵/风机启停）。"
        "用户一次要求操作多台同类开关设备时必须用本工具把所有目标一次列全，"
        "不要逐台调用 set_switch 后在第一条待确认时停下。targets 用 list_devices 里列出的信号名。"
    )
    risk = RiskLevel.LOW
    args_model = SetSwitchesArgs

    async def run(self, args: SetSwitchesArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        if not args.targets:
            return SkillResult.failure("targets 不能为空。可用信号见 list_devices。")
        if len(set(args.targets)) != len(args.targets):
            return SkillResult.failure("targets 包含重复的信号名，请去重后再提交。")

        commands: list[DeviceCommand] = []
        names: dict[str, str | None] = {}
        points: set[tuple[str, str]] = set()
        action = "打开" if args.on else "关闭"
        for signal in args.targets:
            try:
                device, spec = ctx.resolve(signal)
            except SignalError as exc:
                return SkillResult.failure(str(exc))
            if not spec.kind.is_bit:
                return SkillResult.failure(
                    f"{signal} 是数值量而不是开关量，请改用 set_level。"
                )
            key = (device.id, spec.name)
            if key in points:
                return SkillResult.failure(
                    f"{signal} 与本次其它信号指向同一个点 {device.id}.{spec.name}，请去重。"
                )
            points.add(key)
            names[spec.name] = ctx.label(signal)
            commands.append(
                DeviceCommand(
                    device_id=device.id,
                    point=spec.name,
                    value=args.on,
                    actor=ctx.actor,
                    reason=f"{action}{ctx.label(signal)}（信号 {signal}）",
                )
            )

        # 整批交给网关：共享同一份快照与批量规模，策略/确认/回读审计与单点一致。
        receipts = await ctx.write_many(commands, risk=self.risk)
        ok, summary = summarize_receipts(receipts, names)
        return SkillResult(
            ok=ok,
            summary=summary,
            receipts=receipts,
            data={
                "targets": list(args.targets),
                "on": args.on,
                "statuses": [receipt.status.value for receipt in receipts],
            },
        )


class SetValueArgs(BaseModel):
    target: str = Field(
        description=(
            "数值设定点信号名，如 diffuser_1_direction_setpoint。"
            "不确定时先调用 list_devices"
        )
    )
    value: StrictNumber = Field(
        description="目标工程值（按信号单位，如风向 0–360°）",
        allow_inf_nan=False,
    )


class SetValueSkill(Skill[SetValueArgs]):
    name = "set_value"
    description = (
        "把角度（风向 °）等既非百分比、也非温度的数值设定点设为指定工程值。"
        "百分比开度/风量用 set_level，温度设定用 set_temperature，"
        "开关量用 set_switch。target 用 list_devices 里列出的信号名。"
    )
    risk = RiskLevel.LOW
    args_model = SetValueArgs

    async def run(self, args: SetValueArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)

        try:
            device, spec = ctx.resolve(args.target)
        except SignalError as exc:
            return SkillResult.failure(str(exc))

        if spec.kind.is_bit:
            return SkillResult.failure(
                f"{args.target} 是开关量而不是数值量，请改用 set_switch。"
            )
        if not spec.effective_writable:
            return SkillResult.failure(f"{args.target} 是只读点，不能写入。")
        if spec.unit == "%":
            return SkillResult.failure(
                f"{args.target} 是百分比设定点，请改用 set_level。"
            )
        if spec.unit in {"°C", "℃"}:
            return SkillResult.failure(
                f"{args.target} 是温度设定点，请改用 set_temperature。"
            )

        target = round(float(args.value), 3)
        unit = f" {spec.unit}" if spec.unit else ""
        receipt = await ctx.write(
            DeviceCommand(
                device_id=device.id,
                point=spec.name,
                value=target,
                actor=ctx.actor,
                reason=f"将 {ctx.label(args.target)} 设为 {target:g}{unit}（信号 {args.target}）",
            ),
            risk=self.risk,
        )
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
                "target": target,
            },
        )


class SetLevelArgs(BaseModel):
    target: str = Field(
        description="信号名，如 air_valve_1_setpoint。不确定时先调用 list_devices"
    )
    percent: StrictNumber = Field(
        ge=0, le=100, description="目标百分比，0 为全关，100 为全开"
    )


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

        # 百分比只能用于真正的百分比调节量（开度/风量/调光/调速）：
        # 必须带 '%' 单位与完整量程；温度设定点（°C）等其它工程值请用
        # set_temperature 等专用 Skill，避免把 50% 误写成 23℃。
        try:
            target_value = percent_to_engineering(
                spec, args.percent, name=args.target
            )
        except ValueError as exc:
            return SkillResult.failure(str(exc))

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
