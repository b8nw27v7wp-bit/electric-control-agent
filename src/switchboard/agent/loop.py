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

#: 非正常结束（模型异常/取消）时补在 transcript 末尾的 assistant 占位文本。
#: 作用不是给用户看，而是保持 user/assistant 交替与 tool_use/tool_result 配对，
#: 避免下一轮或恢复后的历史被 provider 拒绝。
_ABORTED_TURN_TEXT = "（本轮因模型调用失败或中断而中止；已执行的工具结果仍保留在会话历史中。）"

#: 模型输出被 max_tokens 截断时的明确提示。截断的文本/工具调用都不完整，
#: 不能当作最终答复返回，也不能下发被截断的工具调用。
_TRUNCATED_TURN_TEXT = (
    "模型输出被 max_tokens 截断，本轮已中止；被截断的文本与工具调用均未采用。"
    "请缩短请求或拆分为更小的步骤后重试。"
)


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


def _tool_use_ids(message: dict[str, Any]) -> list[str]:
    """列出一条 assistant 消息里尚未得到 tool_result 的 tool_use id。"""
    content = message.get("content")
    if not isinstance(content, list):
        return []
    ids: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            call_id = block.get("id")
            if isinstance(call_id, str) and call_id:
                ids.append(call_id)
        elif block.get("_openai_message"):
            for index, call in enumerate(block.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                # 与 openai_compat._tool_calls_of 的兜底保持一致：
                # 缺失/空 id 的调用在 ToolCall 侧合成 call_{index}。
                raw_id = call.get("id")
                if isinstance(raw_id, str) and raw_id:
                    ids.append(raw_id)
                elif raw_id:
                    ids.append(str(raw_id))
                else:
                    ids.append(f"call_{index}")
    return ids


def _assistant_message(turn: Any) -> dict[str, Any]:
    """把一次模型回复转成 transcript 里的 assistant 消息。

    有 `raw_content` 时原样回灌（thinking/tool_use 配对不能拆）；没有时按
    tool_calls 合成 Anthropic 形态的 content blocks，保证下一轮消息角色合法
    （否则 user 文本后直接跟 tool_result 用户消息，会形成连续 user）。
    """
    if turn.raw_content:
        return {"role": "assistant", "content": turn.raw_content}
    if turn.tool_calls:
        blocks: list[dict[str, Any]] = []
        if turn.text:
            blocks.append({"type": "text", "text": turn.text})
        for call in turn.tool_calls:
            blocks.append(
                {
                    "type": "tool_use",
                    "id": call.id,
                    "name": call.name,
                    "input": dict(call.arguments),
                }
            )
        return {"role": "assistant", "content": blocks}
    return {"role": "assistant", "content": turn.text or "（模型没有给出答复）"}


def _append_assistant(messages: list[dict[str, Any]], content: Any) -> None:
    """仅当末尾停在 user 消息时补一条 assistant，保持角色交替。"""
    if messages and messages[-1].get("role") == "user":
        messages.append({"role": "assistant", "content": content})


def _repair_aborted_transcript(messages: list[dict[str, Any]]) -> None:
    """异常/取消后修复 transcript 尾部，保证可继续发送且可落库恢复。

    两种悬空形态：
    - 末尾是 user（纯文本或 tool_result）：补 assistant 占位；
    - 末尾是带 tool_use 的 assistant，但工具结果还没回灌：先补每个 tool_use
      的 error tool_result（同一条 user 消息），再补 assistant 占位。
    """
    if not messages:
        return
    last = messages[-1]
    if last.get("role") == "assistant":
        ids = _tool_use_ids(last)
        if ids:
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": "本轮在工具结果返回前被中断，未取回结果",
                            "is_error": True,
                        }
                        for call_id in ids
                    ],
                }
            )
            messages.append({"role": "assistant", "content": _ABORTED_TURN_TEXT})
        return
    if last.get("role") == "user":
        messages.append({"role": "assistant", "content": _ABORTED_TURN_TEXT})


async def run_turn(deps: TurnDeps, user_text: str) -> str:
    """处理一次用户输入，返回最终答复文本。

    正常返回或异常抛出后，`deps.transcript` 都以 assistant 消息收尾且角色
    交替合法（异常路径补占位 assistant / 缺失的 tool_result），调用方无需
    再清理即可继续下一轮或持久化。
    """
    messages = deps.transcript
    messages.append({"role": "user", "content": user_text})
    try:
        return await _run_steps(deps, messages)
    except BaseException:
        _repair_aborted_transcript(messages)
        raise


async def _run_steps(deps: TurnDeps, messages: list[dict[str, Any]]) -> str:
    for _ in range(deps.max_steps):
        turn = await deps.llm.complete(
            system=deps.system_prompt,
            messages=messages,
            tools=deps.skills.tool_schemas(),
        )

        # 原样回灌：thinking 块与 tool_use 的配对不能被拆开
        messages.append(_assistant_message(turn))

        if turn.stop_reason == "max_tokens":
            # 输出被截断：不把半截文本当最终答复，也不执行可能被截断的工具调用。
            # 先把悬空的 tool_use 补成 error tool_result，保持下一轮 transcript 合法。
            ids = _tool_use_ids(messages[-1])
            if ids:
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": call_id,
                                "content": "模型输出被 max_tokens 截断，本工具调用未执行",
                                "is_error": True,
                            }
                            for call_id in ids
                        ],
                    }
                )
            if messages[-1].get("role") == "user":
                messages.append({"role": "assistant", "content": _TRUNCATED_TURN_TEXT})
            return _TRUNCATED_TURN_TEXT

        if not turn.tool_calls:
            return turn.text or "（模型没有给出答复）"

        results = []
        for index, call in enumerate(turn.tool_calls):
            try:
                results.append(await _dispatch(call, deps))
            except BaseException:
                # 已完成的工具结果必须回灌：丢弃会让修复逻辑把全部调用标成
                # "未取回结果"，模型可能重复执行已经生效的写入。
                for remaining in turn.tool_calls[index:]:
                    results.append(
                        _error(remaining.id, "本轮在工具结果返回前被中断，未取回结果")
                    )
                messages.append({"role": "user", "content": results})
                raise
        # 同一轮的全部结果必须在**一条** user 消息里回灌，
        # 拆成多条会让模型学会不再发起并行调用
        messages.append({"role": "user", "content": results})

    answer = (
        f"已达到单轮最大步数（{deps.max_steps}），已中止。"
        "请把任务拆得更具体一些，或检查是否有操作被反复拒绝。"
    )
    # 最后一次迭代留下的是 tool_result 的 user 消息，必须补 assistant 收尾
    _append_assistant(messages, answer)
    return answer


async def _dispatch(call: Any, deps: TurnDeps) -> dict[str, Any]:
    """执行一次工具调用，返回 tool_result 块。"""
    if call.name not in deps.skills:
        return _error(call.id, f"未知工具 {call.name}。可用工具见工具列表。")

    arguments_error = getattr(call, "arguments_error", None)
    if arguments_error:
        # 上游参数解析失败：直接回错，不能用空参数继续校验/执行（无参 Skill 会被误触发）。
        return _error(call.id, f"工具参数解析失败（未执行）：{arguments_error}")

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
