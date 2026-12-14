"""模型设置界面后端：本地覆盖层、密钥边界与连通性探测。

重点验证四件事：
- `llm.local.yaml` 覆盖 `llm.yaml` 时是**字段级**合并，未覆盖的字段保留；
- 密钥环境变量优先、本地值兜底，且任何 API 响应都不回显明文；
- 保存走「写前校验 → 原子写 → 回读校验」，非法配置不落盘、基线文件不被改写；
- 探测失败是 200 + ok:false（预期结果），不是接口故障。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from switchboard.agent.llm import LLMTurn
from switchboard.config import build_runtime
from switchboard.errors import SettingsError
from switchboard.server import create_app
from switchboard.settings import (
    AuditSettings,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
    delete_provider,
    key_source,
    load_llm_config,
    resolve_api_key,
    save_default,
    save_provider,
)
from switchboard.transport.mock import MockTransportFactory

BASE_YAML = """\
default: echo
providers:
  echo:
    kind: echo
    model: echo
  fake:
    kind: openai_compat
    base_url: https://example.invalid/v1
    model: fake-model
    api_key_env: FAKE_KEY
    supports_tools: true
    supports_tool_choice: true
"""

LOCAL_FILE = "llm.local.yaml"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试不继承开发机上的真实密钥，否则「环境变量优先」用例会假绿。"""
    monkeypatch.delenv("FAKE_KEY", raising=False)


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    (tmp_path / "llm.yaml").write_text(BASE_YAML, encoding="utf-8")
    return tmp_path


# --------------------------------------------------------------------------- #
# 覆盖层合并
# --------------------------------------------------------------------------- #


def test_overlay_merges_fields_and_keeps_base(cfg: Path) -> None:
    config = save_provider(cfg, "fake", {"model": "fake-2"}, api_key="sk-local-1")

    spec = config.providers["fake"]
    assert spec.model == "fake-2"
    # 没覆盖的字段必须沿用基线，而不是被默认值抹掉
    assert spec.base_url == "https://example.invalid/v1"
    assert spec.supports_tools is True
    assert spec.api_key_env == "FAKE_KEY"
    assert config.api_keys["fake"] == "sk-local-1"


def test_file_key_used_when_no_keyring(cfg: Path) -> None:
    """降级路径：没有系统凭据库时，key 存在本地文件里并可用。"""
    save_provider(cfg, "fake", {}, api_key="sk-local-2")
    config = load_llm_config(cfg)

    assert key_source(config, "fake") == "file"
    assert resolve_api_key(config, "fake") == "sk-local-2"


def test_env_beats_local_key(cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    save_provider(cfg, "fake", {}, api_key="sk-local-3")
    monkeypatch.setenv("FAKE_KEY", "sk-env-1")
    config = load_llm_config(cfg)

    assert key_source(config, "fake") == "env"
    assert resolve_api_key(config, "fake") == "sk-env-1"


def test_empty_key_clears_local_secret(cfg: Path) -> None:
    save_provider(cfg, "fake", {}, api_key="sk-local-4")
    config = save_provider(cfg, "fake", {}, api_key="")

    assert "fake" not in config.api_keys
    assert key_source(config, "fake") == "none"


def test_echo_never_reports_a_key(cfg: Path) -> None:
    config = load_llm_config(cfg)

    assert resolve_api_key(config, "echo") is None
    assert key_source(config, "echo") == "none"


# --------------------------------------------------------------------------- #
# 落盘纪律
# --------------------------------------------------------------------------- #


def test_base_yaml_is_never_rewritten(cfg: Path) -> None:
    before = (cfg / "llm.yaml").read_text(encoding="utf-8")

    save_provider(cfg, "fake", {"model": "fake-9"}, api_key="sk-local-5")

    assert (cfg / "llm.yaml").read_text(encoding="utf-8") == before
    written = (cfg / LOCAL_FILE).read_text(encoding="utf-8")
    # 文件头必须把「别提交」和密钥优先级说清楚
    assert "请勿提交到版本库" in written
    assert "系统凭据库" in written


def test_unknown_patch_field_is_rejected(cfg: Path) -> None:
    # api_key 不走 patch 通道，混进来必须报错而不是被当成 provider 字段写下去
    with pytest.raises(SettingsError):
        save_provider(cfg, "fake", {"api_key": "sk-inline"})


def test_invalid_config_is_not_written(cfg: Path) -> None:
    with pytest.raises(SettingsError):
        save_provider(cfg, "fake", {"base_url": ""})
    assert not (cfg / LOCAL_FILE).exists()


def test_bad_provider_name_is_rejected(cfg: Path) -> None:
    with pytest.raises(SettingsError):
        save_provider(cfg, "bad name/with/slash", {"model": "x"})


def test_delete_base_provider_is_refused(cfg: Path) -> None:
    with pytest.raises(SettingsError):
        delete_provider(cfg, "fake")


def test_delete_local_only_provider_succeeds(cfg: Path) -> None:
    save_provider(
        cfg,
        "extra",
        {"kind": "openai_compat", "base_url": "https://x.invalid/v1", "model": "m"},
    )

    config = delete_provider(cfg, "extra")

    assert "extra" not in config.providers


def test_save_default_switches_and_validates(cfg: Path) -> None:
    assert save_default(cfg, "fake").default == "fake"
    with pytest.raises(SettingsError):
        save_default(cfg, "nope")


# --------------------------------------------------------------------------- #
# HTTP 接口
# --------------------------------------------------------------------------- #


def make_client(cfg: Path) -> TestClient:
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=ServerSettings(),
    )
    runtime = build_runtime("config", factory=MockTransportFactory(), settings=settings)
    # 设备表仍读真实 config/；模型设置只读写临时目录，绝不碰仓库里的 config/
    runtime.config_dir = cfg
    return TestClient(create_app(runtime, load_llm_config(cfg)))


@pytest.fixture
def client(cfg: Path) -> Iterator[TestClient]:
    with make_client(cfg) as test_client:
        yield test_client


def test_settings_never_returns_key(client: TestClient, cfg: Path) -> None:
    secret = "sk-very-secret-xyz"
    saved = client.put(
        "/api/settings/providers/fake", json={"api_key": secret, "model": "fake-2"}
    )
    assert saved.status_code == 200, saved.text

    response = client.get("/api/settings/providers")
    assert response.status_code == 200
    assert secret not in response.text
    # 密钥按约定落进本地文件（不进仓库），但接口响应里绝不能出现
    assert secret in (cfg / LOCAL_FILE).read_text(encoding="utf-8")

    item = next(p for p in response.json()["providers"] if p["name"] == "fake")
    assert item["key_set"] is True
    assert item["key_source"] == "file"  # 测试环境无凭据库 → 降级到本地文件
    assert item["model"] == "fake-2"
    assert item["removable"] is False  # 基线定义的 provider 不能从界面删


def test_settings_save_hot_applies_to_models(client: TestClient) -> None:
    assert client.put("/api/settings/providers/fake", json={"model": "fake-hot"}).status_code == 200

    models = {p["name"]: p for p in client.get("/api/models").json()["providers"]}
    assert models["fake"]["model"] == "fake-hot"


def test_settings_rejects_unknown_field(client: TestClient) -> None:
    assert client.put("/api/settings/providers/fake", json={"bogus": 1}).status_code == 422


def test_settings_delete_base_is_400(client: TestClient) -> None:
    assert client.delete("/api/settings/providers/fake").status_code == 400


def test_settings_default_endpoint(client: TestClient) -> None:
    assert client.put("/api/settings/default", json={"name": "fake"}).json()["default"] == "fake"
    assert client.put("/api/settings/default", json={"name": "nope"}).status_code == 400


def test_settings_new_provider_requires_model(client: TestClient) -> None:
    response = client.put("/api/settings/providers/fresh", json={"base_url": "https://x.invalid/v1"})
    assert response.status_code == 400


def test_settings_create_then_delete_local_provider(client: TestClient) -> None:
    created = client.put(
        "/api/settings/providers/fresh",
        json={"kind": "openai_compat", "base_url": "https://fresh.invalid/v1", "model": "m"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["provider"]["removable"] is True

    assert client.delete("/api/settings/providers/fresh").status_code == 200
    names = [p["name"] for p in client.get("/api/settings/providers").json()["providers"]]
    assert "fresh" not in names


# --------------------------------------------------------------------------- #
# 探测
# --------------------------------------------------------------------------- #


def test_saving_settings_drops_existing_sessions(client: TestClient) -> None:
    """模型客户端是构造时固化的快照（含 key），配置一变旧会话必须丢弃。

    否则界面上刚保存的新 key 对已开的会话无效，现象是「保存没生效」。
    """
    first = client.post("/api/chat", json={"message": "hi", "provider": "echo"})
    assert first.status_code == 200, first.text
    session_id = first.json()["session_id"]
    assert client.get("/api/health").json()["sessions"] == 1

    assert client.put("/api/settings/providers/fake", json={"model": "fake-new"}).status_code == 200

    assert client.get("/api/health").json()["sessions"] == 0

    # 拿旧 id 再发：后端按「没有这个会话」新建，不会复用旧客户端
    again = client.post(
        "/api/chat",
        json={"message": "hi again", "provider": "echo", "session_id": session_id},
    )
    assert again.status_code == 200
    assert again.json()["session_id"] != session_id


def test_probe_echo_is_ok(client: TestClient) -> None:
    response = client.post("/api/settings/providers/echo/probe", json={})

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is True
    assert body["kind"] == "echo"
    assert body["tools_sent"] is False


def test_probe_without_key_reports_error_not_500(client: TestClient) -> None:
    response = client.post("/api/settings/providers/fake/probe", json={})

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is False
    assert "FAKE_KEY" in body["error"]


def test_probe_sends_tools_and_closes_client(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    class FakeLLM:
        async def complete(
            self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
        ) -> LLMTurn:
            captured["tools"] = tools
            captured["system"] = system
            return LLMTurn(text="pong", stop_reason="end_turn", raw_content=[])

        async def aclose(self) -> None:
            captured["closed"] = True

    monkeypatch.setattr("switchboard.server.build_one", lambda *a, **k: FakeLLM())

    response = client.post(
        "/api/settings/providers/fake/probe", json={"draft": {"api_key": "sk-draft"}}
    )

    body = response.json()
    assert body["ok"] is True
    assert body["tools_sent"] is True
    assert body["reply"] == "pong"
    assert body["latency_ms"] >= 0
    assert [tool["name"] for tool in captured["tools"]] == ["ping"]
    assert captured["closed"] is True


def test_probe_unknown_provider_is_404(client: TestClient) -> None:
    assert client.post("/api/settings/providers/nope/probe", json={}).status_code == 404
