"""LLM 适配层。

Agent 循环只依赖 `LLMClient` 协议，不依赖任何具体厂商。
换模型 = 换一个实现了 `complete()` 的类，其余代码不动。

`AnthropicLLM` 针对当前默认模型（Claude Opus 5.5）做了三个必要的适配：
- `tool_choice` 只能是 `auto`（该模型拒绝 any/tool），参数合法性靠 `strict: true` 保证
- thinking 不能禁用，深度用 `output_config.effort` 控制
- 工具结果与思考块必须原样回灌，所以 `raw_content` 保存未加工的 content blocks
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from switchboard.errors import LLMError

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
DEFAULT_MAX_TOKENS = 16000


class ToolCall(BaseModel):
    """模型发起的一次工具调用。"""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class LLMTurn(BaseModel):
    """一次模型回复的归一化形态。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    stop_reason: str = "end_turn"
    #: 未加工的 content blocks，必须原样追加回 messages。
    #: 丢掉它会导致下一轮丢失 thinking 块与 tool_use 的配对关系。
    raw_content: list[Any] = Field(default_factory=list, repr=False)


@runtime_checkable
class LLMClient(Protocol):
    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMTurn: ...


class AnthropicLLM:
    """Anthropic Messages API 适配器。"""

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        effort: str = DEFAULT_EFFORT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        timeout_s: float = 60.0,
        api_key: str | None = None,
        client: Any | None = None,
    ) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise RuntimeError(
                "需要 anthropic 包：pip install -e '.[llm]'"
            ) from exc

        self._model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self._timeout_s = timeout_s
        self._client = client or anthropic.AsyncAnthropic(
            # 传进来的是 resolve_api_key() 的结果（环境变量优先、本地覆盖兜底）；
            # None 时交给 SDK 自己读 ANTHROPIC_API_KEY
            api_key=api_key or None,
            timeout=timeout_s,
        )

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMTurn:
        try:
            async with asyncio.timeout(self._timeout_s):
                response = await self._client.messages.create(
                    model=self._model,
                    max_tokens=self.max_tokens,
                    system=system,
                    messages=messages,
                    # 不传 tool_choice：Opus 5.5 拒绝 any/tool，auto 是唯一合法值
                    tools=tools,
                    # thinking 不能禁用；深度由 effort 控制
                    thinking={"type": "adaptive"},
                    output_config={"effort": self.effort},
                )
        except TimeoutError as exc:
            raise LLMError(f"模型调用超时（{self._timeout_s:g}s）") from exc

        if response.stop_reason == "refusal":
            return LLMTurn(
                text="模型拒绝了这次请求。请换一种表述，或转人工处理。",
                stop_reason="refusal",
                raw_content=list(response.content),
            )

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                calls.append(
                    ToolCall(id=block.id, name=block.name, arguments=dict(block.input))
                )

        return LLMTurn(
            text="".join(text_parts),
            tool_calls=calls,
            stop_reason=response.stop_reason,
            raw_content=list(response.content),
        )

    async def aclose(self) -> None:
        close = getattr(self._client, "close", None)
        if close is not None:
            await close()


class EchoLLM:
    """离线占位实现。

    不做任何推理，把最后一次工具结果原样回显。
    用途：在没有 API key 的环境里验证循环与分发逻辑是否通。
    """

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMTurn:
        last = messages[-1] if messages else None
        content = last.get("content") if isinstance(last, dict) else None
        if isinstance(content, list) and content and isinstance(content[0], dict):
            return LLMTurn(text=f"[echo] {content[0].get('content', '')}")
        return LLMTurn(text="[echo] 收到。当前为离线模式，未调用模型。")
