"""HTTP 交互面（harness-plan M5.5）。

用真实 Runtime 装配（mock 传输层、审计关掉、pull 刷新），经 ASGI 直接打端点，
不依赖网络、不起 uvicorn。重点验证三件事：急停不经过模型、确认 token 只在 API 侧、
非本机监听没 token 就拒绝启动。
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support import StaticLLM, fake_llm_config

from switchboard.config import build_runtime
from switchboard.errors import SettingsError
from switchboard.server import MAX_SESSIONS, create_app, require_startable
from switchboard.settings import (
    AuditSettings,
    LLMConfig,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
)
from switchboard.transport.mock import MockTransportFactory

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def make_runtime(
    *, server: ServerSettings | None = None, config_dir: str | Path = "config"
):
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=server or ServerSettings(),
    )
    return build_runtime(config_dir, factory=MockTransportFactory(), settings=settings)


def make_temp_config(tmp_path: Path) -> Path:
    """复制一份 `config/` 到临时目录，策略热更新用例不碰仓库里的文件。"""
    target = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", target)
    # 与 make_runtime 的显式 settings 一致：不轮询、不落审计，避免测试写盘。
    (target / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\n"
        "audit:\n  enabled: false\n"
        "server:\n  bind: 127.0.0.1\n  port: 8080\n  token_env: SWITCHBOARD_TOKEN\n",
        encoding="utf-8",
    )
    return target


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    # 对话一律用假模型：测试不联网，也不依赖开发机上的真实密钥
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app = create_app(make_runtime(), fake_llm_config())
    with TestClient(app) as test_client:
        yield test_client


# --------------------------------------------------------------------------- #
# 基础端点
# --------------------------------------------------------------------------- #


def test_health(client: TestClient) -> None:
    body = client.get("/api/health").json()

    assert body["ok"] is True
    assert body["audit_degraded"] is False


def test_vite_index_and_assets_are_served(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert '<div id="app"></div>' in response.text
    assets = re.findall(r'(?:src|href)="(/static/assets/[^"]+)"', response.text)
    assert len(assets) == 2, "Vite 入口应引用一份 JS 和一份 CSS"
    for path in assets:
        asset = client.get(path)
        assert asset.status_code == 200, path
        assert asset.content, path


def test_state_lists_devices_with_quality(client: TestClient) -> None:
    body = client.get("/api/state").json()

    devices = {device["id"]: device for device in body["devices"]}
    assert "fresh_air_plant" in devices, "启动时应当连接并预热所有设备"

    point = devices["fresh_air_plant"]["points"][0]
    assert {"name", "label", "writable", "quality", "read_at", "seconds_ago"} <= set(point)
    assert point["quality"] in {"good", "stale", "error"}, "状态必须带 quality"
    assert devices["fresh_air_plant"]["mock"] is True


def test_chat_uses_session_and_provider(client: TestClient) -> None:
    first = client.post("/api/chat", json={"message": "你好"}).json()

    assert first["reply"] == "（测试）已收到。"
    assert first["provider"] == "fake"
    session_id = first["session_id"]

    second = client.post(
        "/api/chat", json={"message": "再问一次", "session_id": session_id}
    ).json()

    assert second["session_id"] == session_id
    assert second["reset"] is False


def test_scene_endpoint_runs_deterministically(client: TestClient) -> None:
    body = client.post("/api/scenes/outpatient_day").json()

    assert body["ok"] is True
    assert len(body["receipts"]) == 8
    assert {receipt["status"] for receipt in body["receipts"]} == {"applied"}


def test_models_reports_key_state_without_plaintext(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型列表只报「键名 + 是否已设置」，既不回显明文，也不再有免密钥通道。"""
    monkeypatch.delenv("FAKE_KEY", raising=False)

    body = client.get("/api/models").json()
    providers = {item["name"]: item for item in body["providers"]}

    assert body["default"] == "fake"
    assert providers["fake"]["key_env"] == "FAKE_KEY"
    assert providers["fake"]["key_set"] is False
    assert "echo" not in providers


# --------------------------------------------------------------------------- #
# 点表与策略热更新（R6 / C1）
# --------------------------------------------------------------------------- #


def _state_values(body: dict) -> dict[str, dict[str, object]]:
    """只取读数本身：`seconds_ago` 每次请求都会变，不能拿来比对。"""
    return {
        device["id"]: {point["name"]: point["value"] for point in device["points"]}
        for device in body["devices"]
    }


def test_devices_lists_profile_and_point_table(client: TestClient) -> None:
    before = client.get("/api/state").json()

    body = client.get("/api/devices").json()

    devices = {device["id"]: device for device in body["devices"]}
    plant = devices["fresh_air_plant"]
    assert plant["word_order"] == "big"
    assert plant["exclusive_write"] is True
    assert plant["mock"] is True

    points = {point["name"]: point for point in plant["points"]}
    fan = points["fresh_air_unit_1_enable"]
    assert fan["address"] == 0
    assert fan["dtype"] == "bool"
    assert fan["kind"] == "coil"
    assert fan["min_interval_s"] == 1.0
    assert fan["writable"] is True
    assert fan["register_count"] == 1
    assert fan["emergency_stop"] is True
    assert fan["emergency_value"] is None
    valve = points["air_valve_1_setpoint"]
    assert valve["min"] == 0
    assert valve["max"] == 100
    assert valve["unit"] == "%"

    after = client.get("/api/state").json()
    assert _state_values(after) == _state_values(before), "点表接口必须只读"


def test_policy_reload_applies_new_rule(tmp_path: Path) -> None:
    config_dir = make_temp_config(tmp_path)
    runtime = make_runtime(config_dir=config_dir)
    app = create_app(runtime, LLMConfig())

    with TestClient(app) as client:
        policy_path = config_dir / "policy.yaml"
        policy_path.write_text(
            policy_path.read_text(encoding="utf-8")
            + """
  - id: R-test
    type: range
    device: heat_exchanger_plant
    points: [hx_1_valve_setpoint]
    min: 0
    max: 50
""",
            encoding="utf-8",
        )

        response = client.post("/api/policy/reload")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert "R-test" in body["rule_ids"]
    assert "R-test" in runtime.policy_summary()["rule_ids"]
    assert any(rule.id == "R-test" for rule in runtime.policy.config.rules)


def test_policy_reload_rejects_bad_config(tmp_path: Path) -> None:
    config_dir = make_temp_config(tmp_path)
    runtime = make_runtime(config_dir=config_dir)
    app = create_app(runtime, LLMConfig())

    with TestClient(app) as client:
        before = runtime.policy_summary()["rule_ids"]
        (config_dir / "policy.yaml").write_text("rules: [", encoding="utf-8")

        response = client.post("/api/policy/reload")

    assert response.status_code == 400
    assert runtime.policy_summary()["rule_ids"] == before, "失败时旧策略必须保持不变"


def test_health_reports_policy_summary(client: TestClient) -> None:
    policy = client.get("/api/health").json()["policy"]

    assert policy["rules"] >= 1
    assert "confirm_threshold" in policy


# --------------------------------------------------------------------------- #
# 急停
# --------------------------------------------------------------------------- #


def test_estop_works_without_any_model(client: TestClient) -> None:
    before = len(client.get("/api/audit").json()["records"])

    body = client.post("/api/estop").json()

    assert body["count"] > 0
    assert all(receipt["verified"] for receipt in body["receipts"])
    assert body["count"] == 62, "8 个机房共 62 个急停覆盖输出"
    finals = {receipt["point"]: receipt["final"] for receipt in body["receipts"]}
    assert finals["fresh_air_unit_1_enable"] is False, "开关位点在急停后必须断开"
    assert finals["dhw_low_zone_pump_enable"] is False
    assert finals["air_valve_1_setpoint"] == 0, "可写模拟量在急停后回到安全值"

    records = client.get("/api/audit").json()["records"]
    assert len(records) > before
    assert any(record["emergency"] for record in records), "急停必须留审计"


# --------------------------------------------------------------------------- #
# 确认通道
# --------------------------------------------------------------------------- #


def test_unknown_confirm_token_is_404(client: TestClient) -> None:
    response = client.post("/api/confirm", json={"token": "not-a-token"})

    assert response.status_code == 404


# --------------------------------------------------------------------------- #
# 跨站 / Host 防护（P1-8）
# --------------------------------------------------------------------------- #


def test_cross_site_state_change_is_rejected(client: TestClient) -> None:
    assert (
        client.post("/api/estop", headers={"origin": "http://evil.example"}).status_code
        == 403
    )
    assert (
        client.post("/api/estop", headers={"sec-fetch-site": "cross-site"}).status_code
        == 403
    )
    assert client.post("/api/scenes/outpatient_day").status_code == 200, "同源 POST 不受影响"


def test_unknown_host_is_rejected(client: TestClient) -> None:
    """DNS rebinding：攻击者域名解析到 127.0.0.1，Host 头仍是攻击者域名。"""
    response = client.get("/api/health", headers={"host": "evil.example"})

    assert response.status_code == 400


def test_same_origin_estop_sets_latch(client: TestClient) -> None:
    body = client.post(
        "/api/estop", headers={"origin": "http://127.0.0.1:8080"}
    ).json()

    assert body["halted"] is True
    assert client.post("/api/resume").json()["halted"] is False


def test_token_is_enforced_on_loopback_when_configured(monkeypatch) -> None:
    """配了 token 就必须校验，不能因为绑定地址是回环而跳过（P1-8）。"""
    monkeypatch.setenv("SWITCHBOARD_TOKEN", "s3cret")
    app = create_app(make_runtime(), LLMConfig())

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 401
        assert (
            client.get(
                "/api/health", headers={"authorization": "Bearer s3cret"}
            ).status_code
            == 200
        )


# --------------------------------------------------------------------------- #
# 虚拟设备控制
# --------------------------------------------------------------------------- #


def test_mock_fault_injection_roundtrip(client: TestClient) -> None:
    set_body = client.post(
        "/api/mock/fault",
        json={"device": "fresh_air_plant", "mode": "fail_next_write", "enabled": True},
    ).json()
    state_body = client.get("/api/mock/fresh_air_plant").json()

    assert set_body["fail_next_write"] is True
    assert state_body["fail_next_write"] is True

    client.post(
        "/api/mock/fault",
        json={"device": "fresh_air_plant", "mode": "fail_next_write", "enabled": False},
    )
    assert client.get("/api/mock/fresh_air_plant").json()["fail_next_write"] is False


def test_mock_seed_updates_shadow_state(client: TestClient) -> None:
    body = client.post(
        "/api/mock/seed",
        json={"device": "fresh_air_plant", "point": "air_valve_1_setpoint", "value": 75},
    ).json()

    assert body["reading"]["value"] == 75
    assert body["reading"]["quality"] == "good"


def test_mock_seed_control_point_updates_feedback_in_state(client: TestClient) -> None:
    """设备调试预置启停/开度设定时，运行/实际开度反馈与影子状态同步更新。"""
    client.post(
        "/api/mock/seed",
        json={"device": "fresh_air_plant", "point": "fresh_air_unit_1_enable", "value": False},
    )
    client.post(
        "/api/mock/seed",
        json={"device": "heat_exchanger_plant", "point": "hx_1_valve_setpoint", "value": 35},
    )
    devices = {item["id"]: item for item in client.get("/api/state").json()["devices"]}
    fresh = {point["name"]: point["value"] for point in devices["fresh_air_plant"]["points"]}
    hx = {point["name"]: point["value"] for point in devices["heat_exchanger_plant"]["points"]}
    assert fresh["fresh_air_unit_1_enable"] is False
    assert fresh["fresh_air_unit_1_run"] is False
    assert hx["hx_1_valve_setpoint"] == 35
    assert hx["hx_1_valve_opening"] == 35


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
            client.get("/api/health", headers={"authorization": "Bearer wrong"}).status_code
            == 401
        )
        assert (
            client.get(
                "/api/health", headers={"authorization": "Bearer s3cret"}
            ).status_code
            == 200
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
            client.get(
                "/api/health", headers={"authorization": "Bearer s3cret"}
            ).status_code
            == 200
        )


def test_host_override_without_token_refuses_to_start(monkeypatch) -> None:
    monkeypatch.delenv("SWITCHBOARD_TOKEN", raising=False)
    app = create_app(make_runtime(), LLMConfig(), bind="0.0.0.0")

    with pytest.raises(RuntimeError), TestClient(app):
        pass


# --------------------------------------------------------------------------- #
# 会话生命周期与页面鉴权
# --------------------------------------------------------------------------- #


def test_sessions_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """不带 session_id 的请求每次都建新会话；超过上限要淘汰旧会话。"""
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app = create_app(make_runtime(), fake_llm_config())

    with TestClient(app) as client:
        for _ in range(MAX_SESSIONS + 3):
            assert client.post("/api/chat", json={"message": "你好"}).status_code == 200

        assert len(app.state.sessions) <= MAX_SESSIONS


def test_web_ui_can_send_bearer_token() -> None:
    """非本机监听时页面必须能带 Authorization。

    页面**不再提供** token 输入框（本机默认不需要），值改由 localStorage 的
    `switchboard.token` 提供：预置一次即可，`api.ts` 仍会把它放进 Bearer 头。
    """
    root = Path(__file__).resolve().parent.parent

    top_bar = (root / "frontend" / "src" / "components" / "TopBar.vue").read_text(
        encoding="utf-8"
    )
    api_client = (root / "frontend" / "src" / "api.ts").read_text(encoding="utf-8")
    store = (root / "frontend" / "src" / "composables" / "useSwitchboard.ts").read_text(
        encoding="utf-8"
    )

    assert 'id="token"' not in top_bar, "顶栏不应再有 token 输入框"
    assert "Authorization" in api_client
    assert "Bearer" in api_client
    assert "switchboard.token" in store, "token 仍要从 localStorage 读取"
