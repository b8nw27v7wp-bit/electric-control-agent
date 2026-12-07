"""会话：持有对话历史与依赖，向调用方暴露 `send()`。"""

from __future__ import annotations

from uuid import uuid4

from switchboard.agent.context import build_system_prompt
from switchboard.agent.llm import LLMClient
from switchboard.agent.loop import MAX_STEPS, TurnDeps, run_turn
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver
from switchboard.gateway import CommandGateway
from switchboard.skills.registry import SkillRegistry
from switchboard.state.shadow import ShadowState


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
        session_id: str | None = None,
        max_steps: int = MAX_STEPS,
        extra_prompt: str = "",
    ) -> None:
        self.session_id = session_id or f"session-{uuid4().hex[:6]}"
        self.messages: list[dict] = []
        self._deps = TurnDeps(
            llm=llm,
            skills=skills,
            registry=registry,
            resolver=resolver,
            gateway=gateway,
            shadow=shadow,
            system_prompt="",
            session_id=self.session_id,
            max_steps=max_steps,
            transcript=self.messages,
        )
        self._extra_prompt = extra_prompt

    @property
    def history(self) -> list[dict]:
        return self.messages

    def reset(self) -> None:
        self.messages.clear()

    async def send(self, text: str) -> str:
        """处理一次用户输入。

        每轮重新装配系统提示——影子状态在两次输入之间会变，
        让模型看到过时的状态比看不到状态更糟。
        """
        self._deps.system_prompt = build_system_prompt(
            registry=self._deps.registry,
            skills=self._deps.skills,
            shadow=self._deps.shadow,
            resolver=self._deps.resolver,
            extra=self._extra_prompt,
        )
        return await run_turn(self._deps, text)
