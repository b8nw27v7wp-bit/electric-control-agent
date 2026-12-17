"""会话：持有对话历史与依赖，向调用方暴露 `send()`。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from switchboard.agent.context import build_system_prompt
from switchboard.agent.llm import LLMClient
from switchboard.agent.loop import MAX_STEPS, TurnDeps, run_turn
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver
from switchboard.errors import LLMError
from switchboard.gateway import CommandGateway
from switchboard.history import HistoryCatalog
from switchboard.models import PendingConfirmation, SceneConfig
from switchboard.skills.registry import SkillRegistry
from switchboard.state.shadow import ShadowState

if TYPE_CHECKING:
    from switchboard.scheduling.store import ScheduleStore
    from switchboard.weather.service import WeatherService

#: 保留的最大消息条数。每次 `send()` 前从最老的整轮开始裁剪（保留
#: tool_use/tool_result 配对），避免长会话把上下文撑爆。
MAX_HISTORY_MESSAGES = 200

#: provider 报"上下文超限"时的典型措辞。命中后清空历史重试一次。
#: 覆盖 Anthropic/OpenAI 英文措辞，以及通义千问等兼容口的输入长度报错。
_CONTEXT_OVERFLOW_HINTS = (
    "context length",
    "context_length",
    "context window",
    "maximum context",
    "too many tokens",
    "token limit",
    "tokens exceed",
    "prompt is too long",
    "input is too long",
    "input length",
    "range of input length",
    "maximum length",
    "exceeds the maximum",
    "too long",
    "上下文",
    "过长",
)


def _is_turn_start_user_message(message: dict[str, Any]) -> bool:
    """是否为新一轮用户输入的开头（user 且不含 tool_result 块）。

    普通文本 user 消息，或只含非 tool_result 块的 user 消息。tool_result
    消息是对上一条 assistant tool_use 的应答，不能作为裁剪边界。
    """
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not any(
            isinstance(block, dict) and block.get("type") == "tool_result"
            for block in content
        )
    return False


def _trim_history(messages: list[dict[str, Any]], limit: int) -> None:
    """从最老的整轮开始裁剪，保留 tool_use/tool_result 配对。

    只从"新一轮 user 输入"处切：assistant 的 tool_use 与紧随其后的
    tool_result 必须成对保留，否则 provider 会拒绝整段历史。
    找不到安全裁剪边界时不拆配对，直接清空历史（空历史始终合法）。
    """
    while len(messages) > limit:
        cut = next(
            (
                index
                for index in range(1, len(messages))
                if _is_turn_start_user_message(messages[index])
            ),
            None,
        )
        if cut is None:
            messages.clear()
            return
        del messages[:cut]


def _looks_like_context_overflow(exc: LLMError) -> bool:
    text = str(exc).lower()
    return any(hint in text for hint in _CONTEXT_OVERFLOW_HINTS)


class AgentSession:
    def __init__(
        self,
        *,
        llm: LLMClient,
        skills: SkillRegistry,
        registry: DeviceRegistry,
        resolver: DeviceResolver,
        gateway: CommandGateway,
        shadow: ShadowState,
        scenes: SceneConfig | None = None,
        history: HistoryCatalog | None = None,
        weather: WeatherService | None = None,
        schedules: ScheduleStore | None = None,
        schedule_timezone: str = "Asia/Shanghai",
        session_id: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        max_steps: int = MAX_STEPS,
        extra_prompt: str = "",
    ) -> None:
        self.session_id = session_id or f"session-{uuid4().hex[:6]}"
        # `messages` 用于从历史存档恢复会话上下文；调用方负责保证结构合法。
        self.messages: list[dict[str, Any]] = list(messages or [])
        self._pending: list[PendingConfirmation] = []
        self._deps = TurnDeps(
            llm=llm,
            skills=skills,
            registry=registry,
            resolver=resolver,
            gateway=gateway,
            shadow=shadow,
            system_prompt="",
            scenes=scenes or SceneConfig(),
            history=history,
            weather=weather,
            schedules=schedules,
            session_id=self.session_id,
            max_steps=max_steps,
            transcript=self.messages,
            pending=self._pending,
        )
        self._extra_prompt = extra_prompt
        self._schedule_timezone = schedule_timezone
        # 串行化同一会话的 `send()`：并发轮次会交错改写 transcript（出现连续
        # user 或拆散的 tool 配对），并在轮次开始时清掉另一轮刚产生的 `_pending`。
        # 不绑定事件循环，首次使用时懒绑定（Python 3.10+ 的 asyncio.Lock 语义）。
        self._send_lock = asyncio.Lock()

    @property
    def history(self) -> list[dict[str, Any]]:
        return self.messages

    @property
    def pending_confirmations(self) -> list[PendingConfirmation]:
        """本轮产生的待确认操作。只在服务端/人工界面流转，不进模型上下文。"""
        return list(self._pending)

    def reset(self) -> None:
        self.messages.clear()
        self._pending.clear()

    def clear_pending(self) -> None:
        """作废本轮收集的待确认操作（急停时由服务端调用）。"""
        self._pending.clear()

    async def aclose(self) -> None:
        """释放模型客户端等外部资源。可重复调用；客户端没有 `aclose` 时是空操作。"""
        close = getattr(self._deps.llm, "aclose", None)
        if close is not None:
            await close()

    async def send(self, text: str) -> str:
        """处理一次用户输入。

        每轮重新装配系统提示——影子状态在两次输入之间会变，
        让模型看到过时的状态比看不到状态更糟。历史超过上限时从最老的整轮裁掉；
        provider 报上下文超限时清空历史重试一次，避免该会话永久失败。

        同一会话的并发 `send()` 按会话内锁串行执行：后到的调用等待前一轮结束，
        不会交错改写 transcript 或清掉前一轮的待确认操作。
        """
        async with self._send_lock:
            return await self._send_locked(text)

    async def _send_locked(self, text: str) -> str:
        """`send()` 的锁内主体；调用方必须已持有 `_send_lock`。"""
        self._pending.clear()
        _trim_history(self.messages, MAX_HISTORY_MESSAGES)
        self._deps.system_prompt = build_system_prompt(
            registry=self._deps.registry,
            skills=self._deps.skills,
            shadow=self._deps.shadow,
            resolver=self._deps.resolver,
            extra=self._extra_prompt,
            stale_after=self._deps.gateway.staleness,
            timezone=self._schedule_timezone,
        )
        start = len(self.messages)
        try:
            return await run_turn(self._deps, text)
        except LLMError as exc:
            if not _looks_like_context_overflow(exc) or not self.messages:
                raise
            # 不带工具重放：本轮若已经执行过工具，重跑模型会让同一个物理动作
            # 可能执行第二次。此时清空历史并让用户重新发起。
            executed_tools = any(
                isinstance(message.get("content"), list)
                and any(
                    isinstance(block, dict) and block.get("type") == "tool_result"
                    for block in message["content"]
                )
                for message in self.messages[start:]
            )
            self.messages.clear()
            self._pending.clear()
            if executed_tools:
                raise LLMError(
                    "会话上下文超限，且本轮已执行过设备操作；已清空历史，请重新发送指令"
                ) from exc
            # 第一轮就超限：没有任何副作用，清空历史后重试一次。
            return await run_turn(self._deps, text)
