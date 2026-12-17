"""低优先级会话修复回归：`send()` 并发串行化、历史裁剪只在安全边界切。

1. 并发 `send()` 不能交错写 transcript，也不能在后到的轮次开始时清掉前一轮
   刚产生的待确认操作；会话内锁保证按到达顺序串行。
2. `_trim_history` 找不到普通 user 轮次边界时不能从头部任意删（会拆散
   assistant tool_use 与 user tool_result 配对）。
"""

from __future__ import annotations

import asyncio
from typing import Any

from support import make_resolver, make_rig

from switchboard.agent.llm import LLMTurn, ToolCall
from switchboard.agent.session import AgentSession, _trim_history
from switchboard.config import default_skills
from switchboard.devices.registry import DeviceRegistry
from switchboard.policy.engine import PolicyConfig
from switchboard.skills.registry import SkillRegistry


def _make_session(
    llm: Any, *, policy: PolicyConfig | None = None
) -> tuple[AgentSession, DeviceRegistry]:
    gateway, registry, _ = make_rig(policy)
    session = AgentSession(
        llm=llm,
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        session_id="low-fix-session",
    )
    return session, registry


def _tool_use_ids(message: dict[str, Any]) -> list[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        block["id"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]


def _tool_result_ids(message: dict[str, Any]) -> list[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        block["tool_use_id"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]


def _assert_pairs_intact(messages: list[dict[str, Any]]) -> None:
    """配对完整且角色交替；不允许悬空 tool_use / tool_result。"""
    assert messages, "裁剪后不应为空（本断言用于非空结果）"
    assert messages[0]["role"] == "user"
    for index in range(1, len(messages)):
        assert messages[index]["role"] != messages[index - 1]["role"], (
            f"messages[{index - 1}] 与 messages[{index}] 角色连续重复"
        )
    for index, message in enumerate(messages):
        if message["role"] == "user":
            result_ids = _tool_result_ids(message)
            if result_ids:
                assert index > 0, "首条消息不能是 tool_result"
                assert _tool_use_ids(messages[index - 1]) == result_ids, (
                    "tool_result 必须紧跟对应的 tool_use"
                )
        else:
            use_ids = _tool_use_ids(message)
            if use_ids:
                assert index + 1 < len(messages), "tool_use 后必须紧跟 tool_result"
                following = messages[index + 1]
                assert following["role"] == "user"
                assert _tool_result_ids(following) == use_ids


# --------------------------------------------------------------------------- #
# 并发 send()
# --------------------------------------------------------------------------- #


class OverlapProbeLLM:
    """记录每次调用的活跃并发数与收到的角色序列；刻意让出事件循环。"""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.seen_roles: list[list[str]] = []

    async def complete(self, *, system: str, messages: list[dict], tools: Any) -> LLMTurn:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.seen_roles.append([message["role"] for message in messages])
        try:
            await asyncio.sleep(0.01)
            return LLMTurn(text=f"回复:{messages[-1]['content']}")
        finally:
            self.active -= 1


async def test_concurrent_send_is_serialized() -> None:
    llm = OverlapProbeLLM()
    session, _ = _make_session(llm)

    replies = await asyncio.gather(session.send("第一句"), session.send("第二句"))

    assert set(replies) == {"回复:第一句", "回复:第二句"}
    assert llm.max_active == 1, "同一会话的模型调用不得并发进入"
    assert len(llm.seen_roles) == 2
    # 每次模型调用看到的历史都从 user 开始严格交替、以本次 user 输入结尾；
    # 后一轮只能看到前一轮已经收尾后的完整历史。
    for roles in llm.seen_roles:
        assert roles[0] == "user"
        assert roles[-1] == "user"
        assert all(
            roles[index] != roles[index - 1] for index in range(1, len(roles))
        ), f"存在连续同角色：{roles}"
    assert sorted(len(roles) for roles in llm.seen_roles) == [1, 3]
    assert [message["role"] for message in session.history] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    _assert_pairs_intact(session.history)


class BlockingConfirmLLM:
    """第一轮触发待确认后在第二步阻塞，用于观察并发第二轮是否提前闯入。"""

    def __init__(self) -> None:
        self.tool_result_seen = asyncio.Event()
        self.release = asyncio.Event()
        self.second_turn_started = asyncio.Event()
        self.calls: list[str] = []

    async def complete(self, *, system: str, messages: list[dict], tools: Any) -> LLMTurn:
        last = messages[-1]
        content = last["content"]
        if isinstance(content, list):
            # 第一轮的第二步：收到 tool_result 后阻塞，等测试放行。
            self.tool_result_seen.set()
            await asyncio.wait_for(self.release.wait(), timeout=5)
            self.calls.append("tool_result")
            return LLMTurn(text="需要你确认一下。")
        if content == "开灯":
            self.calls.append("开灯")
            return LLMTurn(
                tool_calls=[
                    ToolCall(
                        id="t1",
                        name="set_switch",
                        arguments={"target": "light", "on": True},
                    )
                ]
            )
        self.second_turn_started.set()
        self.calls.append(str(content))
        return LLMTurn(text="好的，取消。")


async def test_concurrent_send_does_not_clear_pending_or_interleave() -> None:
    llm = BlockingConfirmLLM()
    session, registry = _make_session(
        llm, policy=PolicyConfig.model_validate({"confirm_threshold": "low"})
    )
    await registry.connect_all()

    first = asyncio.create_task(session.send("开灯"))
    await asyncio.wait_for(llm.tool_result_seen.wait(), timeout=5)

    # 第一轮已产生待确认操作并停在模型调用中；此时发起第二轮。
    assert len(session.pending_confirmations) == 1
    second = asyncio.create_task(session.send("算了"))
    await asyncio.sleep(0.05)

    # 第二轮必须等在会话锁上：不抢跑调用模型、不提前清 pending、不改写 transcript。
    assert not llm.second_turn_started.is_set(), "并发 send 提前进入了模型调用"
    assert len(session.pending_confirmations) == 1, "并发 send 提前清掉了待确认操作"
    assert session.history[-1]["role"] == "user"
    assert isinstance(session.history[-1]["content"], list), "并发 send 提前写了 user 文本"

    llm.release.set()
    assert await asyncio.wait_for(first, timeout=5) == "需要你确认一下。"
    assert await asyncio.wait_for(second, timeout=5) == "好的，取消。"

    assert llm.calls == ["开灯", "tool_result", "算了"]
    assert session.pending_confirmations == []
    _assert_pairs_intact(session.history)
    assert [message["role"] for message in session.history] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
        "assistant",
    ]


class ClosableLLM:
    def __init__(self) -> None:
        self.closed = False

    async def complete(self, *, system: str, messages: list[dict], tools: Any) -> LLMTurn:
        return LLMTurn(text="答复")

    async def aclose(self) -> None:
        self.closed = True


async def test_reset_clear_pending_and_aclose_still_work() -> None:
    llm = ClosableLLM()
    session, _ = _make_session(llm)

    assert await session.send("你好") == "答复"
    session.clear_pending()
    session.reset()
    assert session.history == []
    assert session.pending_confirmations == []

    await asyncio.wait_for(session.aclose(), timeout=1)
    assert llm.closed
    await session.aclose()  # 可重复调用


# --------------------------------------------------------------------------- #
# 历史裁剪安全边界
# --------------------------------------------------------------------------- #


def _tool_use(tool_id: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": tool_id}],
    }


def _tool_result(tool_id: str) -> dict[str, Any]:
    return {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": tool_id}],
    }


def _turn(question: str, answer: str) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
    ]


def test_trim_history_keeps_tool_pairing_on_turn_boundary() -> None:
    messages = [
        {"role": "user", "content": "旧问题"},
        _tool_use("t1"),
        _tool_result("t1"),
        *_turn("问题二", "答复二"),
        *_turn("问题三", "答复三"),
    ]

    _trim_history(messages, 4)

    assert [message["content"] for message in messages] == [
        "问题二",
        "答复二",
        "问题三",
        "答复三",
    ]
    _assert_pairs_intact(messages)


def test_trim_history_never_leaves_dangling_tool_pair() -> None:
    # 首条 user 之后只有 tool_result，没有可用的轮次起点；旧实现会从头部
    # 任意删除留下悬空 tool_result，新实现宁可清空也不拆配对。
    messages = [
        {"role": "user", "content": "一次很长的工具轮"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1"},
                {"type": "tool_use", "id": "t2"},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1"},
                {"type": "tool_result", "tool_use_id": "t2"},
            ],
        },
        {"role": "assistant", "content": "答复"},
    ]

    _trim_history(messages, 2)

    assert messages == []
    assert len(messages) <= 2


def test_trim_history_keeps_whole_pairs_when_tool_turn_is_last() -> None:
    messages = [
        *_turn("问题一", "答复一"),
        *_turn("问题二", "答复二"),
        {"role": "user", "content": "问题三"},
        _tool_use("t3"),
        _tool_result("t3"),
        {"role": "assistant", "content": "答复三"},
    ]

    _trim_history(messages, 5)

    # 逐个安全边界裁到 limit 内，始终不切在 tool_use/tool_result 中间。
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert messages[0]["content"] == "问题三"
    _assert_pairs_intact(messages)


def test_trim_history_accepts_user_text_block_boundary() -> None:
    messages = [
        {"role": "user", "content": "旧问题"},
        _tool_use("t1"),
        _tool_result("t1"),
        {"role": "user", "content": [{"type": "text", "text": "新问题"}]},
        {"role": "assistant", "content": "回答"},
    ]

    _trim_history(messages, 2)

    assert messages[0]["content"] == [{"type": "text", "text": "新问题"}]
    assert len(messages) == 2
    _assert_pairs_intact(messages)


def test_trim_history_leaves_under_limit_history_untouched() -> None:
    messages = [
        *_turn("问题一", "答复一"),
        {"role": "user", "content": "问题二"},
        _tool_use("t2"),
        _tool_result("t2"),
        {"role": "assistant", "content": "答复二"},
    ]
    snapshot = [dict(message) for message in messages]

    _trim_history(messages, 10)

    assert messages == snapshot
