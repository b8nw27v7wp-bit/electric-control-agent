"""急停 Skill。

**不暴露给模型**（`exposed = False`）。

理由见 README 设计立场第 4 条：任何"让模型决定要不要急停"的设计都是错的。
它只通过确定性入口调用：

    CLI     switchboard stop [--device X]
    HTTP    POST /api/estop
    外部    急停按钮直连（不经本系统）

放在 skills 包里的唯一目的是复用统一的回执与摘要逻辑，
并让 `switchboard stop` 与其它操作共享同一条审计通道。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from switchboard.models import RiskLevel, SkillResult
from switchboard.skills.base import Skill, SkillContext
from switchboard.skills.builtin._helpers import summarize_receipts


class EmergencyStopArgs(BaseModel):
    device_id: str | None = Field(
        default=None,
        description="只停这台设备；留空表示停全部可写开关位点",
    )
    reason: str = Field(default="急停", description="触发原因，进审计日志")


class EmergencyStopSkill(Skill[EmergencyStopArgs]):
    name = "emergency_stop"
    description = "断开全部可写开关位点。仅限确定性入口调用，不对模型开放。"
    risk = RiskLevel.HIGH
    args_model = EmergencyStopArgs

    #: 关键：模型看不到它。
    exposed = False

    async def run(self, args: EmergencyStopArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        receipts = await ctx.gateway.emergency_stop(
            device_id=args.device_id,
            actor="estop",
            reason=args.reason,
        )
        if not receipts:
            return SkillResult.failure("没有找到任何可断开的开关点。")

        ok, summary = summarize_receipts(receipts)
        failed = [r for r in receipts if not r.ok]
        return SkillResult(
            ok=ok,
            summary=("急停完成。" if ok else f"急停部分失败（{len(failed)}/{len(receipts)}）：")
            + summary,
            receipts=receipts,
            data={"total": len(receipts), "failed": len(failed)},
        )
