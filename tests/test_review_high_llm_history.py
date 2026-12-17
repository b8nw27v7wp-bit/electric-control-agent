"""Review 高优先级第 11 条回归：Anthropic 适配器的错误归一化与 content block 序列化。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel
from support import make_resolver, make_rig

from switchboard.agent.llm import AnthropicLLM
from switchboard.agent.session import AgentSession, _looks_like_context_overflow
from switchboard.config import default_skills
from switchboard.errors import LLMError
from switchboard.history import ChatSession, HistoryError, HistoryStore, _json_safe
from switchboard.skills.registry import SkillRegistry


class TextBlock(BaseModel):
    type: str = "text"
    text: str
    citations: list[Any] | None = None


class ThinkingBlock(BaseModel):
    type: str = "thinking"
    thinking: str
    signature: str


class ToolUseBlock(BaseModel):
    type: str = "tool_use"
    id: str
    name: str
    input: dict[str, Any]


class FakeMessages:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeAnthropicClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self.messages = FakeMessages(outcomes)


def _anthropic_error(name: str, message: str, status_code: int | None) -> Exception:
    """不依赖 anthropic 包构造与 SDK 异常同形同名的测试替身。"""

    class _Base(Exception):
        __module__ = "anthropic._exceptions"

        def __init__(self, text: str, status: int | None) -> None:
            super().__init__(text)
            self.status_code = status

    cls = type(name, (_Base,), {"__module__": "anthropic._exceptions"})
    return cls(message, status_code)


def _response(content: list[Any], stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(content=content, stop_reason=stop_reason)


async def test_anthropic_content_blocks_serialized_to_plain_dicts() -> None:
    response = _response(
        [
            ThinkingBlock(thinking="先看状态", signature="sig-1"),
            TextBlock(text="正在开灯"),
            ToolUseBlock(id="tool-1", name="set_switch", input={"target": "light"}),
        ],
        stop_reason="tool_use",
    )
    client = FakeAnthropicClient([response])
    llm = AnthropicLLM(model="claude-opus-5-5", client=client)

    turn = await llm.complete(system="sys", messages=[], tools=[])

    assert turn.text == "正在开灯"
    assert [call.id for call in turn.tool_calls] == ["tool-1"]
    assert turn.tool_calls[0].arguments == {"target": "light"}
    assert all(isinstance(block, dict) for block in turn.raw_content)
    # thinking/signature 与 tool_use/input 必须原样保留；未出现的可选字段不写 null
    assert turn.raw_content[0] == {
        "type": "thinking",
        "thinking": "先看状态",
        "signature": "sig-1",
    }
    assert turn.raw_content[1] == {"type": "text", "text": "正在开灯"}
    assert turn.raw_content[2] == {
        "type": "tool_use",
        "id": "tool-1",
        "name": "set_switch",
        "input": {"target": "light"},
    }
    # 可直接落 JSON 历史库
    assert json.loads(json.dumps(turn.raw_content, allow_nan=False)) == turn.raw_content


async def test_anthropic_refusal_blocks_are_serializable() -> None:
    client = FakeAnthropicClient([_response([TextBlock(text="拒绝")], "refusal")])
    llm = AnthropicLLM(client=client)

    turn = await llm.complete(system="sys", messages=[], tools=[])

    assert turn.stop_reason == "refusal"
    assert turn.raw_content == [{"type": "text", "text": "拒绝"}]


async def test_anthropic_bad_request_normalized_and_overflow_hint_kept() -> None:
    error = _anthropic_error(
        "BadRequestError",
        "prompt is too long: 250000 tokens > 200000 maximum",
        400,
    )
    client = FakeAnthropicClient([error])
    llm = AnthropicLLM(model="claude-opus-5-5", client=client)

    with pytest.raises(LLMError) as exc_info:
        await llm.complete(system="sys", messages=[], tools=[])

    message = str(exc_info.value)
    assert "HTTP 400" in message
    assert "prompt is too long" in message
    assert _looks_like_context_overflow(exc_info.value) is True
    assert exc_info.value.__cause__ is error


async def test_anthropic_other_sdk_errors_normalized() -> None:
    # 429/连接失败按重试策略属于瞬时故障；这里只验证归一化文案，关闭重试保持单次调用。
    for name, status in (("RateLimitError", 429), ("AuthenticationError", 401)):
        client = FakeAnthropicClient([_anthropic_error(name, "upstream said no", status)])
        llm = AnthropicLLM(client=client, max_retries=0)
        with pytest.raises(LLMError, match=f"HTTP {status}"):
            await llm.complete(system="sys", messages=[], tools=[])

    connection = _anthropic_error("APIConnectionError", "connection reset", None)
    llm = AnthropicLLM(client=FakeAnthropicClient([connection]), max_retries=0)
    with pytest.raises(LLMError, match="请求失败"):
        await llm.complete(system="sys", messages=[], tools=[])


async def test_anthropic_timeout_still_normalized() -> None:
    llm = AnthropicLLM(
        timeout_s=3,
        client=FakeAnthropicClient([TimeoutError()]),
        max_retries=0,
    )
    with pytest.raises(LLMError, match="超时"):
        await llm.complete(system="sys", messages=[], tools=[])


async def test_session_recovers_from_anthropic_context_overflow() -> None:
    gateway, registry, _ = make_rig()
    llm = AnthropicLLM(
        client=FakeAnthropicClient(
            [
                _anthropic_error(
                    "BadRequestError",
                    "prompt is too long: maximum context length exceeded",
                    400,
                ),
                _response([TextBlock(text="恢复后的答复")]),
            ]
        )
    )
    session = AgentSession(
        llm=llm,
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        session_id="overflow-test",
    )

    answer = await session.send("你好")

    assert answer == "恢复后的答复"
    assert len(llm._client.messages.calls) == 2
    assert session.history[0] == {"role": "user", "content": "你好"}


async def test_session_history_with_anthropic_blocks_persists(tmp_path) -> None:
    gateway, registry, _ = make_rig()
    llm = AnthropicLLM(
        client=FakeAnthropicClient(
            [_response([ThinkingBlock(thinking="想", signature="s"), TextBlock(text="好的")])]
        )
    )
    session = AgentSession(
        llm=llm,
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        session_id="persist-test",
    )
    await session.send("开灯")
    assert all(isinstance(block, dict) for block in session.history[-1]["content"])

    chats = HistoryStore(tmp_path).chats
    saved = chats.append_turn(
        "persist-test",
        user_text="开灯",
        reply_text="好的",
        transcript=session.history,
    )
    loaded = chats.load("persist-test")
    assert loaded is not None
    assert loaded.session_id == saved.session_id
    assert loaded.transcript == session.history


def test_json_safe_converts_pydantic_models() -> None:
    block = ToolUseBlock(id="t1", name="set_switch", input={"nested": [TextBlock(text="x")]})
    safe = _json_safe({"role": "assistant", "content": [block]})
    encoded = json.dumps(safe, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["content"][0]["type"] == "tool_use"
    assert decoded["content"][0]["input"] == {"nested": [{"type": "text", "text": "x"}]}


def test_chat_store_save_wraps_unserializable_transcript(tmp_path) -> None:
    chats = HistoryStore(tmp_path).chats
    record = ChatSession(
        session_id="bad-transcript",
        transcript=[{"role": "user", "content": object()}],
    )

    with pytest.raises(HistoryError, match="无法序列化"):
        chats.save(record)
    assert chats.load("bad-transcript") is None
