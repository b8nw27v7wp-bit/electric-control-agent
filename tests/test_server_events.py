"""`GET /api/events` 的 SSE 契约（只验证连接、首帧与快照；事件分发由
`tests/test_state_stream.py` 的广播器单测覆盖）。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from switchboard.config import build_runtime
from switchboard.server import create_app
from switchboard.settings import (
    AuditSettings,
    LLMConfig,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
)
from switchboard.transport.mock import MockTransportFactory


def make_runtime():
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
    )
    return build_runtime("config", factory=MockTransportFactory(), settings=settings)


def test_events_streams_hello_and_snapshot() -> None:
    app = create_app(make_runtime(), LLMConfig())

    with (
        TestClient(app) as client,
        client.stream("GET", "/api/events") as response,
    ):
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")

        lines: list[str] = []
        for line in response.iter_lines():
            if line:
                lines.append(line)
            if len(lines) >= 4:
                break

    assert lines[0] == "event: hello"
    assert json.loads(lines[1].removeprefix("data: ")) == {"ok": True}
    assert lines[2] == "event: snapshot"
    snapshot = json.loads(lines[3].removeprefix("data: "))
    assert isinstance(snapshot["readings"], list)
    assert snapshot["readings"], "启动预热后快照不应为空"
    first = snapshot["readings"][0]
    assert {"device_id", "point", "value", "quality", "read_at", "seconds_ago"} <= set(
        first
    )


def test_events_requires_token_when_configured(monkeypatch) -> None:
    monkeypatch.setenv("SWITCHBOARD_TEST_TOKEN", "expected-token")
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=ServerSettings(bind="127.0.0.1", port=8080, token_env="SWITCHBOARD_TEST_TOKEN"),
    )
    runtime = build_runtime(
        "config", factory=MockTransportFactory(), settings=settings
    )
    app = create_app(runtime, LLMConfig())

    with TestClient(app) as client:
        unauthorized = client.get("/api/events")
        assert unauthorized.status_code == 401

        # 无限流必须用 stream 上下文并主动关闭，不能用 client.get 读完。
        with client.stream(
            "GET",
            "/api/events",
            headers={"Authorization": "Bearer expected-token"},
        ) as authorized:
            assert authorized.status_code == 200
            assert authorized.headers["content-type"].startswith("text/event-stream")
