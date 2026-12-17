"""2026-12-17 全貌评估问题修复回归：按优先级逐项收口。"""

from __future__ import annotations

import asyncio
import json
import threading
import time as time_mod
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from support import PROFILE, StaticLLM, command, fake_llm_config, make_resolver, make_rig

import switchboard.gateway as gateway_mod
from switchboard.agent.llm import LLMTurn
from switchboard.agent.openai_compat import OpenAICompatLLM
from switchboard.agent.session import AgentSession
from switchboard.config import build_runtime, default_skills
from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.estop_state import EstopSnapshot
from switchboard.gateway import CommandGateway
from switchboard.models import ReceiptStatus, utcnow
from switchboard.policy.audit import AuditLog
from switchboard.policy.engine import PolicyConfig, PolicyEngine
from switchboard.server import create_app
from switchboard.settings import (
    AuditSettings,
    HistorySettings,
    RuntimeSettings,
    SchedulerSettings,
    ServerSettings,
    StateRefreshSettings,
    load_llm_config,
)
from switchboard.skills.registry import SkillRegistry
from switchboard.state.shadow import ShadowState
from switchboard.transport.mock import MockTransportFactory


def _single_point_profile() -> dict:
    return {
        "id": "board",
        "transport": {"kind": "mock", "initial": {"r1": False}},
        "points": {"r1": {"kind": "coil", "address": 0, "dtype": "bool"}},
    }


# --------------------------------------------------------------------------- #
# 1. 急停闩锁合并必须保留本地状态；取消窗口仍保持闩锁
# --------------------------------------------------------------------------- #


async def test_estop_snapshot_keeps_local_latch_before_shared_write() -> None:
    """共享状态写入尚未完成（或很慢）时，本地闩锁已生效必须立刻挡住普通写入。"""
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    latch_entered = threading.Event()
    latch_release = threading.Event()

    class SlowLatchEstop:
        def snapshot(self) -> EstopSnapshot:
            return EstopSnapshot()

        def latch(self, moment: object) -> EstopSnapshot:
            latch_entered.set()
            latch_release.wait(timeout=2.0)
            return EstopSnapshot(halted=True, generation=1)

        def reset(self) -> EstopSnapshot:
            return EstopSnapshot()

    gateway.set_estop_state(SlowLatchEstop())  # type: ignore[arg-type]
    task = asyncio.create_task(gateway.emergency_stop(actor="test"))
    try:
        for _ in range(200):
            if latch_entered.is_set():
                break
            await asyncio.sleep(0.005)
        assert latch_entered.is_set()

        # 共享写入还在阻塞：本地闩锁必须已经可见并拒绝普通写入。
        assert gateway.halted is True
        rejected = await gateway.write(command("r1", True))
        assert rejected.status is ReceiptStatus.REJECTED
        assert rejected.decision is not None and rejected.decision.rule_id == "estop_latch"
    finally:
        latch_release.set()
        receipts = await task
    assert any(r.status is ReceiptStatus.APPLIED for r in receipts)


async def test_estop_cancelled_during_shared_latch_remains_latched() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    latch_entered = threading.Event()
    latch_release = threading.Event()

    class SlowLatchEstop:
        def snapshot(self) -> EstopSnapshot:
            return EstopSnapshot()

        def latch(self, moment: object) -> EstopSnapshot:
            latch_entered.set()
            latch_release.wait(timeout=2.0)
            return EstopSnapshot(halted=True, generation=1)

        def reset(self) -> EstopSnapshot:
            return EstopSnapshot()

    gateway.set_estop_state(SlowLatchEstop())  # type: ignore[arg-type]
    task = asyncio.create_task(gateway.emergency_stop(actor="test"))
    try:
        for _ in range(200):
            if latch_entered.is_set():
                break
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert gateway.halted is True, "调用方取消不能把已置位的急停闩锁丢掉"
        rejected = await gateway.write(command("r1", True))
        assert rejected.status is ReceiptStatus.REJECTED
        assert rejected.decision is not None and rejected.decision.rule_id == "estop_latch"
    finally:
        latch_release.set()


# --------------------------------------------------------------------------- #
# 2. 并发急停计数：先完成的一批不能清零在途计数
# --------------------------------------------------------------------------- #


async def test_reset_rejected_until_all_concurrent_estops_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig(profile=_single_point_profile())
    await registry.connect_all()
    device = registry.get("board")
    original = device._write_point
    gates = [asyncio.Event(), asyncio.Event()]
    calls = 0

    async def slow_write(point: str, value: object) -> None:
        nonlocal calls
        gate = gates[min(calls, len(gates) - 1)]
        calls += 1
        await gate.wait()
        await original(point, value)  # type: ignore[arg-type]

    monkeypatch.setattr(device, "_write_point", slow_write)
    first = asyncio.create_task(gateway.emergency_stop(actor="first"))
    second = asyncio.create_task(gateway.emergency_stop(actor="second"))
    for _ in range(200):
        if calls >= 1:
            break
        await asyncio.sleep(0.005)
    assert calls == 1
    gateway.reset_estop()
    assert gateway.halted is True, "两批都在途时复位必须被拒绝"

    gates[0].set()
    await asyncio.wait_for(first, timeout=1.0)
    for _ in range(200):
        if calls >= 2:
            break
        await asyncio.sleep(0.005)
    assert calls == 2, "第二批应已接续下发"
    gateway.reset_estop()
    assert gateway.halted is True, "先完成的一批不能把仍在途的第二批的闩锁放掉"

    gates[1].set()
    await asyncio.wait_for(second, timeout=1.0)
    assert gateway.halted is True
    gateway.reset_estop()
    assert gateway.halted is False


# --------------------------------------------------------------------------- #
# 3. 急停按设备并发下发：离线设备的连接不能拖住其它设备断开
# --------------------------------------------------------------------------- #


async def test_emergency_stop_other_device_disconnects_while_one_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profiles = {
        "board": DeviceProfile.model_validate(PROFILE),
        "board2": DeviceProfile.model_validate({**PROFILE, "id": "board2"}),
    }
    factory = MockTransportFactory()
    registry = DeviceRegistry.build(profiles, factory)
    gateway = CommandGateway(
        registry, PolicyEngine(PolicyConfig(), registry), ShadowState(), AuditLog()
    )
    await registry.connect_all()
    slow_device = registry.get("board")
    fast_device = registry.get("board2")
    slow_device.transport._connected = False
    connect_entered = asyncio.Event()
    connect_release = asyncio.Event()

    async def slow_connect() -> None:
        connect_entered.set()
        await connect_release.wait()
        await slow_device.transport.connect()

    monkeypatch.setattr(slow_device, "connect", slow_connect)

    task = asyncio.create_task(gateway.emergency_stop(actor="test"))
    try:
        await asyncio.wait_for(connect_entered.wait(), timeout=1.0)
        for _ in range(200):
            if fast_device.transport.write_log:
                break
            await asyncio.sleep(0.005)
        assert fast_device.transport.write_log, (
            "board2 的断开不能在等待 board 连接时被阻塞"
        )
    finally:
        connect_release.set()
        receipts = await asyncio.wait_for(task, timeout=2.0)
    assert any(
        r.device_id == "board2" and r.status is ReceiptStatus.APPLIED for r in receipts
    )
    assert factory.created


# --------------------------------------------------------------------------- #
# 4. 已用 token 清理：单调时钟与墙钟都过期才清理
# --------------------------------------------------------------------------- #


def test_used_token_stays_when_wall_clock_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, _, _ = make_rig()
    cmd = command("r1", True)
    token = gateway.policy.make_token(cmd, "risk_threshold")
    gateway._mark_token_used(token)
    expires_wall = float(token.split(".")[1]) / 1_000_000
    real_monotonic = time_mod.monotonic()

    # 单调时钟已走过宽限期，但墙钟回拨到 token 有效期之前：
    # token 校验看墙钟仍会放行，已用记录不能被清掉。
    monkeypatch.setattr(
        gateway_mod,
        "time",
        SimpleNamespace(monotonic=lambda: real_monotonic + 100000.0),
    )
    monkeypatch.setattr(
        gateway_mod,
        "utcnow",
        lambda: datetime.fromtimestamp(expires_wall - 60, tz=UTC),
    )
    gateway._prune_used_tokens()
    assert token in gateway._used_tokens


# --------------------------------------------------------------------------- #
# 5. 探测接口：空 key / 清除 key / 改写 api_key_env 都不能绕开同源校验
# --------------------------------------------------------------------------- #


def test_probe_draft_cannot_leak_env_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LEAK_ME", "sk-env-secret")
    monkeypatch.delenv("FAKE_KEY", raising=False)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "llm.yaml").write_text(
        "default: fake\n"
        "providers:\n"
        "  fake:\n"
        "    kind: openai_compat\n"
        "    base_url: https://example.invalid/v1\n"
        "    model: fake-model\n"
        "    api_key_env: FAKE_KEY\n",
        encoding="utf-8",
    )
    runtime = build_runtime(
        "config",
        factory=MockTransportFactory(),
        settings=RuntimeSettings(
            state_refresh=StateRefreshSettings(mode="pull"),
            audit=AuditSettings(enabled=False),
            history=HistorySettings(enabled=False, dir=str(tmp_path / "history")),
            scheduler=SchedulerSettings(enabled=False),
            server=ServerSettings(),
        ),
    )
    app = create_app(runtime, load_llm_config(cfg))
    calls: list[Any] = []

    class FakeLLM:
        async def complete(self, **kwargs: Any) -> LLMTurn:
            return LLMTurn(text="pong", stop_reason="end_turn", raw_content=[])

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        "switchboard.server.build_one",
        lambda *a, **k: (calls.append((a, k)), FakeLLM())[1],
    )
    attacks = [
        {"base_url": "https://attacker.invalid/v1"},
        {"base_url": "https://attacker.invalid/v1", "api_key": ""},
        {"base_url": "https://attacker.invalid/v1", "api_key": "   "},
        {"base_url": "https://attacker.invalid/v1", "clear_api_key": True},
        {"base_url": "https://attacker.invalid/v1", "api_key_env": "LEAK_ME"},
        {
            "base_url": "https://attacker.invalid/v1",
            "api_key_env": "LEAK_ME",
            "api_key": "sk-new-key",
        },
    ]
    with TestClient(app) as client:
        for draft in attacks:
            response = client.post(
                "/api/settings/providers/fake/probe", json={"draft": draft}
            )
            assert response.status_code == 200, draft
            body = response.json()
            assert body["ok"] is False, draft
            assert "sk-env-secret" not in response.text
            assert calls == [], f"外泄草稿必须在构造客户端前拒绝: {draft}"
    assert StaticLLM is not None


# --------------------------------------------------------------------------- #
# 6. OpenAI 兼容适配器：截断优先于 tool_use；坏参数不降级成空对象执行
# --------------------------------------------------------------------------- #


def _openai_llm(responses: list[dict[str, Any]]) -> tuple[OpenAICompatLLM, list[dict]]:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=responses[min(len(sent) - 1, len(responses) - 1)])

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer test"},
    )
    return (
        OpenAICompatLLM(base_url="https://example.invalid/v1", model="m", client=client),
        sent,
    )


def _session_with(llm: Any):
    gateway, registry, _ = make_rig()
    session = AgentSession(
        llm=llm,
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        max_steps=4,
        session_id="fix-2026-12-17",
    )
    return session, gateway


async def test_openai_length_truncated_tool_call_is_not_dispatched() -> None:
    llm, _ = _openai_llm(
        [
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "t1",
                                    "type": "function",
                                    "function": {
                                        "name": "set_switch",
                                        "arguments": json.dumps(
                                            {"target": "light", "on": True}
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        ]
    )
    turn = await llm.complete(
        system="s", messages=[{"role": "user", "content": "开灯"}], tools=[]
    )
    assert turn.stop_reason == "max_tokens"
    await llm.aclose()

    llm2, _ = _openai_llm(
        [
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "t1",
                                    "type": "function",
                                    "function": {
                                        "name": "set_switch",
                                        "arguments": json.dumps(
                                            {"target": "light", "on": True}
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        ]
    )
    session, gateway = _session_with(llm2)
    answer = await session.send("开灯")
    assert "max_tokens" in answer and "截断" in answer
    assert gateway.shadow.get("board", "r1") is None, "截断的工具调用不能下发"
    await llm2.aclose()


async def test_openai_malformed_arguments_do_not_dispatch_no_arg_skill() -> None:
    llm, sent = _openai_llm(
        [
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "t1",
                                    "type": "function",
                                    "function": {"name": "list_devices", "arguments": "{"},
                                }
                            ],
                        },
                    }
                ]
            },
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "done"},
                    }
                ]
            },
        ]
    )
    session, _ = _session_with(llm)
    answer = await session.send("列设备")
    assert answer == "done"
    second = sent[1]["messages"]
    tool_msg = next(item for item in second if item["role"] == "tool")
    assert "参数解析失败" in tool_msg["content"]
    assert tool_msg["tool_call_id"] == "t1"
    await llm.aclose()


# --------------------------------------------------------------------------- #
# 7. 历史持久化：读失败不清空会话；累计读取失败不写 0 覆盖
# --------------------------------------------------------------------------- #


def test_append_turn_read_failure_does_not_clear_existing_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    from switchboard.history import HistoryError, HistoryStore

    store = HistoryStore(tmp_path)
    store.chats.append_turn("s1", user_text="第一轮", reply_text="好的")

    @contextmanager
    def failing_connect():
        raise HistoryError("database is locked")
        yield  # pragma: no cover

    with monkeypatch.context() as patch:
        patch.setattr(store.db, "connect", failing_connect)
        with pytest.raises(HistoryError):
            store.chats.append_turn("s1", user_text="第二轮", reply_text="回复")

    loaded = store.chats.load("s1")
    assert loaded is not None
    assert [(m.role, m.text) for m in loaded.messages] == [
        ("user", "第一轮"),
        ("assistant", "好的"),
    ]


def test_telemetry_read_failure_does_not_zero_persisted_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    from switchboard.history import HistoryError, HistoryStore, TelemetryStore

    profile = {
        "id": "board",
        "transport": {"kind": "mock", "initial": {"power": 100}},
        "points": {
            "power": {
                "kind": "input_register",
                "address": 0,
                "dtype": "uint16",
                "scale": 0.1,
                "unit": "kW",
            }
        },
    }
    gateway, registry, _ = make_rig(profile=profile)
    asyncio.run(registry.connect_all())
    asyncio.run(gateway.read("board", "power"))
    store = HistoryStore(tmp_path)
    t0 = utcnow()
    store.telemetry.record(gateway.shadow, registry, now=t0)
    second = store.telemetry.record(
        gateway.shadow, registry, now=t0 + timedelta(seconds=1)
    )
    persisted = second.energy_kwh
    assert persisted > 0

    @contextmanager
    def failing_connect():
        raise HistoryError("database is locked")
        yield  # pragma: no cover

    with monkeypatch.context() as patch:
        patch.setattr(store.db, "connect", failing_connect)
        reloaded = TelemetryStore(store.db)
    assert reloaded.totals.energy_kwh == 0.0, "读失败时内存未装载"
    resumed = reloaded.record(
        gateway.shadow, registry, now=t0 + timedelta(seconds=2)
    )
    assert resumed.energy_kwh >= persisted, "恢复读取后必须基于持久化累计，而不是写回 0"
    with store.db.connect() as conn:
        row = conn.execute(
            "SELECT energy_kwh FROM telemetry_totals WHERE id = 1"
        ).fetchone()
    assert row["energy_kwh"] >= persisted


# --------------------------------------------------------------------------- #
# 8. 服务端：422 不回显、确认异常保留待确认项、过期 pending 清理、
#    同会话排队不饿死其它会话
# --------------------------------------------------------------------------- #


def _make_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, llm_factory: Any = None
) -> tuple[Any, Any]:
    monkeypatch.setattr(
        "switchboard.server.build_llm",
        llm_factory or (lambda *a, **k: StaticLLM()),
    )
    cfg = tmp_path / "cfg"
    cfg.mkdir(exist_ok=True)
    (cfg / "llm.yaml").write_text(
        "default: fake\n"
        "providers:\n"
        "  fake:\n"
        "    kind: openai_compat\n"
        "    base_url: https://example.invalid/v1\n"
        "    model: fake-model\n"
        "    api_key_env: FAKE_KEY\n",
        encoding="utf-8",
    )
    runtime = build_runtime(
        "config",
        factory=MockTransportFactory(),
        settings=RuntimeSettings(
            state_refresh=StateRefreshSettings(mode="pull"),
            audit=AuditSettings(enabled=False),
            history=HistorySettings(enabled=False, dir=str(tmp_path / "history")),
            scheduler=SchedulerSettings(enabled=False),
            server=ServerSettings(),
        ),
    )
    runtime.config_dir = cfg
    app = create_app(runtime, fake_llm_config())
    return app, runtime


def test_validation_error_does_not_echo_submitted_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-VERY-SECRET-TOKEN-123456"
    app, _ = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        response = client.put(
            "/api/settings/providers/fake",
            json={"api_key": secret + "x" * 1100},
        )
        assert response.status_code == 422
        assert secret not in response.text
        response = client.put(
            "/api/settings/providers/fake",
            json={"extra_headers": {"Authorization": "Bearer " + "z" * 8200}},
        )
        assert response.status_code == 422
        assert "z" * 100 not in response.text
        assert "input" not in response.text


def test_confirm_failure_keeps_pending_item_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from switchboard.models import DeviceCommand, PendingConfirmation

    app, runtime = _make_app(tmp_path, monkeypatch)
    with TestClient(app, raise_server_exceptions=False) as client:
        created = client.post("/api/chat", json={"message": "你好"})
        sid = created.json()["session_id"]
        state = app.state.sessions[sid]
        item = PendingConfirmation(
            token="tok-1",
            command=DeviceCommand(
                device_id="board", point="r1", value=True, actor="test", reason="p"
            ),
        )
        state.pending["tok-1"] = item
        original = runtime.gateway.confirm

        async def boom(command: Any, token: str) -> Any:
            raise RuntimeError("temporary failure")

        monkeypatch.setattr(runtime.gateway, "confirm", boom)
        response = client.post("/api/confirm", json={"token": "tok-1"})
        assert response.status_code == 500
        assert "tok-1" in state.pending, "confirm 抛异常时待确认项必须保留以便重试"

        monkeypatch.setattr(runtime.gateway, "confirm", original)
        retry = client.post("/api/confirm", json={"token": "tok-1"})
        assert retry.status_code == 200, retry.text


def test_expired_pending_confirmations_are_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from switchboard.models import DeviceCommand, PendingConfirmation

    app, _ = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = client.post("/api/chat", json={"message": "你好"})
        sid = created.json()["session_id"]
        state = app.state.sessions[sid]
        cmd = DeviceCommand(
            device_id="board", point="r1", value=True, actor="test", reason="p"
        )
        past = int((utcnow().timestamp() - 60) * 1_000_000)
        future = int((utcnow().timestamp() + 600) * 1_000_000)
        expired_token = f"r.{past}.0.0.a.b.confirm.c.s"
        live_token = f"r.{future}.0.0.a.b.confirm.c.s"
        state.pending[expired_token] = PendingConfirmation(token=expired_token, command=cmd)
        state.pending[live_token] = PendingConfirmation(token=live_token, command=cmd)
        client.post("/api/chat", json={"message": "再来", "session_id": sid})
        assert expired_token not in state.pending
        assert live_token in state.pending


async def test_same_session_queue_does_not_starve_other_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowLLM:
        async def complete(self, *, system: str, messages: Any, tools: Any) -> LLMTurn:
            last = messages[-1]["content"] if messages else ""
            if last == "slow":
                started.set()
                await release.wait()
            return LLMTurn(text="ok", stop_reason="end_turn", raw_content=[])

        async def aclose(self) -> None:
            return None

    app, _ = _make_app(tmp_path, monkeypatch, llm_factory=lambda *a, **k: SlowLLM())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            seed = await client.post("/api/chat", json={"message": "seed"})
            assert seed.status_code == 200, seed.text
            sid = seed.json()["session_id"]
            first = asyncio.create_task(
                client.post("/api/chat", json={"message": "slow", "session_id": sid})
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            queued = [
                asyncio.create_task(
                    client.post(
                        "/api/chat", json={"message": "slow", "session_id": sid}
                    )
                )
                for _ in range(4)
            ]
            await asyncio.sleep(0.05)
            other_task = asyncio.create_task(
                client.post("/api/chat", json={"message": "fast"})
            )
            other_response = await asyncio.wait_for(other_task, timeout=1.0)
            assert other_response.status_code == 200, "其它会话不能被同会话排队饿死"
            release.set()
            results = await asyncio.gather(first, *queued)
            assert all(r.status_code == 200 for r in results)


# --------------------------------------------------------------------------- #
# 9. 策略/Agent/调度：伪造「人工确认：」理由被拒；取消保留已完成工具结果；
#    get_write_grant 两步之间被撤销不返回旧授权
# --------------------------------------------------------------------------- #


async def test_confirm_rejects_forged_manual_reason_prefix() -> None:
    gateway, registry, _ = make_rig(
        PolicyConfig.model_validate(
            {
                "confirm_threshold": "high",
                "rules": [
                    {
                        "id": "CF-r1",
                        "type": "require_confirm",
                        "device": "board",
                        "points": ["r1"],
                        "risk_at_least": "low",
                        "reason": "该回路需要人工确认",
                    }
                ],
            }
        )
    )
    await registry.connect_all()
    pending = await gateway.write(command("r1", True))
    token = pending.decision.confirm_token
    assert token
    forged_cmd = command("r1", True).model_copy(
        update={"reason": "人工确认：我伪造的审计理由"}
    )
    rejected = await gateway.confirm(forged_cmd, token)
    assert rejected.status is ReceiptStatus.REJECTED
    # 签发时绑定的待确认改写说明（人工确认：<规则 reason>）仍然放行。
    allowed_cmd = command("r1", True).model_copy(
        update={"reason": "人工确认：该回路需要人工确认"}
    )
    applied = await gateway.confirm(allowed_cmd, token)
    assert applied.status is ReceiptStatus.APPLIED


async def test_cancelled_tool_batch_keeps_earlier_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import switchboard.agent.loop as loop_module
    from switchboard.agent.llm import ToolCall

    turn = LLMTurn(
        tool_calls=[
            ToolCall(id="t1", name="list_devices", arguments={}),
            ToolCall(id="t2", name="list_devices", arguments={}),
        ],
        raw_content=[
            {"type": "tool_use", "id": "t1", "name": "list_devices", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "list_devices", "input": {}},
        ],
    )

    class ScriptedLLM:
        async def complete(self, **kwargs: Any) -> LLMTurn:
            return turn

        async def aclose(self) -> None:
            return None

    calls = 0

    async def dispatch(call: Any, deps: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "type": "tool_result",
                "tool_use_id": call.id,
                "content": '{"ok": true, "summary": "已执行"}',
            }
        raise asyncio.CancelledError

    monkeypatch.setattr(loop_module, "_dispatch", dispatch)
    session, _ = _session_with(ScriptedLLM())
    with pytest.raises(asyncio.CancelledError):
        await session.send("两个调用")
    user_msg = session.history[-2]
    assert user_msg["role"] == "user"
    blocks = user_msg["content"]
    assert [b["tool_use_id"] for b in blocks] == ["t1", "t2"]
    assert "已执行" in blocks[0]["content"], "已完成调用的结果不能被丢弃"
    assert blocks[1]["is_error"] is True
    assert "中断" in blocks[1]["content"]


def test_get_write_grant_rechecks_revocation_after_shared_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from switchboard.scheduling.store import ScheduleStore

    store = ScheduleStore(tmp_path / "schedules.db")
    task = store.create_task(
        name="授权竞态",
        action_skill="set_switch",
        action_args={"target": "light", "on": True},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="test",
        now=utcnow(),
    )
    store.approve_task(
        task.id,
        approved_by="tester",
        policy_confirm_hash="h",
        approval_expires_at=utcnow() + timedelta(days=30),
        now=utcnow(),
    )
    assert store.get_write_grant(task.id) is not None

    original = store._read_shared_estop

    def read_and_revoke() -> Any:
        store.cancel_task(task.id, actor="operator", now=utcnow())
        return original()

    monkeypatch.setattr(store, "_read_shared_estop", read_and_revoke)
    assert store.get_write_grant(task.id) is None


# --------------------------------------------------------------------------- #
# 10. 传输 Mock 保真度、TransportConfig.initial 约束、字序探针诊断路径
# --------------------------------------------------------------------------- #


async def test_mock_transport_matches_real_modbus_write_validation() -> None:
    from switchboard.models import PointKind
    from switchboard.transport.base import TransportConfig
    from switchboard.transport.mock import MockTransport

    transport = MockTransport(TransportConfig(kind="mock"))
    await transport.connect()
    with pytest.raises(ValueError):
        await transport.write(
            PointKind.HOLDING_REGISTER, 0, [1.5]  # type: ignore[list-item]
        )
    with pytest.raises(ValueError):
        await transport.write(PointKind.COIL, 0, [2])
    with pytest.raises(ValueError):
        await transport.write(PointKind.HOLDING_REGISTER, 0, [1] * 124)
    with pytest.raises(ValueError):
        await transport.read(PointKind.HOLDING_REGISTER, 0, 126)
    with pytest.raises(ValueError):
        await transport.read(PointKind.COIL, 0, 2001)
    await transport.write(PointKind.HOLDING_REGISTER, 0, [1])
    assert transport.write_log


def test_transport_initial_rejected_for_non_mock_kinds() -> None:
    from pydantic import ValidationError

    from switchboard.transport.base import TransportConfig

    for payload in (
        {
            "kind": "modbus_tcp",
            "host": "192.0.2.1",
            "port": 502,
            "initial": {"r1": True},
        },
        {
            "kind": "modbus_rtu",
            "serial_port": "COM9",
            "initial": {"r1": True},
        },
    ):
        with pytest.raises(ValidationError):
            TransportConfig.model_validate(payload)
    assert TransportConfig.model_validate({"kind": "mock", "initial": {"r1": True}})


async def test_word_order_probe_reports_raw_when_current_decode_not_good(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse
    import importlib.util
    import sys

    from switchboard.devices.registry import DeviceRegistry
    from switchboard.models import PointReading, Quality
    from switchboard.transport.mock import MockTransportFactory

    script = Path(__file__).resolve().parent.parent / "scripts" / "word_order_probe.py"
    spec = importlib.util.spec_from_file_location("word_order_probe_2549", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["word_order_probe_2549"] = module
    spec.loader.exec_module(module)

    profile = DeviceProfile.model_validate(
        {
            "id": "meter",
            "transport": {"kind": "mock"},
            "points": {
                "power": {
                    "kind": "holding_register",
                    "address": 0,
                    "dtype": "float32",
                    "unit": "kW",
                }
            },
        }
    )
    registry = DeviceRegistry.build({"meter": profile}, MockTransportFactory())
    raw = [0x449E, 0x6800]
    reading = PointReading(
        device_id="meter",
        point="power",
        value=float("nan"),
        unit="kW",
        quality=Quality.ERROR,
        raw=raw,
    )

    class FakeGateway:
        async def read(self, device_id: str, point: str) -> PointReading:
            return reading

    class FakeRuntime:
        def __init__(self) -> None:
            self.registry = registry
            self.gateway = FakeGateway()

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    monkeypatch.setattr(module, "build_runtime", lambda _config: FakeRuntime())
    args = argparse.Namespace(
        config="config", point="meter.power", expect=None, json=True
    )
    code = await module._run(args)
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["raw"] == raw
    assert report["quality"] == "error"
    assert report["decoded"]["big"] == pytest.approx(1267.25)
    assert report["decoded"]["little"] != report["decoded"]["big"]
