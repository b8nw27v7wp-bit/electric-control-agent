"""设备清单与抄表类 Skill（只读）。

抄表同样走信号名：模型读 `total_power`，不读 `energy_meter.power_total`。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from switchboard.errors import SignalError
from switchboard.models import PointReading, Quality, RiskLevel, SkillResult
from switchboard.skills.base import Skill, SkillContext


class ListDevicesArgs(BaseModel):
    """无参数。"""


class ListDevicesSkill(Skill[ListDevicesArgs]):
    name = "list_devices"
    description = (
        "列出可用设备与信号名。在不确定某个信号该叫什么时先调用它，不要猜测。"
    )
    risk = RiskLevel.READ
    args_model = ListDevicesArgs

    async def run(self, args: ListDevicesArgs, ctx: SkillContext) -> SkillResult:
        device_lines = [
            f"- {device.id}  {device.profile.name}  "
            f"（{len(device.profile.points)} 个点，{device.profile.transport.describe()}）"
            for device in ctx.registry.all()
        ]
        scene_lines = [
            f"- {name}  {scene.label or name}：{scene.description or '无描述'}"
            for name, scene in sorted(ctx.scenes.scenes.items())
        ]
        summary = (
            "## 设备\n"
            + "\n".join(device_lines)
            + "\n\n## 信号\n"
            + ctx.resolver.catalog()
            + "\n\n## 场景\n"
            + ("\n".join(scene_lines) if scene_lines else "（未配置场景）")
        )
        return SkillResult.success(
            summary,
            data={
                "devices": ctx.registry.ids(),
                "signals": ctx.resolver.names(),
                "scenes": ctx.scenes.names(),
            },
        )


class ReadMeterArgs(BaseModel):
    targets: list[str] = Field(
        description="信号名列表，如 ['total_power', 'voltage_l_n']"
    )


class ReadMeterSkill(Skill[ReadMeterArgs]):
    name = "read_meter"
    description = (
        "读取电表、传感器等设备的实时数值。用户询问电压、电流、功率、温度、"
        "或某个读数的当前值时使用。targets 用 list_devices 里列出的信号名。"
    )
    risk = RiskLevel.READ
    args_model = ReadMeterArgs

    async def run(self, args: ReadMeterArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)

        if not args.targets:
            return SkillResult.failure("targets 不能为空。可用信号见 list_devices。")

        readings: list[tuple[str, PointReading]] = []
        for signal in args.targets:
            try:
                device, spec = ctx.resolve(signal)
            except SignalError as exc:
                return SkillResult.failure(str(exc))
            readings.append((signal, await ctx.read(device.id, spec.name)))

        lines = []
        for signal, reading in readings:
            unit = f" {reading.unit}" if reading.unit else ""
            flag = "" if reading.quality is Quality.GOOD else f"（{reading.quality.value}）"
            lines.append(f"{signal} = {reading.value}{unit}{flag}")

        degraded = any(r.quality is not Quality.GOOD for _, r in readings)
        return SkillResult(
            ok=True,
            summary="读数：\n" + "\n".join(lines),
            data={
                "readings": [
                    {
                        "signal": signal,
                        "value": reading.value,
                        "unit": reading.unit,
                        "quality": reading.quality.value,
                        "read_at": reading.read_at.isoformat(),
                    }
                    for signal, reading in readings
                ],
                "degraded": degraded,
            },
        )
