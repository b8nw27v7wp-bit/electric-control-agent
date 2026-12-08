"""场景 Skill：把一组信号切到预设状态。

场景是**代码/配置定义**的组合操作，不是模型临时拼的原语。
它只认信号名；`(device, point)` 由 resolver 翻译，执行统一走 `gateway.write_many()`，
让策略看到「这一批一共动 N 个点」以及每一条的风险。

部分失败语义（与 docs/policy-spec.md 一致）：尽力而为 + 如实报告，不回滚。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from switchboard.errors import SignalError
from switchboard.models import DeviceCommand, PointValue, RiskLevel, SkillResult
from switchboard.skills.base import Skill, SkillContext
from switchboard.skills.builtin._helpers import summarize_receipts


class SetSceneArgs(BaseModel):
    scene: str = Field(description="场景名，先用 list_devices 查看可用场景")


class SetSceneSkill(Skill):
    name = "set_scene"
    description = (
        "把一组回路切换到预设状态。用户说「离家」「回家」「工作模式」或某个场景名时使用。"
        "不确定场景名时先调用 list_devices。"
    )
    risk = RiskLevel.MEDIUM
    args_model = SetSceneArgs

    async def run(self, args: BaseModel, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        assert isinstance(args, SetSceneArgs)

        scene = ctx.scenes.get(args.scene)
        if scene is None:
            available = "、".join(ctx.scenes.names()) or "（未配置）"
            return SkillResult.failure(
                f"没有叫 {args.scene!r} 的场景。可用场景：{available}"
            )

        label = scene.label or args.scene
        commands: list[DeviceCommand] = []
        names: dict[str, str | None] = {}

        for step in scene.steps:
            try:
                device, spec = ctx.resolve(step.signal)
            except SignalError as exc:
                return SkillResult.failure(str(exc))

            human = ctx.label(step.signal)
            if step.state is not None:
                if not spec.kind.is_bit:
                    return SkillResult.failure(
                        f"场景 {args.scene!r} 的 {step.signal} 是数值量，不能用 state"
                    )
                value: PointValue = step.state
                target = "开" if step.state else "关"
            else:
                if spec.kind.is_bit:
                    return SkillResult.failure(
                        f"场景 {args.scene!r} 的 {step.signal} 是开关量，不能用 percent"
                    )
                percent = step.percent or 0.0
                low = spec.min_value if spec.min_value is not None else 0.0
                high = spec.max_value if spec.max_value is not None else 100.0
                value = round(low + (high - low) * (percent / 100.0), 3)
                target = f"{percent:g}%"

            names[spec.name] = human
            commands.append(
                DeviceCommand(
                    device_id=device.id,
                    point=spec.name,
                    value=value,
                    actor=ctx.actor,
                    reason=f"场景「{label}」：{human} → {target}",
                )
            )

        receipts = await ctx.gateway.write_many(commands, risk=self.risk)
        ok, detail = summarize_receipts(receipts, names)
        applied = sum(1 for receipt in receipts if receipt.ok)
        total = len(receipts)
        summary = f"场景「{label}」完成 {applied}/{total}：{detail}"
        return SkillResult(
            ok=ok,
            summary=summary,
            receipts=receipts,
            data={
                "scene": args.scene,
                "label": label,
                "applied": applied,
                "total": total,
            },
        )
