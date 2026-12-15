"""Agent 主循环与工具分发。

循环形状很朴素，因为电控场景不需要长链推理：

    user → 模型 → (工具调用 | 最终答复)

硬约束：
- `max_steps` 默认 8。步数多通常意味着模型在瞎试，应该中止而不是让它继续。
- 同一轮的多个工具调用**串行**执行。并发写同一台设备会产生不可预期的交错，
  而变位频率限制是按单个点判定的，拦不住跨点的组合问题。
- 工具失败作为 `is_error` 结果回灌，让模型看到并自行纠正，而不是静默重试。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from switchboard.agent.llm import LLMClient
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver
from switchboard.gateway import CommandGateway
from switchboard.history import HistoryCatalog
from switchboard.models import (
    DeviceCommand,
    PendingConfirmation,
    ReceiptStatus,
    SceneConfig,
    SkillResult,
)
from switchboard.skills.base import SkillContext
from switchboard.skills.registry import SkillRegistry
from switchboard.state.shadow import ShadowState

if TYPE_CHECKING:
    from switchboard.scheduling.store import ScheduleStore
    from switchboard.weather.service import WeatherService

MAX_STEPS = 8


@dataclass
class TurnDeps:
    """一轮对话需要的全部依赖。显式传入，便于测试替换任意一件。"""

    llm: LLMClient
    skills: SkillRegistry
    registry: DeviceRegistry
    resolver: DeviceResolver
    gateway: CommandGateway
    shadow: ShadowState
    system_prompt: str
    scenes: SceneConfig = field(default_factory=SceneConfig)
    history: HistoryCatalog | None = None
    weather: WeatherService | None = None
    schedules: ScheduleStore | None = None
    session_id: str = "local"
    max_steps: int = MAX_STEPS
    transcript: list[dict[str, Any]] = field(default_factory=list)
    pending: list[PendingConfirmation] = field(default_factory=list)


async def run_turn(deps: TurnDeps, user_text: str) -> str:
    """处理一次用户输入，返回最终答复文本。"""
    messages = deps.transcript
    messages.append({"role": "user", "content": user_text})

    for _ in range(deps.max_steps):
        turn = await deps.llm.complete(
            system=deps.system_prompt,
            messages=messages,
            tools=deps.skills.tool_schemas(),
        )

        # 原样回灌：thinking 块与 tool_use 的配对不能被拆开
        if turn.raw_content:
            messages.append({"role": "assistant", "content": turn.raw_content})

        if not turn.tool_calls:
            return turn.text or "（模型没有给出答复）"

        results = []
        for call in turn.tool_calls:
            results.append(await _dispatch(call, deps))
        # 同一轮的全部结果必须在**一条** user 消息里回灌，
        # 拆成多条会让模型学会不再发起并行调用
        messages.append({"role": "user", "content": results})

    return (
        f"已达到单轮最大步数（{deps.max_steps}），已中止。"
        "请把任务拆得更具体一些，或检查是否有操作被反复拒绝。"
    )


async def _dispatch(call: Any, deps: TurnDeps) -> dict[str, Any]:
    """执行一次工具调用，返回 tool_result 块。"""
    if call.name not in deps.skills:
        return _error(call.id, f"未知工具 {call.name}。可用工具见工具列表。")

    skill = deps.skills.get(call.name)
    if not skill.exposed:
        return _error(call.id, f"工具 {call.name} 不对模型开放。")

    try:
        args = skill.args_model.model_validate(call.arguments)
    except ValidationError as exc:
        return _error(call.id, f"参数不合法：{exc.errors()[0]['msg'] if exc.errors() else exc}")

    ctx = SkillContext(
        gateway=deps.gateway,
        shadow=deps.shadow,
        registry=deps.registry,
        resolver=deps.resolver,
        scenes=deps.scenes,
        session_id=deps.session_id,
        history=deps.history,
        weather=deps.weather,
        schedules=deps.schedules,
        skill_registry=deps.skills,
    )

    try:
        result = await skill.run(args, ctx)
    except Exception as exc:  # noqa: BLE001 - 工具内部异常不能击穿循环
        return _error(call.id, f"工具执行异常：{type(exc).__name__}: {exc}")

    _collect_pending(result, ctx, deps)
    return _result(call.id, result)


def _collect_pending(result: SkillResult, ctx: SkillContext, deps: TurnDeps) -> None:
    """把待确认回执收进会话侧通道。

    这些信息**不会**进 tool_result：模型看不到 token，也就不可能自己确认。
    """
    seen = {item.token for item in deps.pending}
    for receipt in result.receipts:
        if receipt.status is not ReceiptStatus.CONFIRM_PENDING:
            continue
        decision = receipt.decision
        token = decision.confirm_token if decision is not None else None
        if not token or token in seen:
            continue
        command = DeviceCommand(
            device_id=receipt.device_id,
            point=receipt.point,
            value=receipt.requested,
            actor=ctx.actor,
            reason=f"人工确认：{decision.reason if decision else ''}",
        )
        deps.pending.append(
            PendingConfirmation(
                token=token,
                command=command,
                rule_id=decision.rule_id if decision else None,
                reason=decision.reason if decision else "",
            )
        )
        seen.add(token)


def _result(tool_use_id: str, result: SkillResult) -> dict[str, Any]:
    payload = json.dumps(
        {
            "ok": result.ok,
            "summary": result.summary,
            "data": result.data,
        },
        ensure_ascii=False,
        default=str,
    )
    block: dict[str, Any] = {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": payload,
    }
    if not result.ok:
        block["is_error"] = True
    return block


def _error(tool_use_id: str, message: str) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": message,
        "is_error": True,
    }
