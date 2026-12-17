"""2026-12-16 代码审查 server.py 修复回归。

覆盖：设置校验错误不回显已存凭据、探测同源保护按实际目的地判断、
会话创建/回收并发（retire/inflight/删除）、并发急停刷新暂停计数、
批准与急停交错、生命周期清理健壮性、异常文本不回显、
畸形 Origin/base_url、testserver Host 白名单与请求模型边界。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from support import StaticLLM, fake_llm_config

from switchboard.agent.llm import LLMTurn
from switchboard.config import build_runtime
from switchboard.errors import LLMError
from switchboard.history import ChatSession, HistoryStore
from switchboard.models import utcnow
from switchboard.server import create_app
from switchboard.settings import (
    AuditSettings,
    HistorySettings,
    RuntimeSettings,
    SchedulerSettings,
    ServerSettings,
    StateRefreshSettings,
    load_llm_config,
    save_provider,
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


def _cfg_dir(tmp_path: Path) -> Path:
    cfg = tmp_path / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "llm.yaml").write_text(BASE_YAML, encoding="utf-8")
    return cfg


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
            SchedulerSettings(
                enabled=True, path=str(scheduler_path), poll_interval_s=300
            )
            if scheduler_path is not None
            else SchedulerSettings(enabled=False)
        ),
        server=ServerSettings(),
    )


def _runtime(
    *,
    history_dir: Path | None = None,
    scheduler_path: Path | None = None,
):
    return build_runtime(
        "config",
        factory=MockTransportFactory(),
        settings=_settings(history_dir=history_dir, scheduler_path=scheduler_path),
    )


def _client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    history_dir: Path | None = None,
) -> tuple[TestClient, Any]:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _runtime(history_dir=history_dir)
    app = create_app(runtime, fake_llm_config())
    return TestClient(app), runtime


# --------------------------------------------------------------------------- #
# HIGH：设置校验错误不得回显已存 extra_headers / api_keys
# --------------------------------------------------------------------------- #


def test_settings_errors_do_not_echo_stored_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_header = "sk-STORED-SECRET-ABC"
    secret_key = "sk-PLAINTEXT-KEY-XYZ"
    monkeypatch.delenv("FAKE_KEY", raising=False)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    cfg = _cfg_dir(tmp_path)
    save_provider(
        cfg,
        "fake",
        {"extra_headers": {"Authorization": secret_header}},
        api_key=secret_key,
    )
    runtime = _runtime()
    runtime.config_dir = cfg
    config = load_llm_config(cfg)
    assert config.providers["fake"].extra_headers["Authorization"] == secret_header
    app = create_app(runtime, config)

    with TestClient(app) as client:
        for payload in (
            {"model": ""},
            {"kind": "openai_compat", "base_url": None},
        ):
            response = client.put("/api/settings/providers/fake", json=payload)
            assert response.status_code == 400, payload
            assert secret_header not in response.text
            assert secret_key not in response.text

        for draft in ({"model": ""}, {"base_url": None}):
            response = client.post(
                "/api/settings/providers/fake/probe", json={"draft": draft}
            )
            assert response.status_code == 200, draft
            body = response.json()
            assert body["ok"] is False, draft
            assert secret_header not in response.text
            assert secret_key not in response.text


def test_delete_provider_validation_error_does_not_echo_local_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-LOCAL-ONLY-SECRET"
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    cfg = _cfg_dir(tmp_path)
    runtime = _runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))
    # 运行期本地覆盖层被手工改坏（含敏感头；温度越界触发校验失败）。
    (cfg / "llm.local.yaml").write_text(
        "providers:\n"
        "  other: {kind: openai_compat, base_url: 'https://x.invalid/v1', model: m}\n"
        "  broken:\n"
        "    kind: openai_compat\n"
        "    base_url: 'https://x.invalid/v1'\n"
        "    model: m\n"
        "    temperature: 9\n"
        "    extra_headers:\n"
        f"      Authorization: '{secret}'\n",
        encoding="utf-8",
    )
    with TestClient(app) as client:
        response = client.delete("/api/settings/providers/other")
        assert response.status_code == 400
        assert secret not in response.text


# --------------------------------------------------------------------------- #
# MEDIUM：探测沿用已存密钥时按实际目的地做同源校验
# --------------------------------------------------------------------------- #


def test_probe_refuses_kind_change_with_stored_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FAKE_KEY", raising=False)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    cfg = _cfg_dir(tmp_path)
    save_provider(cfg, "fake", {}, api_key="sk-stored-secret")
    runtime = _runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))

    calls: list[Any] = []

    class FakeLLM:
        async def complete(self, **kwargs: Any) -> LLMTurn:
            return LLMTurn(text="pong", stop_reason="end_turn", raw_content=[])

        async def aclose(self) -> None:
            return None

    def fake_build_one(*args: Any, **kwargs: Any) -> FakeLLM:
        calls.append((args, kwargs))
        return FakeLLM()

    monkeypatch.setattr("switchboard.server.build_one", fake_build_one)

    with TestClient(app) as client:
        for draft in (
            {"kind": "anthropic"},
            {"kind": "anthropic", "base_url": None},
            {"base_url": "https://x.invalid:abc/v1"},
        ):
            response = client.post(
                "/api/settings/providers/fake/probe", json={"draft": draft}
            )
            assert response.status_code == 200, draft
            body = response.json()
            assert body["ok"] is False, draft
            assert "sk-stored-secret" not in response.text
        assert calls == [], "沿用已存密钥的目标变化必须在构造客户端前拒绝"

        malformed = client.post(
            "/api/settings/providers/fake/probe",
            json={
                "draft": {
                    "base_url": "https://x.invalid:abc/v1",
                    "api_key": "sk-draft-only",
                }
            },
        )
        assert malformed.status_code == 200
        assert malformed.json()["ok"] is False
        assert calls == []

        allowed = client.post(
            "/api/settings/providers/fake/probe",
            json={"draft": {"kind": "anthropic", "api_key": "sk-draft-only"}},
        )
        assert allowed.status_code == 200
        assert allowed.json()["ok"] is True
        assert calls


# --------------------------------------------------------------------------- #
# MEDIUM：session_for / retire / eviction / delete 并发
# --------------------------------------------------------------------------- #


class _ScriptedLLM:
    """按实例序号/调用序号控制的假模型；被关闭后再调用会报错。"""

    def __init__(self, index: int, registry: _LLMRegistry) -> None:
        self.index = index
        self.closed = False
        self.calls = 0
        self._registry = registry

    async def complete(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[Any]
    ) -> LLMTurn:
        self._registry.calls.append(self.index)
        if self.closed:
            raise RuntimeError("LLM client already closed")
        self.calls += 1
        hook = self._registry.behavior(self.index, self.calls)
        if hook is not None:
            await hook()
        return LLMTurn(
            text=self._registry.reply(self.index, self.calls),
            stop_reason="end_turn",
            raw_content=[],
        )

    async def aclose(self) -> None:
        self.closed = True


class _LLMRegistry:
    def __init__(self, behavior: Any, reply: Any) -> None:
        self.instances: list[_ScriptedLLM] = []
        self.calls: list[int] = []
        self._behavior = behavior
        self._reply = reply

    def make(self) -> _ScriptedLLM:
        instance = _ScriptedLLM(len(self.instances), self)
        self.instances.append(instance)
        return instance

    def behavior(self, index: int, call: int) -> Any:
        return self._behavior(index, call)

    def reply(self, index: int, call: int) -> str:
        return self._reply(index, call)


async def test_chat_waits_for_retiring_session_and_keeps_both_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg_dir(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    def behavior(index: int, call: int) -> Any:
        if index == 0 and call == 1:
            async def block() -> None:
                started.set()
                await release.wait()

            return block
        return None

    def reply(index: int, call: int) -> str:
        return "reply-1" if index == 0 else "reply-2"

    registry = _LLMRegistry(behavior, reply)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: registry.make())
    runtime = _runtime(history_dir=tmp_path / "history")
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            first_task = asyncio.create_task(
                client.post("/api/chat", json={"message": "A"})
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            sid = next(iter(app.state.sessions))
            old = app.state.sessions[sid]

            saved = await client.put(
                "/api/settings/providers/fake", json={"model": "fake-new"}
            )
            assert saved.status_code == 200, saved.text
            assert old.retire_after_turn is True

            second_task = asyncio.create_task(
                client.post("/api/chat", json={"message": "B", "session_id": sid})
            )
            await asyncio.sleep(0.1)
            assert not second_task.done(), "同一 session_id 不能在旧轮次收尾前并发执行"
            assert registry.instances[0].closed is False

            release.set()
            first = await asyncio.wait_for(first_task, timeout=2)
            second = await asyncio.wait_for(second_task, timeout=2)
            assert first.status_code == 200, first.text
            assert second.status_code == 200, second.text
            assert first.json()["session_id"] == sid
            assert second.json()["session_id"] == sid
            assert registry.instances[0].closed is True

            detail = await client.get(f"/api/history/sessions/{sid}")
            assert detail.status_code == 200
            texts = [entry["text"] for entry in detail.json()["messages"]]
            assert texts == ["A", "reply-1", "B", "reply-2"]


async def test_retire_does_not_close_session_with_inflight_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg_dir(tmp_path)
    blocked_started = asyncio.Event()
    release = asyncio.Event()

    def behavior(index: int, call: int) -> Any:
        if index == 1:
            async def block() -> None:
                blocked_started.set()
                await release.wait()

            return block
        return None

    def reply(index: int, call: int) -> str:
        if index == 0:
            return "reply-S" if call == 2 else "created"
        return f"reply-{index}"

    registry = _LLMRegistry(behavior, reply)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: registry.make())
    runtime = _runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))

    async with app.router.lifespan_context(app):
        app.state.chat_semaphore = asyncio.Semaphore(1)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            created = await client.post("/api/chat", json={"message": "seed"})
            assert created.status_code == 200, created.text
            sid = created.json()["session_id"]
            state = app.state.sessions[sid]
            old_llm = registry.instances[0]

            blocked = asyncio.create_task(
                client.post("/api/chat", json={"message": "block"})
            )
            await asyncio.wait_for(blocked_started.wait(), timeout=2)

            waiting = asyncio.create_task(
                client.post("/api/chat", json={"message": "D", "session_id": sid})
            )
            await asyncio.sleep(0.1)
            assert state.inflight == 1
            assert state.lock.locked() is True, "排队请求先持会话锁再等全局信号量"

            saved = await client.put(
                "/api/settings/providers/fake", json={"model": "fake-new"}
            )
            assert saved.status_code == 200, saved.text
            # 配置变更只能标记回收，不能关闭仍在信号量上排队的请求引用的客户端。
            assert app.state.sessions.get(sid) is state
            assert state.retire_after_turn is True
            assert old_llm.closed is False

            release.set()
            blocked_resp = await asyncio.wait_for(blocked, timeout=2)
            d_resp = await asyncio.wait_for(waiting, timeout=2)
            assert blocked_resp.status_code == 200, blocked_resp.text
            assert d_resp.status_code == 200, d_resp.text
            assert d_resp.json()["session_id"] == sid
            assert d_resp.json()["reply"] == "reply-S"
            assert old_llm.closed is True


async def test_eviction_skips_inflight_session_waiting_for_semaphore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg_dir(tmp_path)
    blocked_started = asyncio.Event()
    release = asyncio.Event()

    def behavior(index: int, call: int) -> Any:
        if index == 1:
            async def block() -> None:
                blocked_started.set()
                await release.wait()

            return block
        return None

    def reply(index: int, call: int) -> str:
        return f"reply-{index}-{call}"

    registry = _LLMRegistry(behavior, reply)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: registry.make())
    monkeypatch.setattr("switchboard.server.MAX_SESSIONS", 2)
    runtime = _runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))

    async with app.router.lifespan_context(app):
        app.state.chat_semaphore = asyncio.Semaphore(1)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            created = await client.post("/api/chat", json={"message": "seed"})
            sid = created.json()["session_id"]
            state = app.state.sessions[sid]
            old_llm = registry.instances[0]

            blocked = asyncio.create_task(
                client.post("/api/chat", json={"message": "block"})
            )
            await asyncio.wait_for(blocked_started.wait(), timeout=2)

            waiting = asyncio.create_task(
                client.post("/api/chat", json={"message": "D", "session_id": sid})
            )
            await asyncio.sleep(0.1)
            assert state.inflight == 1

            extra = asyncio.create_task(
                client.post("/api/chat", json={"message": "E"})
            )
            await asyncio.sleep(0.1)
            assert app.state.sessions.get(sid) is state
            assert old_llm.closed is False

            release.set()
            for task in (blocked, waiting, extra):
                response = await asyncio.wait_for(task, timeout=2)
                assert response.status_code == 200, response.text
            assert app.state.sessions.get(sid) is state
            assert old_llm.closed is False


async def test_delete_history_during_turn_does_not_resurrect_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    def behavior(index: int, call: int) -> Any:
        if call == 2:
            async def block() -> None:
                started.set()
                await release.wait()

            return block
        return None

    registry = _LLMRegistry(behavior, lambda index, call: f"reply-{call}")
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: registry.make())
    runtime = _runtime(history_dir=tmp_path / "history")
    app = create_app(runtime, fake_llm_config())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            first = await client.post("/api/chat", json={"message": "first"})
            assert first.status_code == 200, first.text
            sid = first.json()["session_id"]
            state = app.state.sessions[sid]
            llm = registry.instances[0]

            blocked = asyncio.create_task(
                client.post(
                    "/api/chat", json={"message": "blocked", "session_id": sid}
                )
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            assert state.lock.locked() is True

            deleted = await client.delete(f"/api/history/sessions/{sid}")
            assert deleted.status_code == 200
            assert state.deleted is True
            assert state.retire_after_turn is True
            assert llm.closed is False, "在途对话不能在删库时被关闭客户端"

            release.set()
            response = await asyncio.wait_for(blocked, timeout=2)
            assert response.status_code == 200, response.text
            assert llm.closed is True

            assert (
                await client.get(f"/api/history/sessions/{sid}")
            ).status_code == 404
            listed = await client.get("/api/history/sessions")
            ids = [item["session_id"] for item in listed.json()["sessions"]]
            assert sid not in ids


async def test_sql_delete_during_turn_does_not_resurrect_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    def behavior(index: int, call: int) -> Any:
        if call == 2:
            async def block() -> None:
                started.set()
                await release.wait()

            return block
        return None

    registry = _LLMRegistry(behavior, lambda index, call: f"reply-{call}")
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: registry.make())
    runtime = _runtime(history_dir=tmp_path / "history")
    app = create_app(runtime, fake_llm_config())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            first = await client.post("/api/chat", json={"message": "first"})
            sid = first.json()["session_id"]
            state = app.state.sessions[sid]

            blocked = asyncio.create_task(
                client.post(
                    "/api/chat", json={"message": "blocked", "session_id": sid}
                )
            )
            await asyncio.wait_for(started.wait(), timeout=2)

            result = await client.post(
                "/api/history/sql",
                json={
                    "sql": f"DELETE FROM chat_sessions WHERE session_id = '{sid}'",
                    "confirm_write": True,
                },
            )
            assert result.status_code == 200
            assert result.json()["ok"] is True
            assert state.deleted is True
            assert state.retire_after_turn is True

            release.set()
            response = await asyncio.wait_for(blocked, timeout=2)
            assert response.status_code == 200, response.text
            assert (
                await client.get(f"/api/history/sessions/{sid}")
            ).status_code == 404


async def test_concurrent_restore_same_session_id_creates_single_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg_dir(tmp_path)
    history_dir = tmp_path / "history"
    seed = HistoryStore(history_dir)
    seed.chats.save(
        ChatSession(
            session_id="sess-restore",
            provider="fake",
            model="fake-model",
            transcript=[{"role": "user", "content": "旧问题"}],
        )
    )

    class SlowLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(
            self, *, system: str, messages: list[dict[str, Any]], tools: list[Any]
        ) -> LLMTurn:
            self.calls += 1
            await asyncio.sleep(0.05)
            return LLMTurn(
                text=f"reply-{self.calls}", stop_reason="end_turn", raw_content=[]
            )

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: SlowLLM())
    runtime = _runtime(history_dir=history_dir)
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            first, second = await asyncio.gather(
                client.post(
                    "/api/chat", json={"message": "m1", "session_id": "sess-restore"}
                ),
                client.post(
                    "/api/chat", json={"message": "m2", "session_id": "sess-restore"}
                ),
            )
            assert first.status_code == 200, first.text
            assert second.status_code == 200, second.text
            assert first.json()["session_id"] == "sess-restore"
            assert second.json()["session_id"] == "sess-restore"

            states = [
                state
                for state in app.state.sessions.values()
                if state.session.session_id == "sess-restore"
            ]
            assert len(states) == 1

            detail = await client.get("/api/history/sessions/sess-restore")
            assert detail.status_code == 200
            messages = detail.json()["messages"]
            user_texts = sorted(
                item["text"] for item in messages if item["role"] == "user"
            )
            assert user_texts == ["m1", "m2"]
            assert len(messages) == 4


# --------------------------------------------------------------------------- #
# MEDIUM：并发急停共享 pause_refresh 计数
# --------------------------------------------------------------------------- #


async def test_concurrent_estop_holds_refresh_pause_until_last_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _runtime()
    app = create_app(runtime, fake_llm_config())
    pause_calls: list[int] = []
    resume_calls: list[int] = []
    monkeypatch.setattr(runtime, "pause_refresh", lambda: pause_calls.append(1))
    monkeypatch.setattr(runtime, "resume_refresh", lambda: resume_calls.append(1))

    first_started = asyncio.Event()
    first_release = asyncio.Event()
    second_release = asyncio.Event()
    calls = 0

    async def fake_estop(**kwargs: Any) -> list[Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            await first_release.wait()
        else:
            await second_release.wait()
        return []

    monkeypatch.setattr(runtime.gateway, "emergency_stop", fake_estop)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            first_task = asyncio.create_task(client.post("/api/estop"))
            await asyncio.wait_for(first_started.wait(), timeout=2)
            second_task = asyncio.create_task(client.post("/api/estop"))
            await asyncio.sleep(0.05)

            first_release.set()
            first = await asyncio.wait_for(first_task, timeout=2)
            assert first.status_code == 200
            assert resume_calls == [], "另一个急停尚未完成时不能提前恢复轮询"

            second_release.set()
            second = await asyncio.wait_for(second_task, timeout=2)
            assert second.status_code == 200
            assert len(pause_calls) == 1
            assert len(resume_calls) == 1


# --------------------------------------------------------------------------- #
# MEDIUM：批准与急停交错
# --------------------------------------------------------------------------- #


async def test_approve_racing_with_estop_is_rejected_and_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", cfg)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = build_runtime(
        cfg,
        factory=MockTransportFactory(),
        settings=_settings(scheduler_path=tmp_path / "schedules.db"),
    )
    app = create_app(runtime, fake_llm_config())
    store = runtime.scheduler_store
    assert store is not None
    now = utcnow()
    when = (
        (now + timedelta(hours=1))
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .replace(microsecond=0)
        .isoformat()
    )
    task = store.create_task(
        name="race",
        action_skill="set_temperature",
        action_args={"target": "fresh_air_unit_1_temp_setpoint", "temperature_c": 25},
        when=when,
        timezone="Asia/Shanghai",
        created_by="agent:test",
        expires_at=now + timedelta(days=2),
        now=now,
    )

    original_approve = store.approve_task
    entered = threading.Event()
    release = threading.Event()

    def slow_approve(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        release.wait(timeout=5)
        return original_approve(*args, **kwargs)

    monkeypatch.setattr(store, "approve_task", slow_approve)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            approve_task = asyncio.create_task(
                client.post(f"/api/schedules/{task.id}/approve", json={})
            )
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set()

            estop = await client.post("/api/estop")
            assert estop.status_code == 200
            assert estop.json()["halted"] is True

            release.set()
            response = await asyncio.wait_for(approve_task, timeout=5)
            assert response.status_code == 409
            current = store.get_task(task.id)
            assert current is not None
            assert current.approval_status.value in {
                "pending_approval",
                "needs_reapproval",
            }
            assert store.get_write_grant(task.id) is None

            resumed = await client.post("/api/resume")
            assert resumed.status_code == 200
            assert resumed.json()["halted"] is False
            runner = app.state.scheduler_runner
            assert runner is not None
            await runner.tick()
            assert store.get_task(task.id).approval_status.value != "approved"
            assert store.get_write_grant(task.id) is None


# --------------------------------------------------------------------------- #
# MEDIUM：lifespan 清理健壮性
# --------------------------------------------------------------------------- #


def test_lifespan_cleanup_runs_when_startup_step_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", cfg)
    runtime = build_runtime(
        cfg,
        factory=MockTransportFactory(),
        settings=_settings(
            history_dir=tmp_path / "history",
            scheduler_path=tmp_path / "schedules.db",
        ),
    )
    assert runtime.scheduler_store is not None

    def boom(**kwargs: Any) -> int:
        raise RuntimeError("recover failed")

    monkeypatch.setattr(runtime.scheduler_store, "recover_interrupted_runs", boom)
    app = create_app(runtime, fake_llm_config())

    with pytest.raises(RuntimeError, match="recover failed"), TestClient(app):
        pass

    assert runtime._started is False
    assert not runtime.shadow._listeners


def test_lifespan_shutdown_continues_after_session_close_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _runtime()
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        client.post("/api/chat", json={"message": "one"})
        client.post("/api/chat", json={"message": "two"})
        states = list(app.state.sessions.values())
        assert len(states) == 2
        closed_second: list[str] = []

        async def boom() -> None:
            raise RuntimeError("close failed")

        second_state = states[1]
        original_second_close = second_state.session.aclose

        async def close_second() -> None:
            closed_second.append(second_state.session.session_id)
            await original_second_close()

        states[0].session.aclose = boom
        second_state.session.aclose = close_second

    assert closed_second == [second_state.session.session_id]
    assert runtime._started is False
    assert app.state.sessions == {}


# --------------------------------------------------------------------------- #
# LOW：/api/chat 不回显内部异常文本
# --------------------------------------------------------------------------- #


def test_chat_internal_error_detail_is_not_echoed_or_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_detail = "internal detail /srv/secret/path"

    class BoomLLM:
        async def complete(self, **kwargs: Any) -> LLMTurn:
            raise RuntimeError(secret_detail)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: BoomLLM())
    runtime = _runtime(history_dir=tmp_path / "history")
    app = create_app(runtime, fake_llm_config())
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/api/chat", json={"message": "hi"})
        assert response.status_code == 500
        assert secret_detail not in response.text
        assert "RuntimeError" not in response.text

        listed = client.get("/api/history/sessions").json()
        assert listed["sessions"]
        sid = listed["sessions"][0]["session_id"]
        detail = client.get(f"/api/history/sessions/{sid}").json()
        serialized = json.dumps(detail, ensure_ascii=False)
        assert secret_detail not in serialized
        assert "RuntimeError" not in serialized


def test_chat_llm_error_upstream_detail_is_not_echoed_or_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream_detail = "upstream 500 Authorization: Bearer sk-UPSTREAM-SECRET"

    class FailingLLM:
        async def complete(self, **kwargs: Any) -> LLMTurn:
            raise LLMError(upstream_detail)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: FailingLLM())
    runtime = _runtime(history_dir=tmp_path / "history")
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        response = client.post("/api/chat", json={"message": "hi"})
        assert response.status_code == 502
        assert upstream_detail not in response.text
        assert "sk-UPSTREAM-SECRET" not in response.text

        sid = client.get("/api/history/sessions").json()["sessions"][0]["session_id"]
        serialized = json.dumps(
            client.get(f"/api/history/sessions/{sid}").json(), ensure_ascii=False
        )
        assert upstream_detail not in serialized
        assert "sk-UPSTREAM-SECRET" not in serialized


def test_chat_llm_402_reports_actionable_message_without_upstream_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream_detail = (
        "deepseek-chat HTTP 402: {\"error\":{\"message\":\"Insufficient Balance\","
        "\"code\":\"insufficient_balance_error\"}} sk-UPSTREAM-SECRET"
    )

    class FailingLLM:
        async def complete(self, **kwargs: Any) -> LLMTurn:
            raise LLMError(
                upstream_detail,
                status_code=402,
                provider_code="insufficient_balance_error",
            )

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: FailingLLM())
    runtime = _runtime(history_dir=tmp_path / "history")
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        response = client.post("/api/chat", json={"message": "hi"})
        assert response.status_code == 502
        detail = response.json()["detail"]
        assert "余额不足" in detail
        assert upstream_detail not in response.text
        assert "sk-UPSTREAM-SECRET" not in response.text

        sid = client.get("/api/history/sessions").json()["sessions"][0]["session_id"]
        messages = client.get(f"/api/history/sessions/{sid}").json()["messages"]
        assert messages[-1]["role"] == "error"
        assert "余额不足" in messages[-1]["text"]
        serialized = json.dumps(messages, ensure_ascii=False)
        assert upstream_detail not in serialized
        assert "sk-UPSTREAM-SECRET" not in serialized


# --------------------------------------------------------------------------- #
# LOW：畸形 Origin / base_url 不产生 500；testserver Host 仅测试放行
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:abc",
        "http://127.0.0.1:99999",
        "http://[::1",
        "http://[bad]:8080",
    ],
)
def test_malformed_origin_is_rejected_with_403(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    client, runtime = _client(monkeypatch)
    response = client.post("/api/estop", headers={"origin": origin})
    assert response.status_code == 403, origin
    assert runtime.gateway.halted is False


def test_testserver_host_only_allowed_for_test_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app = create_app(_runtime(), fake_llm_config())
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200

    # 真实连接来源（scope.client 为对端地址）携带 Host: testserver 必须拒绝。
    with TestClient(app, client=("127.0.0.1", 55555)) as prod_like:
        assert prod_like.get("/api/health").status_code == 400


# --------------------------------------------------------------------------- #
# LOW：请求模型 unknown 字段与长度边界
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("POST", "/api/confirm", {"token": "x", "extra": 1}),
        (
            "POST",
            "/api/mock/seed",
            {
                "device": "fresh_air_plant",
                "point": "air_valve_1_setpoint",
                "value": 1,
                "extra": 1,
            },
        ),
        (
            "POST",
            "/api/mock/fault",
            {"device": "fresh_air_plant", "mode": "offline", "extra": 1},
        ),
        ("POST", "/api/settings/providers/fake/probe", {"draft": {}, "extra": 1}),
        ("PUT", "/api/settings/default", {"name": "fake", "extra": 1}),
        ("POST", "/api/schedules/x/approve", {"approved_by": "a", "extra": 1}),
    ],
)
def test_request_models_reject_unknown_fields(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, payload: dict[str, Any]
) -> None:
    client, _ = _client(monkeypatch)
    response = client.request(method, path, json=payload)
    assert response.status_code == 422, (path, response.text)


def test_request_models_bound_string_lengths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _client(monkeypatch)
    assert client.post("/api/confirm", json={"token": "t" * 513}).status_code == 422
    assert (
        client.post(
            "/api/mock/seed",
            json={"device": "d" * 129, "point": "p", "value": 1},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/mock/seed",
            json={"device": "d", "point": "p" * 129, "value": 1},
        ).status_code
        == 422
    )
    assert (
        client.put("/api/settings/default", json={"name": "n" * 129}).status_code
        == 422
    )
    assert (
        client.put(
            "/api/settings/providers/fake",
            json={"base_url": "https://x.invalid/" + "a" * 2048},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/settings/providers/fake/probe",
            json={"draft": {"extra_headers": {"A": "v" * 8193}}},
        ).status_code
        == 422
    )


# --------------------------------------------------------------------------- #
# 掩码 extra_headers 合并语义：缺省保留、*** 不落盘、null 删除
# --------------------------------------------------------------------------- #


def test_provider_headers_patch_merges_and_deletes_instead_of_replacing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FAKE_KEY", raising=False)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    cfg = _cfg_dir(tmp_path)
    save_provider(
        cfg,
        "fake",
        {"extra_headers": {"Authorization": "Bearer stored-secret", "X-Other": "keep"}},
    )
    runtime = _runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))

    with TestClient(app) as client:
        # 只改非敏感头、省略已存敏感头：敏感头保留而不是被整段替换掉。
        put = client.put(
            "/api/settings/providers/fake",
            json={"extra_headers": {"X-Other": "changed"}},
        )
        assert put.status_code == 200, put.text
        headers = app.state.llm_config.providers["fake"].extra_headers
        assert headers == {"Authorization": "Bearer stored-secret", "X-Other": "changed"}
        assert put.json()["provider"]["extra_headers"]["Authorization"] == "***"

        # 旧客户端回传掩码占位：保留已存值，占位符绝不落盘。
        put = client.put(
            "/api/settings/providers/fake",
            json={"extra_headers": {"Authorization": "***", "X-New": "***"}},
        )
        assert put.status_code == 200, put.text
        headers = app.state.llm_config.providers["fake"].extra_headers
        assert headers == {"Authorization": "Bearer stored-secret", "X-Other": "changed"}
        assert "X-New" not in headers

        # 显式 null 才是删除（前端删除已掩码行时发送）。
        put = client.put(
            "/api/settings/providers/fake",
            json={"extra_headers": {"Authorization": None}},
        )
        assert put.status_code == 200, put.text
        headers = app.state.llm_config.providers["fake"].extra_headers
        assert headers == {"X-Other": "changed"}


def test_probe_draft_merges_masked_headers_with_stored_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FAKE_KEY", raising=False)
    cfg = _cfg_dir(tmp_path)
    save_provider(
        cfg,
        "fake",
        {"extra_headers": {"Authorization": "Bearer stored-secret", "X-Old": "old"}},
    )
    runtime = _runtime()
    runtime.config_dir = cfg
    app = create_app(runtime, load_llm_config(cfg))
    seen: list[dict[str, str]] = []

    class FakeLLM:
        async def complete(self, **kwargs: Any) -> LLMTurn:
            return LLMTurn(text="pong", stop_reason="end_turn", raw_content=[])

        async def aclose(self) -> None:
            return None

    def fake_build_one(spec: Any, **kwargs: Any) -> FakeLLM:
        seen.append(dict(spec.extra_headers))
        return FakeLLM()

    monkeypatch.setattr("switchboard.server.build_one", fake_build_one)

    with TestClient(app) as client:
        response = client.post(
            "/api/settings/providers/fake/probe",
            json={
                "draft": {
                    "extra_headers": {
                        "Authorization": "***",
                        "X-Old": None,
                        "X-New": "added",
                    }
                }
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        assert "Bearer stored-secret" not in response.text
        assert seen[-1] == {
            "Authorization": "Bearer stored-secret",
            "X-New": "added",
        }
