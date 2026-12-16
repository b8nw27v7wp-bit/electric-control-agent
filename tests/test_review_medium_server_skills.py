"""全量 code review 中优先级修复回归（server / cli / skills）。

覆盖：provider 敏感头掩码与探测防密钥外泄、回环 Origin 端口校验、
急停异常清理、复位审计、cancel_schedule 确认门、会话惰性回收与切换失败保留、
跨协议 transcript 恢复、调度端点不阻塞事件循环、chat reset 锁内执行，
以及若干 Skill/CLI 低优先级健壮性修复。
"""

from __future__ import annotations

import asyncio
import copy
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from support import (
    StaticLLM,
    fake_llm_config,
    make_context,
    make_resolver,
    make_rig,
)

from switchboard import cli
from switchboard.agent.llm import LLMTurn
from switchboard.config import build_runtime
from switchboard.errors import SettingsError
from switchboard.history import ChatSession, HistoryError
from switchboard.models import (
    DeviceCommand,
    PendingConfirmation,
)
from switchboard.server import create_app
from switchboard.settings import (
    AuditSettings,
    HistorySettings,
    LLMConfig,
    ProviderConfig,
    RuntimeSettings,
    SchedulerSettings,
    ServerSettings,
    StateRefreshSettings,
    load_llm_config,
    save_provider,
)
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.history_data import UpdateHistoryArgs, UpdateHistorySkill
from switchboard.skills.builtin.meter import ReadMeterArgs, ReadMeterSkill
from switchboard.skills.builtin.schedule import CancelScheduleArgs, CancelScheduleSkill
from switchboard.skills.builtin.switch import SetLevelArgs, SetLevelSkill
from switchboard.skills.builtin.temperature import (
    ApplyWeatherSetpointSkill,
    GetWeatherSkill,
)
from switchboard.transport.mock import MockTransportFactory

PROJECT_ROOT = Path(__file__).resolve().parent.parent

BASE_YAML = """\
default: fake
providers:
  fake:
    kind: openai_compat
    base_url: https://example.invalid/v1
    model: fake-model
    api_key_env: FAKE_KEY
    supports_tools: true
    supports_tool_choice: true
"""


def _settings(
    *,
    history_dir: Path | None = None,
    scheduler_path: Path | None = None,
) -> RuntimeSettings:
    return RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        history=HistorySettings(
            enabled=history_dir is not None,
            dir=str(history_dir or Path("unused-history")),
            sample_interval_s=60.0,
        ),
        scheduler=(
            SchedulerSettings(enabled=True, path=str(scheduler_path))
            if scheduler_path is not None
            else SchedulerSettings(enabled=False)
        ),
        server=ServerSettings(),
    )


def _make_runtime(
    tmp_path: Path | None = None,
    *,
    history_dir: Path | None = None,
    scheduler_path: Path | None = None,
):
    return build_runtime(
        "config",
        factory=MockTransportFactory(),
        settings=_settings(history_dir=history_dir, scheduler_path=scheduler_path),
    )


def _cfg_dir(tmp_path: Path) -> Path:
    cfg = tmp_path / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "llm.yaml").write_text(BASE_YAML, encoding="utf-8")
    return cfg


def _provider_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path]:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    cfg = _cfg_dir(tmp_path)
    runtime = _make_runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))
    return TestClient(app), cfg


# --------------------------------------------------------------------------- #
# M2：provider 敏感头不回显；probe 防已存密钥被发往任意地址
# --------------------------------------------------------------------------- #


def test_provider_extra_headers_are_masked_in_get_and_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-header-secret-xyz"
    cfg = _cfg_dir(tmp_path)
    (cfg / "llm.yaml").write_text(
        BASE_YAML.replace(
            "    supports_tool_choice: true\n",
            "    supports_tool_choice: true\n"
            "    extra_headers:\n"
            f"      Authorization: '{secret}'\n"
            "      X-Api-Key: 'sk-other-secret'\n"
            "      X-Title: 'switchboard-test'\n",
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _make_runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))
    with TestClient(app) as client:
        got = client.get("/api/settings/providers")
        assert got.status_code == 200
        assert secret not in got.text
        assert "sk-other-secret" not in got.text
        item = got.json()["providers"][0]
        assert item["extra_headers"]["Authorization"] == "***"
        assert item["extra_headers"]["X-Api-Key"] == "***"
        assert item["extra_headers"]["X-Title"] == "switchboard-test"

        new_secret = "sk-new-header-secret"
        put = client.put(
            "/api/settings/providers/fake",
            json={
                "model": "fake-2",
                "extra_headers": {
                    "Authorization": f"Bearer {new_secret}",
                    "X-Title": "still-visible",
                },
            },
        )
        assert put.status_code == 200, put.text
        assert new_secret not in put.text
        assert put.json()["provider"]["extra_headers"]["Authorization"] == "***"
        assert put.json()["provider"]["extra_headers"]["X-Title"] == "still-visible"


def test_probe_refuses_to_send_stored_key_to_another_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    cfg = _cfg_dir(tmp_path)
    save_provider(cfg, "fake", {}, api_key="sk-stored-secret")
    runtime = _make_runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))

    calls: list[Any] = []

    class FakeLLM:
        async def complete(self, **kwargs: Any) -> LLMTurn:
            calls.append(kwargs)
            return LLMTurn(text="pong", stop_reason="end_turn", raw_content=[])

        async def aclose(self) -> None:
            return None

    def fake_build_one(*args: Any, **kwargs: Any) -> FakeLLM:
        calls.append(("build", args, kwargs))
        return FakeLLM()

    monkeypatch.setattr("switchboard.server.build_one", fake_build_one)

    with TestClient(app) as client:
        blocked = client.post(
            "/api/settings/providers/fake/probe",
            json={"draft": {"base_url": "https://evil.invalid/v1"}},
        )
        assert blocked.status_code == 200
        body = blocked.json()
        assert body["ok"] is False
        assert "同源" in body["error"]
        assert calls == [], "跨源探测必须在构造客户端前拒绝，不能发出请求"

        # 同源路径变更允许沿用已存密钥。
        same_origin = client.post(
            "/api/settings/providers/fake/probe",
            json={"draft": {"base_url": "https://example.invalid/v2"}},
        )
        assert same_origin.status_code == 200
        assert same_origin.json()["ok"] is True
        assert calls

        # 显式提供草稿密钥时可探测任意地址（不涉及已存凭据）。
        calls.clear()
        explicit = client.post(
            "/api/settings/providers/fake/probe",
            json={
                "draft": {
                    "base_url": "https://other.invalid/v1",
                    "api_key": "sk-draft-only",
                }
            },
        )
        assert explicit.status_code == 200
        assert explicit.json()["ok"] is True
        assert calls


# --------------------------------------------------------------------------- #
# M3：回环 Origin 端口校验
# --------------------------------------------------------------------------- #


def test_loopback_origin_port_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app = create_app(_make_runtime(), fake_llm_config())
    with TestClient(app) as client:
        other_port = client.post(
            "/api/scenes/outpatient_day",
            headers={"origin": "http://localhost:3000"},
        )
        assert other_port.status_code == 403
        same_port = client.post(
            "/api/scenes/outpatient_day",
            headers={"origin": "http://127.0.0.1:8080"},
        )
        assert same_port.status_code == 200


def test_loopback_origin_respects_effective_port_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app = create_app(_make_runtime(), fake_llm_config(), port=9090)
    with TestClient(app) as client:
        rejected = client.post(
            "/api/scenes/outpatient_day",
            headers={"origin": "http://127.0.0.1:8080"},
        )
        assert rejected.status_code == 403
        accepted = client.post(
            "/api/scenes/outpatient_day",
            headers={"origin": "http://127.0.0.1:9090"},
        )
        assert accepted.status_code == 200


# --------------------------------------------------------------------------- #
# M5 / M6：急停异常也清理待确认；复位写审计
# --------------------------------------------------------------------------- #


def test_estop_clears_pending_even_when_gateway_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _make_runtime()
    app = create_app(runtime, fake_llm_config())
    with TestClient(app, raise_server_exceptions=False) as client:
        sid = client.post("/api/chat", json={"message": "你好"}).json()["session_id"]
        state = app.state.sessions[sid]
        item = PendingConfirmation(
            token="tok-1",
            command=DeviceCommand(
                device_id="fresh_air_plant",
                point="fresh_air_unit_1_enable",
                value=False,
                actor="test",
                reason="pending",
            ),
        )
        state.pending["tok-1"] = item
        state.session._pending.append(item)

        async def boom(**kwargs: Any) -> Any:
            raise RuntimeError("gateway failure")

        monkeypatch.setattr(runtime.gateway, "emergency_stop", boom)
        response = client.post("/api/estop")
        assert response.status_code == 500
        assert state.pending == {}
        assert state.session.pending_confirmations == []


def test_resume_records_audit_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _make_runtime()
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        assert client.post("/api/estop").status_code == 200
        assert client.post("/api/resume").json()["halted"] is False
        records = client.get("/api/audit").json()["records"]
        resets = [
            record
            for record in records
            if record.get("kind") == "event" and record.get("event") == "estop_reset"
        ]
        assert resets, "复位急停必须留审计事件"
        latest = resets[-1]
        assert latest["actor"] == "web:resume"
        assert latest["event_data"]["was_halted"] is True
        assert latest["event_data"]["halted"] is False


# --------------------------------------------------------------------------- #
# M7：cancel_schedule 人工确认门
# --------------------------------------------------------------------------- #


async def test_cancel_schedule_requires_explicit_confirmation() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    class FakeStore:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def cancel_task(self, task_id: str, *, actor: str, now: Any) -> None:
            self.calls.append(task_id)
            return None

    store = FakeStore()
    ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        make_resolver(registry),
        schedules=store,  # type: ignore[arg-type]
        session_id="agent-session",
    )

    unconfirmed = await CancelScheduleSkill().run(
        CancelScheduleArgs(task_id="task-1"), ctx
    )
    assert not unconfirmed.ok
    assert "confirm=true" in unconfirmed.summary
    assert store.calls == [], "未确认时不得调用 cancel_task"

    confirmed = await CancelScheduleSkill().run(
        CancelScheduleArgs(task_id="task-1", confirm=True), ctx
    )
    assert not confirmed.ok, "fake store 返回 None，应走未找到分支"
    assert store.calls == ["task-1"]


# --------------------------------------------------------------------------- #
# M14：设置变更不打断在用会话；切换失败保留旧会话
# --------------------------------------------------------------------------- #


class TrackingLLM:
    def __init__(self) -> None:
        self.closed = False

    async def complete(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[Any]
    ) -> LLMTurn:
        return LLMTurn(text="ok", stop_reason="end_turn", raw_content=[])

    async def aclose(self) -> None:
        self.closed = True


def test_switch_to_invalid_provider_keeps_existing_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking = TrackingLLM()
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: tracking)
    runtime = _make_runtime()
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        sid = client.post("/api/chat", json={"message": "你好"}).json()["session_id"]
        old = app.state.sessions[sid]
        failed = client.post(
            "/api/chat",
            json={"message": "再试", "session_id": sid, "provider": "no-such-provider"},
        )
        assert failed.status_code == 400
        assert app.state.sessions.get(sid) is old
        assert tracking.closed is False


async def test_busy_session_is_retired_after_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg_dir(tmp_path)
    runtime = _make_runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))
    await runtime.start()
    try:
        started = asyncio.Event()
        release = asyncio.Event()
        instances: list[Any] = []

        class BlockingLLM:
            def __init__(self) -> None:
                self.closed = False
                self.calls = 0
                instances.append(self)

            async def complete(
                self, *, system: str, messages: list[dict[str, Any]], tools: list[Any]
            ) -> LLMTurn:
                self.calls += 1
                if self.calls == 1:
                    started.set()
                    await release.wait()
                return LLMTurn(text="ok", stop_reason="end_turn", raw_content=[])

            async def aclose(self) -> None:
                self.closed = True

        monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: BlockingLLM())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            chat_task = asyncio.create_task(
                client.post("/api/chat", json={"message": "你好"})
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            sid = next(iter(app.state.sessions))
            old = app.state.sessions[sid]
            saved = await client.put(
                "/api/settings/providers/fake", json={"model": "fake-new"}
            )
            assert saved.status_code == 200, saved.text
            # 正在处理对话的会话不能被立即关闭/删除。
            assert app.state.sessions.get(sid) is old
            assert old.retire_after_turn is True
            assert instances and instances[0].closed is False

            release.set()
            response = await asyncio.wait_for(chat_task, timeout=2)
            assert response.status_code == 200
            assert app.state.sessions.get(sid) is None
            assert instances[0].closed is True
    finally:
        for state in list(app.state.sessions.values()):
            await state.session.aclose()
        await runtime.stop()


# --------------------------------------------------------------------------- #
# M16：跨协议 transcript 恢复
# --------------------------------------------------------------------------- #


def test_cross_protocol_transcript_is_not_replayed_to_other_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_messages: list[list[dict[str, Any]]] = []

    class CapturingLLM:
        async def complete(
            self, *, system: str, messages: list[dict[str, Any]], tools: list[Any]
        ) -> LLMTurn:
            seen_messages.append(copy.deepcopy(messages))
            return LLMTurn(text="（测试）已收到。", stop_reason="end_turn", raw_content=[])

    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: CapturingLLM())
    runtime = _make_runtime(history_dir=tmp_path / "history")
    config = LLMConfig(
        default="claude",
        providers={
            "claude": ProviderConfig(kind="anthropic", model="claude-test", extra_headers={}),
            "fake": ProviderConfig(
                kind="openai_compat",
                base_url="https://example.invalid/v1",
                model="fake-model",
            ),
        },
    )
    app = create_app(runtime, config)
    with TestClient(app) as client:
        assert runtime.history is not None
        runtime.history.chats.save(
            ChatSession(
                session_id="sess-openai",
                provider="fake",
                model="fake-model",
                transcript=[
                    {"role": "user", "content": "旧问题"},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "_openai_message": True,
                                "role": "assistant",
                                "content": "旧答复",
                                "tool_calls": None,
                            }
                        ],
                    },
                ],
            )
        )
        response = client.post(
            "/api/chat",
            json={
                "message": "继续",
                "session_id": "sess-openai",
                "provider": "claude",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["session_id"] == "sess-openai", "保留会话 id，从空上下文新开"
        state = app.state.sessions["sess-openai"]
        flat = str(state.session.messages)
        assert "_openai_message" not in flat
        assert "旧问题" not in flat
        assert seen_messages
        assert "_openai_message" not in str(seen_messages[0])


# --------------------------------------------------------------------------- #
# M27：调度端点不阻塞事件循环；chat reset 在会话锁内
# --------------------------------------------------------------------------- #


async def test_schedule_endpoints_use_worker_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _make_runtime(scheduler_path=tmp_path / "schedules.db")
    app = create_app(runtime, fake_llm_config())
    await runtime.start()
    try:
        store = runtime.scheduler_store
        assert store is not None
        loop_thread = threading.get_ident()
        seen_threads: list[int] = []

        def fake_list_tasks(*args: Any, **kwargs: Any) -> list[Any]:
            seen_threads.append(threading.get_ident())
            return []

        def fake_list_runs(*args: Any, **kwargs: Any) -> list[Any]:
            seen_threads.append(threading.get_ident())
            return []

        monkeypatch.setattr(store, "list_tasks", fake_list_tasks)
        monkeypatch.setattr(store, "list_runs", fake_list_runs)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get("/api/schedules")
            assert response.status_code == 200
            assert seen_threads and all(tid != loop_thread for tid in seen_threads)
    finally:
        await runtime.stop()


async def test_chat_reset_happens_inside_session_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _make_runtime()
    app = create_app(runtime, fake_llm_config())
    await runtime.start()
    try:
        second_started = asyncio.Event()
        release_second = asyncio.Event()
        captured: list[list[dict[str, Any]]] = []

        class ControlledLLM:
            async def complete(
                self, *, system: str, messages: list[dict[str, Any]], tools: list[Any]
            ) -> LLMTurn:
                captured.append(copy.deepcopy(messages))
                if len(captured) == 2:
                    second_started.set()
                    await release_second.wait()
                return LLMTurn(
                    text=f"reply-{len(captured)}",
                    stop_reason="end_turn",
                    raw_content=[],
                )

        monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: ControlledLLM())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            first = await client.post("/api/chat", json={"message": "hello"})
            assert first.status_code == 200
            sid = first.json()["session_id"]

            blocked = asyncio.create_task(
                client.post(
                    "/api/chat", json={"message": "blocked", "session_id": sid}
                )
            )
            await asyncio.wait_for(second_started.wait(), timeout=2)
            resetting = asyncio.create_task(
                client.post(
                    "/api/chat",
                    json={"message": "resetting", "session_id": sid, "reset": True},
                )
            )
            await asyncio.sleep(0.05)
            assert not resetting.done(), "reset 请求必须等待会话锁"
            release_second.set()
            assert (await asyncio.wait_for(blocked, timeout=2)).status_code == 200
            final = await asyncio.wait_for(resetting, timeout=2)
            assert final.status_code == 200
            # 第三次模型调用（reset 后的新轮）不应带回被清空前的任何消息。
            assert captured[2] == [{"role": "user", "content": "resetting"}]
    finally:
        for state in list(app.state.sessions.values()):
            await state.session.aclose()
        await runtime.stop()


# --------------------------------------------------------------------------- #
# 低优先级：Skill / CLI 健壮性
# --------------------------------------------------------------------------- #


async def test_set_level_rejects_non_percent_and_missing_range() -> None:
    from support import PROFILE

    profile = copy.deepcopy(PROFILE)
    profile["points"]["temp_setpoint"] = {
        "kind": "holding_register",
        "address": 20,
        "dtype": "uint16",
        "min_value": 18,
        "max_value": 28,
        "unit": "°C",
    }
    profile["points"]["raw_reg"] = {
        "kind": "holding_register",
        "address": 21,
        "dtype": "uint16",
        "unit": "%",
    }
    signals = {
        "signals": {
            "light": {"device": "board", "point": "r1"},
            "temp_setpoint": {"device": "board", "point": "temp_setpoint"},
            "raw_reg": {"device": "board", "point": "raw_reg"},
        }
    }
    from switchboard.devices.resolver import DeviceResolver, SignalConfig

    gateway, registry, _ = make_rig(profile=profile)
    await registry.connect_all()
    resolver = DeviceResolver(SignalConfig.model_validate(signals), registry)
    ctx = SkillContext(gateway, gateway.shadow, registry, resolver, session_id="test")

    temp = await SetLevelSkill().run(
        SetLevelArgs(target="temp_setpoint", percent=50), ctx
    )
    assert not temp.ok
    assert "°C" in temp.summary and "set_temperature" in temp.summary

    no_range = await SetLevelSkill().run(
        SetLevelArgs(target="raw_reg", percent=50), ctx
    )
    assert not no_range.ok
    assert "量程" in no_range.summary


async def test_read_meter_rejects_too_many_targets() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)
    with pytest.raises(ValidationError):
        ReadMeterArgs(targets=["light"] * 33)
    # 32 个合法（虽然重复，校验只看数量）
    result = await ReadMeterSkill().run(ReadMeterArgs(targets=["light"] * 32), ctx)
    assert result.ok


async def test_update_history_normalizes_history_error() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    class BrokenCatalog:
        def rename_session(self, *args: Any, **kwargs: Any) -> Any:
            raise HistoryError("数据库损坏")

        def delete_session(self, *args: Any, **kwargs: Any) -> Any:
            raise HistoryError("数据库损坏")

    ctx = make_context(gateway, registry, history=BrokenCatalog())
    renamed = await UpdateHistorySkill().run(
        UpdateHistoryArgs(
            action="rename_session", session_id="s1", title="新标题"
        ),
        ctx,
    )
    assert not renamed.ok and "数据库损坏" in renamed.summary

    deleted = await UpdateHistorySkill().run(
        UpdateHistoryArgs(action="delete_session", session_id="s1", confirm=True),
        ctx,
    )
    assert not deleted.ok and "数据库损坏" in deleted.summary


def test_temperature_skill_descriptions_are_not_hardcoded_location() -> None:
    for skill in (GetWeatherSkill, ApplyWeatherSetpointSkill):
        assert "宁波" not in skill.description
        assert "location_name" in skill.description or "配置地点" in skill.description


def test_run_scene_uses_web_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _make_runtime()
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        assert client.post("/api/scenes/outpatient_day").status_code == 200
        actors = {record.actor for record in runtime.audit.recent(100)}
        assert "web" in actors
        assert "agent:web-scene" not in actors


def test_audit_cli_without_file_does_not_build_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cli, "_default_audit_path", lambda config: tmp_path / "missing-audit.jsonl"
    )

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("没有历史审计文件时不应装配运行时")

    monkeypatch.setattr(cli, "build_runtime", boom)
    code = cli.main(["audit"])
    assert code == 0
    assert "暂无审计记录" in capsys.readouterr().out


def test_chat_stops_runtime_when_llm_build_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRuntime:
        def __init__(self) -> None:
            self.stopped = False

        async def start(self, *, prewarm: bool = True) -> dict[str, Any]:
            return {}

        async def stop(self) -> None:
            self.stopped = True

    fake = FakeRuntime()
    monkeypatch.setattr(cli, "build_runtime", lambda *a, **k: fake)
    monkeypatch.setattr(cli, "load_llm_config", lambda config: LLMConfig())

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise SettingsError("缺少模型配置")

    monkeypatch.setattr(cli, "build_llm", boom)
    code = cli.main(["chat"])
    assert code == 2
    assert fake.stopped is True
