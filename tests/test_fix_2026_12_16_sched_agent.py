"""2026-12-16 审查修复回归：调度存储/急停授权、执行器隔离、agent 循环与天气配置。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml
from pydantic import ValidationError

from switchboard.agent.llm import LLMTurn, ToolCall
from switchboard.agent.loop import _tool_use_ids
from switchboard.agent.openai_compat import OpenAICompatLLM
from switchboard.agent.session import AgentSession, _looks_like_context_overflow
from switchboard.config import default_skills
from switchboard.errors import LLMError, ScheduleError
from switchboard.estop_state import EstopSnapshot, SqliteEstopState
from switchboard.models import utcnow
from switchboard.scheduling.cron import parse_cron
from switchboard.scheduling.models import ApprovalStatus, RunStatus
from switchboard.scheduling.runner import SchedulerRunner
from switchboard.scheduling.store import ScheduleStore
from switchboard.settings import SchedulerSettings
from switchboard.skills.registry import SkillRegistry
from switchboard.weather.config import WeatherConfig
from switchboard.weather.service import (
    MockWeatherProvider,
    WeatherService,
)
from tests.support import make_resolver, make_rig

SHANGHAI = ZoneInfo("Asia/Shanghai")
BASE = datetime(2026, 1, 1, 7, 0, tzinfo=SHANGHAI)
FAR_FUTURE = datetime(2099, 1, 1, tzinfo=UTC)
DUE = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)  # 上海 08:00:30


def _create(store: ScheduleStore, *, name: str = "任务", when: str = "0 8 * * *") -> Any:
    return store.create_task(
        name=name,
        action_skill="set_switch",
        action_args={"target": "light", "on": True},
        when=when,
        timezone="Asia/Shanghai",
        created_by="test",
        now=BASE,
    )


def _approve(store: ScheduleStore, task_id: str, *, now: datetime = BASE) -> Any:
    return store.approve_task(
        task_id,
        approved_by="tester",
        policy_confirm_hash="h",
        approval_expires_at=FAR_FUTURE,
        now=now,
    )


def _runner(store: Any, gateway: Any, *, audit: Any = None) -> SchedulerRunner:
    return SchedulerRunner(
        store=store,
        gateway=gateway,
        shadow=getattr(gateway, "shadow", SimpleNamespace()),
        registry=SimpleNamespace(),
        resolver=SimpleNamespace(),
        skills=SimpleNamespace(),
        audit=audit or SimpleNamespace(record_event=lambda *a, **k: True),
        settings=SchedulerSettings(enabled=True, poll_interval_s=5),
    )


# --------------------------------------------------------------------------- #
# 调度存储：finish_run 不覆盖 revoked / expired
# --------------------------------------------------------------------------- #


def test_finish_run_needs_reapproval_does_not_override_revoked(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    task = _create(store)
    _approve(store, task.id)
    claimed = store.claim_due_tasks(DUE)
    assert len(claimed) == 1
    _, run = claimed[0]

    store.cancel_task(task.id, actor="operator", now=DUE)
    finished = store.finish_run(
        run.id,
        task.id,
        status=RunStatus.NEEDS_REAPPROVAL,
        detail="授权失效",
        now=DUE,
    )
    assert finished is not None
    assert finished.approval_status is ApprovalStatus.REVOKED
    assert finished.running_since is None
    assert finished.last_status == RunStatus.NEEDS_REAPPROVAL.value
    assert store.get_write_grant(task.id) is None
    with pytest.raises(ScheduleError, match="已取消"):
        _approve(store, task.id, now=DUE)


def test_finish_run_needs_reapproval_does_not_override_expired(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    task = _create(store)
    _approve(store, task.id)
    _, run = store.claim_due_tasks(DUE)[0]

    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE schedules SET approval_status = ? WHERE id = ?",
            (ApprovalStatus.EXPIRED.value, task.id),
        )
        conn.commit()

    finished = store.finish_run(
        run.id,
        task.id,
        status=RunStatus.NEEDS_REAPPROVAL,
        detail="授权失效",
        now=DUE,
    )
    assert finished is not None
    assert finished.approval_status is ApprovalStatus.EXPIRED
    assert finished.running_since is None


# --------------------------------------------------------------------------- #
# 共享急停代次：钩子失败也不能让旧批准在复位后复活
# --------------------------------------------------------------------------- #


async def test_estop_hook_failure_still_invalidates_grant_via_shared_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    shared = SqliteEstopState(tmp_path / "estop_state.db")
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    gateway.set_estop_state(shared)
    gateway.set_grant_verifier(store.get_write_grant)

    def broken_hook(actor: str, reason: str) -> None:
        raise RuntimeError("schedules.db locked")

    gateway.set_estop_hook(broken_hook)
    task = _create(store)
    _approve(store, task.id)
    assert store.get_write_grant(task.id) is not None

    await gateway.emergency_stop(actor="test-estop")
    gateway.reset_estop()

    # 钩子没跑成：调度库代次未推进，但共享急停代次已推进，旧授权必须失效。
    assert shared.snapshot().generation == 1
    assert store.get_write_grant(task.id) is None
    # 复位后执行器也不会领取 / 执行该任务。
    runner = _runner(store, gateway)
    assert await runner.tick(DUE) == []
    after = store.get_task(task.id)
    assert after is not None
    assert after.running_since is None
    assert after.approval_status is ApprovalStatus.NEEDS_REAPPROVAL

    # 复位后人工重新批准：冻结的是共享急停代次，两侧代次同步后授权有效。
    reapproved = _approve(store, task.id, now=DUE)
    assert reapproved.approval_status is ApprovalStatus.APPROVED
    assert reapproved.approval_estop_generation == 1
    grant = store.get_write_grant(task.id)
    assert grant is not None and grant.estop_generation == 1


def test_approve_task_rejects_when_shared_estop_halted(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    shared = SqliteEstopState(tmp_path / "estop_state.db")
    task = _create(store)
    shared.latch(utcnow())
    with pytest.raises(ScheduleError, match="急停"):
        _approve(store, task.id)
    assert store.get_task(task.id).approval_status is ApprovalStatus.PENDING  # type: ignore[union-attr]

    shared.reset()
    assert _approve(store, task.id).approval_estop_generation == 1


def test_approve_task_rejects_stale_expected_estop_generation(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    shared = SqliteEstopState(tmp_path / "estop_state.db")
    task = _create(store)
    # 观察到的代次为 0；期间发生急停并复位（共享代次 -> 1）。
    shared.latch(utcnow())
    shared.reset()
    with pytest.raises(ScheduleError, match="急停状态已变化"):
        store.approve_task(
            task.id,
            approved_by="tester",
            policy_confirm_hash="h",
            approval_expires_at=FAR_FUTURE,
            now=BASE,
            expected_estop_generation=0,
        )
    assert store.get_write_grant(task.id) is None
    updated = store.approve_task(
        task.id,
        approved_by="tester",
        policy_confirm_hash="h",
        approval_expires_at=FAR_FUTURE,
        now=BASE,
        expected_estop_generation=1,
    )
    assert updated.approval_estop_generation == 1
    assert store.get_write_grant(task.id) is not None


# --------------------------------------------------------------------------- #
# 损坏任务行隔离
# --------------------------------------------------------------------------- #


def test_claim_due_tasks_isolates_corrupt_row(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db")
    corrupt = _create(store, name="损坏")
    healthy = _create(store, name="正常")
    for task in (corrupt, healthy):
        _approve(store, task.id)
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE schedules SET action_args = ? WHERE id = ?",
            ("{not-json", corrupt.id),
        )
        conn.commit()

    claimed = store.claim_due_tasks(DUE)
    assert [task.id for task, _ in claimed] == [healthy.id]

    # 损坏行本身已无法反序列化为 ScheduledTask，直接查库确认已停用并留痕。
    with sqlite3.connect(store.path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT enabled, next_run_at, last_status FROM schedules WHERE id = ?",
            (corrupt.id,),
        ).fetchone()
    assert row is not None
    assert row["enabled"] == 0
    assert row["next_run_at"] is None
    assert row["last_status"] == RunStatus.FAILED.value
    runs = store.list_runs(corrupt.id)
    assert len(runs) == 1 and runs[0].status is RunStatus.FAILED
    # 之后的 tick 不再被损坏行毒死。
    assert store.claim_due_tasks(DUE + timedelta(seconds=5)) == []


# --------------------------------------------------------------------------- #
# 执行器：急停状态不可读时 fail-closed 但不改写批准；探针在线程中执行
# --------------------------------------------------------------------------- #


async def test_runner_unreadable_estop_skips_without_revoking_approvals(
    tmp_path: Path,
) -> None:
    class BrokenEstop:
        def snapshot(self) -> EstopSnapshot:
            raise sqlite3.OperationalError("disk I/O error")

        def latch(self, moment: datetime) -> EstopSnapshot:  # pragma: no cover
            raise AssertionError

        def reset(self) -> EstopSnapshot:  # pragma: no cover
            raise AssertionError

    store = ScheduleStore(tmp_path / "schedules.db")
    task = _create(store)
    _approve(store, task.id)
    gateway, registry, _ = make_rig()
    gateway.set_estop_state(BrokenEstop())  # type: ignore[arg-type]
    runner = _runner(store, gateway)

    assert await runner.tick(DUE) == []
    after = store.get_task(task.id)
    assert after is not None
    assert after.approval_status is ApprovalStatus.APPROVED
    assert after.running_since is None
    assert store.list_runs(task.id) == []


async def test_runner_estop_probe_runs_off_event_loop(tmp_path: Path) -> None:
    class SlowEstop:
        def snapshot(self) -> EstopSnapshot:
            time.sleep(0.2)
            return EstopSnapshot(halted=True, generation=1)

        def latch(self, moment: datetime) -> EstopSnapshot:  # pragma: no cover
            raise AssertionError

        def reset(self) -> EstopSnapshot:  # pragma: no cover
            raise AssertionError

    store = ScheduleStore(tmp_path / "schedules.db")
    gateway = SimpleNamespace(
        _shared_estop=SlowEstop(), _local_estop=None, _local_fallback_halted=False
    )
    runner = _runner(store, gateway)
    ticks = 0

    async def probe() -> None:
        nonlocal ticks
        for _ in range(200):
            await asyncio.sleep(0.005)
            ticks += 1

    probe_task = asyncio.create_task(probe())
    started = time.perf_counter()
    await runner.tick(DUE)
    elapsed = time.perf_counter() - started
    probe_task.cancel()
    assert elapsed >= 0.18
    assert ticks >= 5


# --------------------------------------------------------------------------- #
# 调度 cron 单值步长 / 天气配置 / 上下文超限措辞
# --------------------------------------------------------------------------- #


def test_cron_single_value_step_follows_vixie_semantics() -> None:
    minutes = parse_cron("5/15 * * * *")._minutes
    assert minutes == frozenset({5, 20, 35, 50})
    hours = parse_cron("30 8/2 * * *")._hours
    assert hours == frozenset({8, 10, 12, 14, 16, 18, 20, 22})
    # 非步长单值保持原义。
    assert parse_cron("5 * * * *")._minutes == frozenset({5})


def test_weather_config_rejects_cache_ttl_larger_than_max_age() -> None:
    raw = yaml.safe_load(Path("config/weather.yaml").read_text(encoding="utf-8"))
    raw["cache_ttl_s"] = 7200
    raw["max_age_s"] = 3600
    with pytest.raises(ValidationError, match="cache_ttl_s"):
        WeatherConfig.model_validate(raw)
    raw["cache_ttl_s"] = 600
    raw["max_age_s"] = 100000  # 超过合理上界
    with pytest.raises(ValidationError):
        WeatherConfig.model_validate(raw)


async def test_weather_service_clamps_fresh_cache_to_max_age() -> None:
    base = WeatherConfig.model_validate(
        yaml.safe_load(Path("config/weather.yaml").read_text(encoding="utf-8"))
    )
    # model_copy 绕过校验，模拟旧配置/非验证路径注入 cache_ttl > max_age。
    config = base.model_copy(update={"cache_ttl_s": 7200, "max_age_s": 3600})

    class CountingProvider(MockWeatherProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def fetch(self, config: WeatherConfig, now: datetime):  # type: ignore[override]
            self.calls += 1
            return await super().fetch(config, now)

    clock = {"now": datetime(2026, 12, 15, 0, 0, tzinfo=UTC)}
    provider = CountingProvider()
    service = WeatherService(config, provider, now=lambda: clock["now"])
    await service.get_weather()
    assert provider.calls == 1
    # 2h 后：仍在 cache_ttl(2h) 内，但已超过 max_age(1h)，不能当新鲜缓存。
    clock["now"] = clock["now"] + timedelta(hours=2)
    await service.get_weather()
    assert provider.calls == 2


def test_context_overflow_hints_include_qwen_style_message() -> None:
    exc = LLMError(
        'qwen HTTP 400: {"error":{"message":'
        '"Range of input length should be [1, 129024]"}}'
    )
    assert _looks_like_context_overflow(exc) is True


class _ScriptedLLM:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def complete(self, *, system, messages, tools):
        self.calls.append({"messages": [dict(m) for m in messages]})
        if not self._outcomes:
            raise AssertionError("模型被多调用了一次")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _session(llm: Any, *, max_steps: int = 8) -> tuple[AgentSession, Any]:
    gateway, registry, _ = make_rig()
    session = AgentSession(
        llm=llm,
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        max_steps=max_steps,
        session_id="fix-2026-12-16",
    )
    return session, gateway


async def test_session_recovers_from_qwen_input_length_overflow() -> None:
    llm = _ScriptedLLM(
        [
            LLMError(
                'qwen HTTP 400: {"error":{"message":'
                '"Range of input length should be [1, 129024]"}}'
            ),
            LLMTurn(text="恢复后的答复"),
        ]
    )
    session, _ = _session(llm)
    assert await session.send("你好") == "恢复后的答复"
    assert len(llm.calls) == 2
    assert session.history[0] == {"role": "user", "content": "你好"}


# --------------------------------------------------------------------------- #
# Agent：max_tokens 截断处理 / OpenAI 兼容适配器
# --------------------------------------------------------------------------- #


async def test_max_tokens_text_is_not_returned_as_complete_answer() -> None:
    llm = _ScriptedLLM([LLMTurn(text="半句", stop_reason="max_tokens")])
    session, _ = _session(llm)
    answer = await session.send("说点什么")
    assert answer != "半句"
    assert "max_tokens" in answer and "截断" in answer


async def test_max_tokens_tool_call_is_not_dispatched_and_transcript_stays_valid() -> None:
    turn = LLMTurn(
        text="",
        tool_calls=[
            ToolCall(
                id="t1",
                name="set_switch",
                arguments={"target": "light", "on": True},
            )
        ],
        stop_reason="max_tokens",
        raw_content=[
            {
                "type": "tool_use",
                "id": "t1",
                "name": "set_switch",
                "input": {"target": "light", "on": True},
            }
        ],
    )
    llm = _ScriptedLLM([turn, LLMTurn(text="下一轮")])
    session, gateway = _session(llm)

    answer = await session.send("开灯")
    assert "max_tokens" in answer and "截断" in answer
    # 被截断的工具调用没有下发（影子状态里从未出现该点写入）。
    assert gateway.shadow.get("board", "r1") is None
    # transcript：assistant tool_use 后必须有配对的 tool_result，且以 assistant 收尾。
    messages = session.history
    assert messages[-1]["role"] == "assistant"
    assert messages[-2]["role"] == "user"
    result_block = messages[-2]["content"][0]
    assert result_block["type"] == "tool_result"
    assert result_block["tool_use_id"] == "t1"
    assert result_block["is_error"] is True

    assert await session.send("继续") == "下一轮"


def test_openai_compat_preserves_plain_string_assistant_message() -> None:
    llm = OpenAICompatLLM(
        base_url="https://example.invalid/v1", model="m", client=object()
    )
    built = llm._build_messages(
        "sys",
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "note"},
            {"role": "user", "content": "x"},
        ],
    )
    assert built[2] == {"role": "assistant", "content": "note"}


async def test_openai_compat_normalizes_missing_tool_call_ids() -> None:
    payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "type": "function",
                                        "function": {
                                            "name": "list_devices",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "完成"},
                    }
                ]
            },
        )

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer test"},
    )
    llm = OpenAICompatLLM(
        base_url="https://example.invalid/v1", model="m", client=client
    )
    turn = await llm.complete(
        system="sys", messages=[{"role": "user", "content": "列设备"}], tools=[]
    )
    assert [call.id for call in turn.tool_calls] == ["call_0"]

    messages = [
        {"role": "user", "content": "列设备"},
        {"role": "assistant", "content": turn.raw_content},
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": turn.tool_calls[0].id,
                    "content": "{}",
                }
            ],
        },
    ]
    second = await llm.complete(system="sys", messages=messages, tools=[])
    assert second.text == "完成"
    sent = payloads[1]["messages"]
    assistant_msg = next(item for item in sent if item["role"] == "assistant")
    tool_msg = next(item for item in sent if item["role"] == "tool")
    assert assistant_msg["tool_calls"][0]["id"] == "call_0"
    assert tool_msg["tool_call_id"] == "call_0"
    await client.aclose()


def test_tool_use_ids_mirrors_openai_missing_id_fallback() -> None:
    message = {
        "role": "assistant",
        "content": [
            {
                "_openai_message": True,
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"type": "function", "function": {"name": "list_devices", "arguments": "{}"}},
                    {"id": "abc", "type": "function", "function": {"name": "x", "arguments": "{}"}},
                    {"id": None, "type": "function", "function": {"name": "y", "arguments": "{}"}},
                ],
            }
        ],
    }
    assert _tool_use_ids(message) == ["call_0", "abc", "call_2"]
