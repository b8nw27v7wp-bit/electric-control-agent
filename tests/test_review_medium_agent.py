"""Review 中优先级第 15 条回归：异常/最大步数后 transcript 角色交替与可恢复性。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from support import make_resolver, make_rig

import switchboard.agent.loop as loop_module
from switchboard.agent.llm import LLMTurn, ToolCall
from switchboard.agent.session import AgentSession
from switchboard.config import default_skills
from switchboard.errors import LLMError
from switchboard.skills.registry import SkillRegistry


class ScriptedLLM:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def complete(self, *, system, messages, tools):
        self.calls.append({"messages": [dict(m) for m in messages]})
        if not self._outcomes:
            raise AssertionError("模型被多调用了一次：脚本已用完")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def make_session(llm, *, max_steps: int = 8) -> AgentSession:
    gateway, registry, _ = make_rig()
    return AgentSession(
        llm=llm,
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        max_steps=max_steps,
        session_id="medium-agent-test",
    )


def _tool_use_ids(message: dict[str, Any]) -> list[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    ids = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            ids.append(block["id"])
    return ids


def _tool_result_ids(message: dict[str, Any]) -> list[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        block["tool_use_id"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]


def assert_valid_transcript(messages: list[dict[str, Any]]) -> None:
    """Anthropic 风格合法性：user/assistant 交替、tool_use 与结果配对、assistant 收尾。"""
    assert messages, "transcript 不应为空"
    assert messages[0]["role"] == "user"
    for index in range(1, len(messages)):
        assert messages[index]["role"] != messages[index - 1]["role"], (
            f"messages[{index - 1}] 与 messages[{index}] 角色连续重复："
            f"{messages[index - 1]['role']}"
        )
    assert messages[-1]["role"] == "assistant", "一轮结束后必须以 assistant 收尾"
    for index, message in enumerate(messages):
        if message["role"] != "assistant":
            continue
        expected = _tool_use_ids(message)
        if not expected:
            continue
        assert index + 1 < len(messages), "tool_use 后必须紧跟 tool_result"
        following = messages[index + 1]
        assert following["role"] == "user"
        assert _tool_result_ids(following) == expected


def _call_turn(tool_id: str = "t1", name: str = "list_devices") -> LLMTurn:
    return LLMTurn(tool_calls=[ToolCall(id=tool_id, name=name, arguments={})])


def _reply(text: str) -> LLMTurn:
    return LLMTurn(text=text)


async def test_llm_exception_leaves_valid_tail_and_next_send_alternates() -> None:
    llm = ScriptedLLM(
        [
            _reply("第一轮正常答复"),
            LLMError("upstream timeout"),
            _reply("第二轮答复"),
        ]
    )
    session = make_session(llm)

    assert await session.send("你好") == "第一轮正常答复"
    with pytest.raises(LLMError, match="upstream timeout"):
        await session.send("再试一次")

    # 异常结束时不能停在 user：补 assistant 占位
    assert_valid_transcript(session.history)

    assert await session.send("第三次") == "第二轮答复"
    assert_valid_transcript(session.history)
    roles = [message["role"] for message in llm.calls[-1]["messages"]]
    assert roles == [
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]


async def test_llm_exception_after_tool_keeps_tool_result_and_valid_tail() -> None:
    llm = ScriptedLLM(
        [
            _call_turn("t1"),
            LLMError("network down"),
            _reply("继续"),
        ]
    )
    session = make_session(llm)

    with pytest.raises(LLMError, match="network down"):
        await session.send("列设备")

    assert_valid_transcript(session.history)
    # 已执行的工具结果保留下来，没有回滚丢掉副作用记录
    assert any(
        isinstance(message.get("content"), list)
        and any(
            isinstance(block, dict) and block.get("type") == "tool_result"
            for block in message["content"]
        )
        for message in session.history
    )

    assert await session.send("继续") == "继续"
    assert_valid_transcript(session.history)


async def test_max_steps_ends_with_assistant_and_next_send_is_valid() -> None:
    llm = ScriptedLLM(
        [
            _call_turn("t1"),
            _call_turn("t2"),
            _reply("新一轮答复"),
        ]
    )
    session = make_session(llm, max_steps=2)

    answer = await session.send("一直调工具")
    assert "最大步数" in answer
    assert_valid_transcript(session.history)
    assert session.history[-1] == {"role": "assistant", "content": answer}

    assert await session.send("换个说法") == "新一轮答复"
    assert_valid_transcript(session.history)
    roles = [message["role"] for message in llm.calls[-1]["messages"]]
    assert roles == [
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]


async def test_raw_content_absent_tool_call_synthesizes_assistant_blocks() -> None:
    llm = ScriptedLLM([_call_turn("t1"), _reply("完成")])
    session = make_session(llm)

    assert await session.send("列设备") == "完成"
    assert_valid_transcript(session.history)
    assistant = session.history[1]
    assert assistant["role"] == "assistant"
    content = assistant["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == "tool_use"
    assert content[0]["id"] == "t1"
    assert content[0]["name"] == "list_devices"


async def test_cancelled_between_tool_use_and_result_repairs_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = LLMTurn(
        tool_calls=[ToolCall(id="t1", name="list_devices", arguments={})],
        raw_content=[
            {"type": "tool_use", "id": "t1", "name": "list_devices", "input": {}}
        ],
    )
    llm = ScriptedLLM([raw, _reply("恢复后")])
    session = make_session(llm)

    async def cancel_dispatch(call, deps):
        raise asyncio.CancelledError

    monkeypatch.setattr(loop_module, "_dispatch", cancel_dispatch)
    with pytest.raises(asyncio.CancelledError):
        await session.send("列设备")

    # 悬空的 assistant tool_use 被补上 error tool_result，再补 assistant 占位
    assert_valid_transcript(session.history)
    assert session.history[-2]["role"] == "user"
    result = session.history[-2]["content"][0]
    assert result["type"] == "tool_result"
    assert result["tool_use_id"] == "t1"
    assert result["is_error"] is True

    monkeypatch.undo()
    assert await session.send("恢复") == "恢复后"
    assert_valid_transcript(session.history)


async def test_restored_transcript_after_aborted_turn_accepts_next_send() -> None:
    llm = ScriptedLLM([LLMError("boom")])
    session = make_session(llm)
    with pytest.raises(LLMError):
        await session.send("第一句")

    # 模拟服务重启：从落库的 transcript 恢复新会话
    llm2 = ScriptedLLM([_reply("恢复会话的答复")])
    gateway, registry, _ = make_rig()
    restored = AgentSession(
        llm=llm2,
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        session_id="medium-agent-test",
        messages=list(session.history),
    )

    assert await restored.send("第二句") == "恢复会话的答复"
    assert_valid_transcript(restored.history)


async def test_overflow_retry_leaves_valid_history() -> None:
    llm = ScriptedLLM(
        [
            LLMError("prompt is too long: maximum context length exceeded"),
            _reply("恢复后的答复"),
        ]
    )
    session = make_session(llm)

    assert await session.send("你好") == "恢复后的答复"
    assert_valid_transcript(session.history)
    assert session.history[0] == {"role": "user", "content": "你好"}
