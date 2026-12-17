"""低优先项回归：SSE 断连清理、CLI schedule 停止运行时、信号别名装载校验。

SSE：客户端断开或任务取消后订阅必须立即从广播器移除，不依赖 GC 或 15s 心跳。
CLI：`schedule` 所有退出路径都要 `await rt.stop()`；`audit` 不再保留死分支。
信号：同一绑定内重复别名、别名等于自身名在装载期拒绝。
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import suppress
from typing import Any

import pytest

from switchboard import cli
from switchboard import server as server_module
from switchboard.config import build_runtime
from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver, SignalBinding, SignalConfig
from switchboard.errors import SignalError
from switchboard.settings import (
    AuditSettings,
    LLMConfig,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
)
from switchboard.state.stream import ShadowBroadcaster
from switchboard.transport.mock import MockTransportFactory

_TOKEN_ENV = "SWITCHBOARD_LOW_FIX_TOKEN"


def _make_app(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ShadowBroadcaster]:
    instances: list[ShadowBroadcaster] = []

    class TrackingBroadcaster(ShadowBroadcaster):
        def __init__(self, shadow: Any, **kwargs: Any) -> None:
            super().__init__(shadow, **kwargs)
            instances.append(self)

    monkeypatch.setattr(server_module, "ShadowBroadcaster", TrackingBroadcaster)
    monkeypatch.delenv(_TOKEN_ENV, raising=False)
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=ServerSettings(bind="127.0.0.1", port=8080, token_env=_TOKEN_ENV),
    )
    runtime = build_runtime(
        "config", factory=MockTransportFactory(), settings=settings
    )
    app = server_module.create_app(runtime, LLMConfig())
    assert len(instances) == 1
    return app, instances[0]


async def _open_events(
    app: Any,
) -> tuple[
    asyncio.Task[None],
    asyncio.Event,
    list[bytes],
]:
    disconnect = asyncio.Event()
    body_parts: list[bytes] = []
    snapshot_sent = asyncio.Event()
    request_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            body_parts.append(message.get("body", b""))
            if b"event: snapshot" in b"".join(body_parts):
                snapshot_sent.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/events",
        "raw_path": b"/api/events",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"127.0.0.1:8080")],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8080),
    }
    task = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(snapshot_sent.wait(), timeout=2.0)
    return task, disconnect, body_parts


async def test_events_disconnect_unsubscribes_without_gc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, broadcaster = _make_app(monkeypatch)
    task, disconnect, body_parts = await _open_events(app)
    try:
        assert broadcaster.subscribers == 1
        assert b"event: hello" in b"".join(body_parts)
        assert b"event: snapshot" in b"".join(body_parts)

        disconnect.set()
        await asyncio.wait_for(task, timeout=2.0)
        assert broadcaster.subscribers == 0, "断连后订阅应立即注销，不能等 GC"
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        broadcaster.close()


async def test_events_task_cancel_unsubscribes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, broadcaster = _make_app(monkeypatch)
    task, _, _ = await _open_events(app)
    try:
        assert broadcaster.subscribers == 1
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        assert broadcaster.subscribers == 0, "取消流任务后订阅也应及时注销"
    finally:
        broadcaster.close()


class _FakeStore:
    timezone = "UTC"

    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error

    def list_tasks(self) -> list[Any]:
        if self._error is not None:
            raise self._error
        return []


class _FakeRuntime:
    def __init__(self, store: Any) -> None:
        self.scheduler_store = store
        self.stop_calls = 0

    async def stop(self) -> None:
        self.stop_calls += 1


@pytest.mark.parametrize(
    ("store", "expected_code"),
    [
        (_FakeStore(), 0),
        (None, 2),
    ],
    ids=["list-ok", "store-missing"],
)
def test_cli_schedule_stops_runtime_on_all_returns(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    store: Any,
    expected_code: int,
) -> None:
    fake = _FakeRuntime(store)
    monkeypatch.setattr(cli, "build_runtime", lambda *a, **k: fake)

    assert cli.main(["schedule", "list", "--config", "unused"]) == expected_code
    assert fake.stop_calls == 1
    capsys.readouterr()


def test_cli_schedule_stops_runtime_on_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _FakeRuntime(_FakeStore(error=sqlite3.OperationalError("locked")))
    monkeypatch.setattr(cli, "build_runtime", lambda *a, **k: fake)

    assert cli.main(["schedule", "list", "--config", "unused"]) == 1
    assert fake.stop_calls == 1
    assert "操作失败" in capsys.readouterr().err


def _registry() -> DeviceRegistry:
    profile = DeviceProfile.model_validate(
        {
            "id": "board",
            "transport": {"kind": "mock"},
            "points": {"r1": {"kind": "coil", "address": 0, "dtype": "bool"}},
        }
    )
    return DeviceRegistry.build({"board": profile}, MockTransportFactory())


@pytest.mark.parametrize(
    "aliases",
    [
        ["x", "x"],
        ["a"],
        ["a", "a"],
    ],
    ids=["duplicate-alias", "alias-equals-name", "both"],
)
def test_signal_config_rejects_duplicate_alias_in_same_binding(
    aliases: list[str],
) -> None:
    with pytest.raises(ValueError, match="信号名重复"):
        SignalConfig.model_validate(
            {
                "signals": {
                    "a": {"device": "board", "point": "r1", "aliases": aliases}
                }
            }
        )


def test_resolver_rejects_duplicate_alias_bypassing_signal_config_validation() -> None:
    binding = SignalBinding(device="board", point="r1", aliases=("x", "x"))
    config = SignalConfig.model_construct(signals={"a": binding})
    with pytest.raises(SignalError, match="信号名重复"):
        DeviceResolver(config, _registry())
