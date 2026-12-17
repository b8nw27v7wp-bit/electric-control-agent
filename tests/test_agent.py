"""Agent 循环与确认回路（harness-plan M4.1–M4.5）。

用一个脚本化假模型驱动，诊断的是循环本身：工具结果怎么回灌、错误怎么让模型看见、
同一轮多调用是否串行、步数超限是否中止、确认 token 会不会漏进 tool_result。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError
from support import interlock_config, make_context, make_resolver, make_rig

from switchboard.agent.llm import LLMTurn, ToolCall
from switchboard.agent.session import AgentSession
from switchboard.config import default_skills
from switchboard.models import PointReading, Quality, ReceiptStatus, utcnow
from switchboard.policy.engine import PolicyConfig
from switchboard.skills.builtin.switch import SetSwitchesArgs, SetSwitchesSkill
from switchboard.skills.registry import SkillRegistry


class ScriptedLLM:
    """按脚本返回的假模型；顺带记下每次收到的完整输入。"""

    def __init__(self, turns: list[LLMTurn]) -> None:
        self._turns = list(turns)
        self.calls: list[dict] = []

    async def complete(self, *, system, messages, tools):
        self.calls.append(
            {"system": system, "messages": [dict(m) for m in messages], "tools": tools}
        )
        if not self._turns:
            raise AssertionError("模型被多调用了一次：脚本已用完")
        return self._turns.pop(0)


def call(tool_id: str, name: str, **arguments) -> LLMTurn:
    return LLMTurn(tool_calls=[ToolCall(id=tool_id, name=name, arguments=arguments)])


def reply(text: str) -> LLMTurn:
    return LLMTurn(text=text)


def make_session(llm, *, policy=None, scenes=None, max_steps: int = 8):
    gateway, registry, _ = make_rig(policy)
    session = AgentSession(
        llm=llm,
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        scenes=scenes,
        max_steps=max_steps,
        session_id="test",
    )
    return session, gateway, registry


def tool_result_block(messages: list[dict], index: int) -> dict:
    content = messages[index]["content"]
    assert isinstance(content, list), "工具结果必须以块列表回灌"
    return content[0]


# --------------------------------------------------------------------------- #
# 基本回路
# --------------------------------------------------------------------------- #


async def test_tool_then_final_answer() -> None:
    llm = ScriptedLLM(
        [
            call("t1", "set_switch", target="light", on=True),
            reply("灯已打开，回读确认。"),
        ]
    )
    session, gateway, registry = make_session(llm)
    await registry.connect_all()

    answer = await session.send("把灯打开")

    assert answer == "灯已打开，回读确认。"
    # 第二次请求里必须带着上一轮的工具结果
    second = llm.calls[1]["messages"]
    block = tool_result_block(second, -1)
    assert block["type"] == "tool_result"
    assert block["tool_use_id"] == "t1"
    assert '"ok": true' in block["content"]
    assert "is_error" not in block, "成功结果不该被标成错误"

    assert gateway.shadow.get("board", "r1").value is True


async def test_plain_text_turn_returns_immediately() -> None:
    llm = ScriptedLLM([reply("你好，我可以帮你开关回路。")])
    session, _, _ = make_session(llm)

    assert await session.send("你好") == "你好，我可以帮你开关回路。"
    assert len(llm.calls) == 1


# --------------------------------------------------------------------------- #
# 错误回灌
# --------------------------------------------------------------------------- #


async def test_unknown_tool_is_fed_back_as_error() -> None:
    llm = ScriptedLLM([call("t1", "drop_table"), reply("没有这个工具。")])
    session, _, _ = make_session(llm)

    await session.send("删库")

    block = tool_result_block(llm.calls[1]["messages"], -1)
    assert block["is_error"] is True
    assert "未知工具" in block["content"]


async def test_invalid_arguments_are_fed_back_as_error() -> None:
    llm = ScriptedLLM(
        [call("t1", "set_switch", target="light"), reply("参数不对。")]  # 缺 on
    )
    session, _, _ = make_session(llm)

    await session.send("开灯")

    block = tool_result_block(llm.calls[1]["messages"], -1)
    assert block["is_error"] is True
    assert "参数不合法" in block["content"]


async def test_business_failure_is_an_error_result() -> None:
    llm = ScriptedLLM(
        [call("t1", "set_switch", target="garage", on=True), reply("没有这个信号。")]
    )
    session, _, _ = make_session(llm)

    await session.send("开车库灯")

    block = tool_result_block(llm.calls[1]["messages"], -1)
    assert block["is_error"] is True
    assert "garage" in block["content"]


async def test_policy_rejection_is_visible_to_model() -> None:
    llm = ScriptedLLM(
        [call("t1", "set_switch", target="light", on=True), reply("被互锁拦下了。")]
    )
    session, gateway, registry = make_session(llm, policy=interlock_config())
    await registry.connect_all()
    await gateway.read("board", "gate")  # 总闸闭合

    await session.send("开灯")

    block = tool_result_block(llm.calls[1]["messages"], -1)
    assert block["is_error"] is True
    assert "总闸闭合" in block["content"]


async def test_wrong_skill_for_point_kind_is_explained() -> None:
    llm = ScriptedLLM([call("t1", "set_level", target="light", percent=10), reply("好的。")])
    session, _, registry = make_session(llm)
    await registry.connect_all()

    await session.send("把灯调到 10%")

    block = tool_result_block(llm.calls[1]["messages"], -1)
    assert block["is_error"] is True
    assert "set_switch" in block["content"], "要告诉模型该换哪个工具"


# --------------------------------------------------------------------------- #
# 并发与步数
# --------------------------------------------------------------------------- #


async def test_parallel_calls_share_one_result_message_in_order() -> None:
    llm = ScriptedLLM(
        [
            LLMTurn(
                tool_calls=[
                    ToolCall(id="a", name="set_switch", arguments={"target": "light", "on": True}),
                    ToolCall(id="b", name="set_switch", arguments={"target": "lamp", "on": True}),
                ]
            ),
            reply("两路都开了。"),
        ]
    )
    session, gateway, registry = make_session(llm)
    await registry.connect_all()

    await session.send("把两盏灯都打开")

    messages = llm.calls[1]["messages"]
    content = messages[-1]["content"]
    assert isinstance(content, list) and len(content) == 2, "同轮结果必须在一条消息里"
    assert [block["tool_use_id"] for block in content] == ["a", "b"]
    assert gateway.shadow.get("board", "r1").value is True
    assert gateway.shadow.get("board", "r2").value is True


async def test_max_steps_stops_a_looping_model() -> None:
    llm = ScriptedLLM([call(f"t{i}", "list_devices") for i in range(10)])
    session, _, _ = make_session(llm, max_steps=2)

    answer = await session.send("一直调工具")

    assert "最大步数" in answer
    assert len(llm.calls) == 2


# --------------------------------------------------------------------------- #
# 确认回路
# --------------------------------------------------------------------------- #


async def test_confirm_pending_token_never_reaches_the_model() -> None:
    llm = ScriptedLLM(
        [call("t1", "set_switch", target="light", on=True), reply("需要你确认一下。")]
    )
    session, gateway, registry = make_session(
        llm, policy=PolicyConfig.model_validate({"confirm_threshold": "low"})
    )
    await registry.connect_all()

    await session.send("开灯")

    block = tool_result_block(llm.calls[1]["messages"], -1)
    assert "需要二次确认" in block["content"]
    assert "token" not in block["content"].lower(), "token 绝不能进 tool_result"

    pending = session.pending_confirmations
    assert len(pending) == 1
    assert pending[0].token and pending[0].token not in block["content"]

    # 人工确认走 gateway，而不是让模型自己确认
    applied = await gateway.confirm(pending[0].command, pending[0].token)
    assert applied.status is ReceiptStatus.APPLIED

    replay = await gateway.confirm(pending[0].command, pending[0].token)
    assert replay.status is ReceiptStatus.REJECTED, "token 单次使用"


async def test_new_turn_clears_previous_pending() -> None:
    llm = ScriptedLLM(
        [
            call("t1", "set_switch", target="light", on=True),
            reply("等你确认。"),
            reply("好的，取消。"),
        ]
    )
    session, _, registry = make_session(
        llm, policy=PolicyConfig.model_validate({"confirm_threshold": "low"})
    )
    await registry.connect_all()

    await session.send("开灯")
    assert session.pending_confirmations

    await session.send("算了")
    assert session.pending_confirmations == []


def _confirm_two_switches_policy() -> PolicyConfig:
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "CF-batch",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1", "r2"],
                    "risk_at_least": "low",
                    "reason": "批量启停需要确认",
                }
            ]
        }
    )


async def test_set_switches_batch_queues_every_confirmation() -> None:
    llm = ScriptedLLM(
        [
            call("t1", "set_switches", targets=["light", "lamp"], on=False),
            reply("两项都已提交确认，请在界面确认。"),
        ]
    )
    session, gateway, registry = make_session(
        llm, policy=_confirm_two_switches_policy()
    )
    await registry.connect_all()

    await session.send("关闭两台设备")

    block = tool_result_block(llm.calls[1]["messages"], -1)
    assert "需要二次确认" in block["content"]
    assert "测试灯" in block["content"] and "lamp" in block["content"]
    assert "token" not in block["content"].lower()
    pending = session.pending_confirmations
    assert len(pending) == 2, "同批全部待确认项都必须进入确认队列"
    assert len({item.token for item in pending}) == 2

    # 人工逐条确认后全部生效并回读
    for item in pending:
        receipt = await gateway.confirm(item.command, item.token)
        assert receipt.status is ReceiptStatus.APPLIED
    assert gateway.shadow.get("board", "r1").value is False
    assert gateway.shadow.get("board", "r2").value is False


async def test_set_switches_batch_applies_without_confirmation() -> None:
    llm = ScriptedLLM(
        [
            call("t1", "set_switches", targets=["light", "lamp"], on=True),
            reply("两台都已打开，回读确认。"),
        ]
    )
    session, gateway, registry = make_session(llm)
    await registry.connect_all()

    await session.send("打开两台设备")

    block = tool_result_block(llm.calls[1]["messages"], -1)
    assert '"ok": true' in block["content"]
    assert "is_error" not in block
    assert gateway.shadow.get("board", "r1").value is True
    assert gateway.shadow.get("board", "r2").value is True
    assert session.pending_confirmations == []


async def test_set_switches_validates_targets_before_any_write() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    await gateway.read("board", "r1")
    await gateway.read("board", "r2")
    ctx = make_context(gateway, registry)
    skill = SetSwitchesSkill()

    with pytest.raises(ValidationError):
        SetSwitchesArgs(targets=[], on=True)

    duplicate = await skill.run(
        SetSwitchesArgs(targets=["light", "light"], on=True), ctx
    )
    assert not duplicate.ok and "重复" in duplicate.summary

    numeric = await skill.run(SetSwitchesArgs(targets=["dimmer"], on=True), ctx)
    assert not numeric.ok and "数值量" in numeric.summary

    unknown = await skill.run(SetSwitchesArgs(targets=["garage"], on=True), ctx)
    assert not unknown.ok and "garage" in unknown.summary
    assert gateway.shadow.get("board", "r1").value is False
    assert gateway.shadow.get("board", "r2").value is False


async def test_system_prompt_guides_multi_switch_and_confirm_pending() -> None:
    llm = ScriptedLLM([reply("ok")])
    session, _, _ = make_session(llm)

    await session.send("hi")

    system = llm.calls[0]["system"]
    assert "set_switches" in system
    assert "需要二次确认" in system
    assert "没有提交的命令" in system
    assert "全部完成" in system


async def test_system_prompt_forbids_exposing_internal_identifiers() -> None:
    llm = ScriptedLLM([reply("ok")])
    session, _, _ = make_session(llm)

    await session.send("hi")

    system = llm.calls[0]["system"]
    assert "不要把内部实现细节贴进对话" in system
    assert "pending_approval" in system
    assert "rule_id" in system
    assert "不要直接输出 quality" in system
    assert "审计日志" in system


# --------------------------------------------------------------------------- #
# 上下文质量
# --------------------------------------------------------------------------- #


async def test_system_prompt_marks_stale_readings() -> None:
    llm = ScriptedLLM([reply("旧状态我不信。")])
    session, gateway, registry = make_session(llm)
    await registry.connect_all()
    gateway.shadow.update(
        PointReading(
            device_id="board",
            point="r1",
            value=True,
            read_at=utcnow() - timedelta(minutes=10),
            quality=Quality.GOOD,
        )
    )

    await session.send("现在什么状态")

    system = llm.calls[0]["system"]
    assert "board.r1" in system
    assert "stale" in system, "过期读数必须在系统提示里标 stale"
    assert "600." in system, "年龄也要给出来"


async def test_system_prompt_lists_signals_not_addresses() -> None:
    llm = ScriptedLLM([reply("ok")])
    session, _, _ = make_session(llm)

    await session.send("hi")

    system = llm.calls[0]["system"]
    assert "light" in system and "测试灯" in system
    assert "0x" not in system.lower()
    assert "holding_register" not in system, "模型不该看到寄存器类型"
