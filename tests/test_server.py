"""HTTP 交互面（harness-plan M5.5）。

用真实 Runtime 装配（mock 传输层、审计关掉、pull 刷新），经 ASGI 直接打端点，
不依赖网络、不起 uvicorn。重点验证三件事：急停不经过模型、确认 token 只在 API 侧、
非本机监听没 token 就拒绝启动。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from switchboard.agent.llm import LLMTurn, ToolCall
from switchboard.agent.session import AgentSession
from switchboard.config import build_runtime
from switchboard.errors import SettingsError
from switchboard.server import (
    MAX_SESSIONS,
    SessionState,
    create_app,
    require_startable,
)
from switchboard.settings import (
    AuditSettings,
    LLMConfig,
    ProviderConfig,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
)
from switchboard.transport.mock import MockTransportFactory

ROOT = Path(__file__).resolve().parent.parent


def make_runtime(*, server: ServerSettings | None = None):
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=server or ServerSettings(),
    )
    return build_runtime("config", factory=MockTransportFactory(), settings=settings)


@pytest.fixture
def client():
    app = create_app(make_runtime(), LLMConfig())
    with TestClient(app) as test_client:
        yield test_client


# --------------------------------------------------------------------------- #
# 基础端点
# --------------------------------------------------------------------------- #


def test_health(client: TestClient) -> None:
    body = client.get("/api/health").json()

    assert body["ok"] is True
    assert body["audit_degraded"] is False


def test_state_lists_devices_with_quality(client: TestClient) -> None:
    body = client.get("/api/state").json()

    devices = {device["id"]: device for device in body["devices"]}
    assert "relay_board_1" in devices, "启动时应当连接并预热所有设备"

    point = devices["relay_board_1"]["points"][0]
    assert {"name", "label", "writable", "quality", "read_at", "seconds_ago"} <= set(point)
    assert point["quality"] in {"good", "stale", "error"}, "状态必须带 quality"
    assert devices["relay_board_1"]["mock"] is True


def test_chat_uses_session_and_echo_provider(client: TestClient) -> None:
    first = client.post("/api/chat", json={"message": "你好"}).json()

    assert first["reply"].startswith("[echo]")
    assert first["provider"] == "echo"
    session_id = first["session_id"]

    second = client.post("/api/chat", json={"message": "再问一次", "session_id": session_id}).json()

    assert second["session_id"] == session_id
    assert second["reset"] is False


def test_scene_endpoint_runs_deterministically(client: TestClient) -> None:
    body = client.post("/api/scenes/home").json()

    assert body["ok"] is True
    assert len(body["receipts"]) == 3
    assert {receipt["status"] for receipt in body["receipts"]} == {"applied"}


def test_models_marks_echo_as_keyless(client: TestClient) -> None:
    """echo 不读密钥；接口不能显示成需要 OPENAI_API_KEY。"""
    providers = {item["name"]: item for item in client.get("/api/models").json()["providers"]}

    assert providers["echo"]["key_env"] is None
    assert providers["echo"]["key_set"] is True


# --------------------------------------------------------------------------- #
# 只读点表（R6）
# --------------------------------------------------------------------------- #


def test_devices_endpoint_exposes_address_level_config(client: TestClient) -> None:
    devices = {item["id"]: item for item in client.get("/api/devices").json()["devices"]}

    meter = devices["energy_meter"]
    assert meter["word_order"] == "big"
    assert meter["exclusive_write"] is True
    assert meter["transport_kind"] == "mock"
    assert meter["mock"] is True

    power = next(point for point in meter["points"] if point["name"] == "power_total")
    assert power["address"] == 100
    assert power["dtype"] == "float32"
    assert power["kind"] == "holding_register"
    assert power["writable"] is False
    assert power["register_count"] == 2
    assert {
        "scale",
        "offset",
        "min",
        "max",
        "stale_after_s",
        "min_interval_s",
        "emergency_stop",
        "emergency_value",
    } <= set(power)

    relay = devices["relay_board_1"]
    dim = next(point for point in relay["points"] if point["name"] == "dim_1")
    assert dim["address"] == 10
    assert dim["min"] == 0 and dim["max"] == 100
    assert dim["min_interval_s"] == pytest.approx(0.2)
    assert dim["writable"] is True


def test_web_page_has_readonly_point_table() -> None:
    web = ROOT / "src" / "switchboard" / "web"
    script = (web / "app.js").read_text(encoding="utf-8")

    assert "/api/devices" in script
    assert "点表（只读）" in script


# --------------------------------------------------------------------------- #
# HTTP 错误码（R5）
# --------------------------------------------------------------------------- #


def test_unknown_provider_is_400(client: TestClient) -> None:
    response = client.post("/api/chat", json={"message": "你好", "provider": "nope"})

    assert response.status_code == 400
    assert "nope" in response.json()["detail"]


def test_failed_provider_switch_keeps_existing_session(client: TestClient) -> None:
    """切换 provider 失败不能先毁掉旧会话：对话历史必须留在原 session_id 下。"""
    first = client.post("/api/chat", json={"message": "你好"}).json()
    session_id = first["session_id"]

    bad = client.post(
        "/api/chat",
        json={"message": "换模型", "session_id": session_id, "provider": "nope"},
    )
    assert bad.status_code == 400

    again = client.post("/api/chat", json={"message": "继续", "session_id": session_id}).json()
    assert again["session_id"] == session_id, "失败的切换不应重建会话"
    assert again["reset"] is False


def test_provider_without_key_is_502(monkeypatch) -> None:
    monkeypatch.delenv("SB_TEST_MISSING_KEY", raising=False)
    config = LLMConfig(
        default="nokey",
        providers={
            "nokey": ProviderConfig(
                kind="openai_compat",
                base_url="https://example.invalid/v1",
                model="any-model",
                api_key_env="SB_TEST_MISSING_KEY",
            )
        },
    )
    app = create_app(make_runtime(), config)

    with TestClient(app) as test_client:
        response = test_client.post("/api/chat", json={"message": "你好"})

    assert response.status_code == 502
    assert "nokey" in response.json()["detail"]


# --------------------------------------------------------------------------- #
# 急停
# --------------------------------------------------------------------------- #


def test_estop_works_without_any_model(client: TestClient) -> None:
    before = len(client.get("/api/audit").json()["records"])

    body = client.post("/api/estop").json()

    assert body["count"] > 0
    assert all(receipt["verified"] for receipt in body["receipts"])
    finals = {receipt["point"]: receipt["final"] for receipt in body["receipts"]}
    assert all(finals[point] is False for point in finals if point.startswith("relay_")), (
        "开关位点在急停后必须断开"
    )
    assert finals["dim_1"] == 0, "可写模拟量在急停后回到安全值"

    records = client.get("/api/audit").json()["records"]
    assert len(records) > before
    assert any(record["emergency"] for record in records), "急停必须留审计"


# --------------------------------------------------------------------------- #
# 确认通道
# --------------------------------------------------------------------------- #


def test_unknown_confirm_token_is_404(client: TestClient) -> None:
    response = client.post("/api/confirm", json={"token": "not-a-token"})

    assert response.status_code == 404


def make_confirm_runtime(tmp_path: Path):
    """低阈值策略：任何写操作都先落成待确认。"""
    target = tmp_path / "config"
    shutil.copytree(ROOT / "config", target)
    policy_path = target / "policy.yaml"
    policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    policy["confirm_threshold"] = "low"
    policy_path.write_text(
        yaml.safe_dump(policy, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=ServerSettings(),
    )
    return build_runtime(target, factory=MockTransportFactory(), settings=settings)


class _ScriptedLLM:
    def __init__(self, turns: list[LLMTurn]) -> None:
        self._turns = list(turns)

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMTurn:
        return self._turns.pop(0)


def test_confirm_endpoint_applies_pending_and_rejects_replay(tmp_path) -> None:
    runtime = make_confirm_runtime(tmp_path)
    app = create_app(runtime, LLMConfig())

    with TestClient(app) as client:
        llm = _ScriptedLLM(
            [
                LLMTurn(
                    tool_calls=[
                        ToolCall(
                            id="t1",
                            name="set_switch",
                            arguments={"target": "living_light", "on": True},
                        )
                    ]
                ),
                LLMTurn(text="已提交，等待确认。"),
            ]
        )
        session = AgentSession(
            llm=llm,
            skills=runtime.skills,
            registry=runtime.registry,
            resolver=runtime.resolver,
            gateway=runtime.gateway,
            shadow=runtime.shadow,
            scenes=runtime.scenes,
            session_id="confirm-test",
        )
        app.state.sessions[session.session_id] = SessionState(
            session=session, provider="echo", model="echo"
        )

        chat = client.post(
            "/api/chat", json={"message": "开客厅灯", "session_id": "confirm-test"}
        ).json()

        assert chat["reply"] == "已提交，等待确认。"
        assert len(chat["pending"]) == 1
        token = chat["pending"][0]["token"]

        first = client.post("/api/confirm", json={"token": token})
        assert first.status_code == 200
        assert first.json()["receipt"]["status"] == "applied"

        replay = client.post("/api/confirm", json={"token": token})
        assert replay.status_code == 404, "同一 token 不能重放"


# --------------------------------------------------------------------------- #
# 虚拟设备控制
# --------------------------------------------------------------------------- #


def test_mock_fault_injection_roundtrip(client: TestClient) -> None:
    set_body = client.post(
        "/api/mock/fault",
        json={"device": "relay_board_1", "mode": "fail_next_write", "enabled": True},
    ).json()
    state_body = client.get("/api/mock/relay_board_1").json()

    assert set_body["fail_next_write"] is True
    assert state_body["fail_next_write"] is True

    client.post(
        "/api/mock/fault",
        json={"device": "relay_board_1", "mode": "fail_next_write", "enabled": False},
    )
    assert client.get("/api/mock/relay_board_1").json()["fail_next_write"] is False


def test_mock_seed_updates_shadow_state(client: TestClient) -> None:
    body = client.post(
        "/api/mock/seed",
        json={"device": "relay_board_1", "point": "relay_1", "value": True},
    ).json()

    assert body["reading"]["value"] is True
    assert body["reading"]["quality"] == "good"


def make_little_endian_runtime(tmp_path):
    devices = tmp_path / "devices"
    devices.mkdir()
    (devices / "little.yaml").write_text(
        """
id: little
transport:
  kind: mock
  initial:
    power: 3.2
word_order: little
points:
  power: {kind: holding_register, address: 0, dtype: float32, unit: kW}
""",
        encoding="utf-8",
    )
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=ServerSettings(),
    )
    return build_runtime(tmp_path, factory=MockTransportFactory(), settings=settings)


def test_mock_seed_respects_profile_word_order(tmp_path) -> None:
    """little 字序的档案经 Web 故障注入写值后，回读必须还是同一个工程值。"""
    app = create_app(make_little_endian_runtime(tmp_path), LLMConfig())
    with TestClient(app) as client:
        body = client.post(
            "/api/mock/seed",
            json={"device": "little", "point": "power", "value": 1.5},
        ).json()

    assert body["reading"]["value"] == pytest.approx(1.5, rel=1e-6)


# --------------------------------------------------------------------------- #
# 鉴权：非本机监听必须带 token
# --------------------------------------------------------------------------- #


def test_non_loopback_without_token_refuses_to_start() -> None:
    runtime = make_runtime(server=ServerSettings(bind="0.0.0.0", token_env="SB_TEST_TOKEN"))

    with pytest.raises(SettingsError):
        require_startable(runtime)

    # 只传 host 覆盖时同样要拦（CLI --host 0.0.0.0）
    with pytest.raises(SettingsError):
        require_startable(make_runtime(), host="192.168.1.10")


def test_non_loopback_requires_bearer_token(monkeypatch) -> None:
    monkeypatch.setenv("SB_TEST_TOKEN", "s3cret")
    runtime = make_runtime(server=ServerSettings(bind="0.0.0.0", token_env="SB_TEST_TOKEN"))
    app = create_app(runtime, LLMConfig())

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 401
        assert (
            client.get("/api/health", headers={"authorization": "Bearer wrong"}).status_code == 401
        )
        assert (
            client.get("/api/health", headers={"authorization": "Bearer s3cret"}).status_code == 200
        )


def test_host_override_uses_effective_bind_for_auth(monkeypatch) -> None:
    """CLI `--host 0.0.0.0` 覆盖配置时，鉴权必须按**实际**监听地址判定。

    配置仍写 127.0.0.1 时，若按配置判断就会把服务暴露到 0.0.0.0 却完全不鉴权。
    """
    monkeypatch.setenv("SWITCHBOARD_TOKEN", "s3cret")
    app = create_app(make_runtime(), LLMConfig(), bind="0.0.0.0")

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 401
        assert (
            client.get("/api/health", headers={"authorization": "Bearer s3cret"}).status_code == 200
        )


def test_host_override_without_token_refuses_to_start(monkeypatch) -> None:
    monkeypatch.delenv("SWITCHBOARD_TOKEN", raising=False)
    app = create_app(make_runtime(), LLMConfig(), bind="0.0.0.0")

    with pytest.raises(RuntimeError), TestClient(app):
        pass


# --------------------------------------------------------------------------- #
# 会话生命周期与页面鉴权
# --------------------------------------------------------------------------- #


def test_sessions_are_capped() -> None:
    """不带 session_id 的请求每次都建新会话；超过上限要淘汰旧会话。"""
    app = create_app(make_runtime(), LLMConfig())

    with TestClient(app) as client:
        for _ in range(MAX_SESSIONS + 3):
            assert client.post("/api/chat", json={"message": "你好"}).status_code == 200

        assert len(app.state.sessions) <= MAX_SESSIONS


def test_web_ui_can_send_bearer_token() -> None:
    """非本机监听时页面必须能带 Authorization，否则整个 UI 都是 401。"""
    web = Path(__file__).resolve().parent.parent / "src" / "switchboard" / "web"

    html = (web / "index.html").read_text(encoding="utf-8")
    script = (web / "app.js").read_text(encoding="utf-8")

    assert 'id="token"' in html
    assert "Authorization" in script
    assert "Bearer" in script
