"""安全回归测试（HTTP 边界、鉴权、CSRF、密钥、SQL 控制台、路径与输入边界）。

与 `test_server.py` / `test_review_medium_server_skills.py` 的既有用例互补：
这里按**攻击面**组织（OWASP 式的检查项），每条都断言「被拒绝且没有副作用」。
全部走 ASGI 进程内请求，不联网、不碰真实凭据库、不写仓库目录。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from support import StaticLLM, fake_llm_config

from switchboard.config import Runtime, build_runtime
from switchboard.server import (
    MAX_CHAT_MESSAGE_CHARS,
    MAX_REQUEST_BODY_BYTES,
    MAX_SESSION_ID_CHARS,
    create_app,
)
from switchboard.settings import (
    AuditSettings,
    HistorySettings,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
    load_llm_config,
)
from switchboard.transport.mock import MockTransportFactory

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _runtime(
    *,
    history_dir: Path | None = None,
    config_dir: str | Path = "config",
):
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        history=HistorySettings(
            enabled=history_dir is not None,
            dir=str(history_dir or "unused-history"),
            sample_interval_s=60.0,
        ),
        server=ServerSettings(),
    )
    return build_runtime(config_dir, factory=MockTransportFactory(), settings=settings)


def _client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    history_dir: Path | None = None,
    config_dir: str | Path = "config",
) -> tuple[TestClient, Runtime]:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _runtime(history_dir=history_dir, config_dir=config_dir)
    app = create_app(runtime, fake_llm_config())
    return TestClient(app), runtime


def _temp_config(tmp_path: Path, llm_yaml: str | None = None) -> Path:
    target = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", target)
    (target / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\n"
        "audit:\n  enabled: false\n"
        "server:\n  bind: 127.0.0.1\n  port: 8080\n  token_env: SWITCHBOARD_TOKEN\n",
        encoding="utf-8",
    )
    if llm_yaml is not None:
        (target / "llm.yaml").write_text(llm_yaml, encoding="utf-8")
    return target


# --------------------------------------------------------------------------- #
# 1. 鉴权：配置 token 后所有 /api 路径一律 401，页面静态资源不受影响
# --------------------------------------------------------------------------- #

_AUTH_PROTECTED = [
    ("GET", "/api/health"),
    ("GET", "/api/state"),
    ("GET", "/api/devices"),
    ("GET", "/api/models"),
    ("GET", "/api/scenes"),
    ("GET", "/api/audit"),
    ("GET", "/api/schedules"),
    ("GET", "/api/history/sessions"),
    ("GET", "/api/mock/fresh_air_plant"),
    ("GET", "/api/events"),
    ("POST", "/api/chat"),
    ("POST", "/api/confirm"),
    ("POST", "/api/estop"),
    ("POST", "/api/resume"),
    ("POST", "/api/policy/reload"),
    ("POST", "/api/scenes/outpatient_day"),
    ("POST", "/api/mock/seed"),
    ("POST", "/api/mock/fault"),
    ("POST", "/api/history/sql"),
    ("POST", "/api/settings/providers/fake/probe"),
    ("PUT", "/api/settings/default"),
    ("DELETE", "/api/schedules/nope"),
    ("DELETE", "/api/history/sessions/nope"),
]


@pytest.mark.parametrize(("method", "path"), _AUTH_PROTECTED)
def test_every_api_route_requires_token_when_configured(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    monkeypatch.setenv("SWITCHBOARD_TOKEN", "s3cret-token")
    client, runtime = _client(monkeypatch)

    assert client.request(method, path).status_code == 401
    assert (
        client.request(method, path, headers={"authorization": "Bearer wrong"}).status_code
        == 401
    )
    # 401 必须发生在处理器之前：未授权的 /api/estop 不能顺手置位急停闩锁。
    assert runtime.gateway.halted is False


def test_bearer_token_matching_is_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    """前缀、后缀、缺前缀都不能通过；正确值通过。"""
    monkeypatch.setenv("SWITCHBOARD_TOKEN", "s3cret-token")
    client, _ = _client(monkeypatch)

    for value in (
        "s3cret-token",
        "Bearer",
        "Bearer ",
        "Bearer s3cret-token ",
        "Bearer  s3cret-token",
        "Bearer s3cret-toke",
        "Bearer s3cret-token-extra",
        "Tester s3cret-token",
    ):
        assert (
            client.get("/api/health", headers={"authorization": value}).status_code == 401
        ), value

    ok = client.get("/api/health", headers={"authorization": "Bearer s3cret-token"})
    assert ok.status_code == 200


def test_static_assets_stay_public_but_carry_no_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """页面壳子与静态资源无需 token；它们不含设备状态或密钥。"""
    monkeypatch.setenv("SWITCHBOARD_TOKEN", "s3cret-token")
    client, _ = _client(monkeypatch)

    page = client.get("/")
    assert page.status_code == 200
    assert '<div id="app"></div>' in page.text
    assert "s3cret-token" not in page.text


# --------------------------------------------------------------------------- #
# 2. CSRF / DNS rebinding：Origin、Sec-Fetch-Site、Host 的各种绕过写法
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "http://localhost:3000",
        "http://127.0.0.1:9999",
        "http://127.0.0.1.evil.example:8080",
        "http://evil.example/http://127.0.0.1:8080",
        "null",
        "file://",
        "javascript:alert(1)",
    ],
)
def test_cross_origin_state_change_is_rejected(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    client, runtime = _client(monkeypatch)

    response = client.post("/api/estop", headers={"origin": origin})

    assert response.status_code == 403, origin
    assert runtime.gateway.halted is False


def test_same_origin_with_explicit_port_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch)

    response = client.post(
        "/api/estop",
        headers={"origin": "http://127.0.0.1:8080", "sec-fetch-site": "same-origin"},
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "host",
    ["evil.example", "evil.example:8080", "127.0.0.1.evil.example", "localhost.evil.example"],
)
def test_untrusted_host_is_rejected_for_reads_too(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    """DNS rebinding 防护对只读接口同样生效，且先于处理器执行。"""
    client, _ = _client(monkeypatch)

    assert client.get("/api/state", headers={"host": host}).status_code == 400
    assert client.get("/api/devices", headers={"host": host}).status_code == 400


def test_localhost_with_port_or_uppercase_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch)

    assert client.get("/api/health", headers={"host": "LOCALHOST:8080"}).status_code == 200
    assert client.get("/api/health", headers={"host": "127.0.0.1:8080"}).status_code == 200


# --------------------------------------------------------------------------- #
# 3. 密钥与敏感信息：响应、错误文本、路径参数都不能回显或外带
# --------------------------------------------------------------------------- #


def test_env_api_keys_are_never_echoed_in_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "sk-sectest-0123456789abcdef"
    monkeypatch.setenv("FAKE_KEY", secret)
    client, _ = _client(monkeypatch)

    for path in (
        "/api/health",
        "/api/models",
        "/api/settings/providers",
        "/api/devices",
        "/api/state",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert secret not in response.text, path


def test_probe_refuses_foreign_origins_for_stored_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """草稿改 base_url 但沿用已存密钥：不同源（含换协议/换端口/子域前缀）一律拒绝。"""
    secret = "sk-sectest-probe-0123456789"
    monkeypatch.setenv("FAKE_KEY", secret)
    yaml_text = (
        "default: fake\n"
        "providers:\n"
        "  fake:\n"
        "    kind: openai_compat\n"
        "    base_url: https://api.example.invalid/v1\n"
        "    model: fake-model\n"
        "    api_key_env: FAKE_KEY\n"
    )
    config_dir = _temp_config(tmp_path, llm_yaml=yaml_text)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _runtime(config_dir=config_dir)
    runtime.config_dir = config_dir
    app = create_app(runtime, load_llm_config(config_dir))

    with TestClient(app) as client:
        for bad in (
            "http://api.example.invalid/v1",
            "https://api.example.invalid:8443/v1",
            "https://evil.example/v1",
            "https://api.example.invalid.evil.example/v1",
            "https://evil.example/api.example.invalid/v1",
        ):
            response = client.post(
                "/api/settings/providers/fake/probe",
                json={"draft": {"base_url": bad}},
            )
            assert response.status_code == 200, bad
            body = response.json()
            assert body["ok"] is False, bad
            assert secret not in response.text, bad


def test_provider_name_with_traversal_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = _temp_config(tmp_path)
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _runtime(config_dir=config_dir)
    runtime.config_dir = config_dir
    app = create_app(runtime, load_llm_config(config_dir))

    with TestClient(app) as client:
        for name in ("..%2Fevil", "..%5Cevil", "evil.name", "evil%20name"):
            response = client.put(
                f"/api/settings/providers/{name}",
                json={"model": "m", "base_url": "https://x.invalid/v1"},
            )
            assert response.status_code in (400, 404, 422), name
        # 本地覆盖文件没有被写出非法条目
        local = config_dir / "llm.local.yaml"
        if local.is_file():
            assert "evil" not in local.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 4. 输入边界与错误回显
# --------------------------------------------------------------------------- #


def test_chat_message_size_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch)

    assert client.post("/api/chat", json={"message": ""}).status_code == 422
    assert (
        client.post(
            "/api/chat", json={"message": "x" * (MAX_CHAT_MESSAGE_CHARS + 1)}
        ).status_code
        == 422
    )
    ok = client.post("/api/chat", json={"message": "x" * MAX_CHAT_MESSAGE_CHARS})
    assert ok.status_code == 200
    # session_id / provider / model 同样有上限，超长直接 422。
    assert (
        client.post(
            "/api/chat",
            json={"message": "hi", "session_id": "x" * (MAX_SESSION_ID_CHARS + 1)},
        ).status_code
        == 422
    )
    assert (
        client.post("/api/chat", json={"message": "hi", "provider": "p" * 129}).status_code
        == 422
    )
    assert (
        client.post("/api/chat", json={"message": "hi", "model": "m" * 129}).status_code
        == 422
    )


def test_request_models_reject_unknown_fields_and_wrong_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _client(monkeypatch)

    bad_requests = [
        ("POST", "/api/chat", {"message": "hi", "unexpected": 1}),
        ("POST", "/api/chat", {"message": 123}),
        ("POST", "/api/history/sql", {"sql": "SELECT 1", "extra": True}),
        ("POST", "/api/mock/fault", {"device": "x", "mode": "rm -rf"}),
        ("POST", "/api/mock/fault", {"device": "x", "mode": "offline", "code": 999}),
    ]
    for method, path, payload in bad_requests:
        response = client.request(method, path, json=payload)
        assert response.status_code in (400, 404, 422), (path, payload)


def test_query_limits_are_clamped_or_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch)
    # 先产生多条审计记录，才能区分「clamp 到 1」与「返回全部 / 返回 0」。
    assert client.post("/api/estop").status_code == 200

    clamped_low = client.get("/api/audit?limit=-5").json()["records"]
    assert len(clamped_low) == 1, "负 limit 必须钳制到 1"
    clamped_high = client.get("/api/audit?limit=1000000").json()["records"]
    assert 1 < len(clamped_high) <= 500
    assert client.get("/api/audit?limit=abc").status_code == 422
    assert client.get("/api/history/telemetry?window_s=100000").status_code == 200
    assert client.get("/api/history/telemetry?window_s=abc").status_code == 422


def test_request_body_size_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    """1 MiB 请求体上限：Content-Length 快速拒绝与分块流式计数都要生效。"""
    client, runtime = _client(monkeypatch)
    too_big = b" " * (MAX_REQUEST_BODY_BYTES + 1)

    # 1) 诚实声明 Content-Length 的超大请求：在进入处理器前 413，无副作用。
    declared = client.post(
        "/api/estop", content=too_big, headers={"content-type": "application/json"}
    )
    assert declared.status_code == 413
    assert runtime.gateway.halted is False
    assert declared.headers.get("x-content-type-options") == "nosniff"

    # 2) 分块传输（无 Content-Length）由流式计数兜底：处理器读取 body 时被截断。
    def chunks():
        yield b'{"message":"'
        yield b"x" * (MAX_REQUEST_BODY_BYTES + 1)
        yield b'"}'

    streamed = client.post(
        "/api/chat", content=chunks(), headers={"content-type": "application/json"}
    )
    assert streamed.status_code == 413
    assert streamed.headers.get("x-content-type-options") == "nosniff"

    # 3) 正常请求不受影响。
    assert client.post("/api/chat", json={"message": "hi"}).status_code == 200


def test_internal_errors_do_not_leak_tracebacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    runtime = _runtime()
    app = create_app(runtime, fake_llm_config())

    def boom(*args, **kwargs):
        raise RuntimeError("internal detail /srv/secret/path")

    monkeypatch.setattr(runtime.shadow, "aged", boom)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/state")

    assert response.status_code == 500
    assert "internal detail" not in response.text
    assert "Traceback" not in response.text
    assert "/srv/secret/path" not in response.text
    # 500 响应由 ServerErrorMiddleware 在外层生成，也必须带安全头。
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert "default-src 'self'" in response.headers.get("content-security-policy", "")


def test_nonfinite_seed_value_is_rejected_without_changing_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _client(monkeypatch)

    def values() -> dict[str, dict[str, tuple[object, object]]]:
        body = client.get("/api/state").json()
        return {
            device["id"]: {
                point["name"]: (point["value"], point["quality"])
                for point in device["points"]
            }
            for device in body["devices"]
        }

    before = values()

    for raw in ("NaN", "Infinity", "-Infinity"):
        payload = (
            f'{{"device": "fresh_air_plant", "point": "air_valve_1_setpoint", '
            f'"value": {raw}}}'
        )
        response = client.post(
            "/api/mock/seed", content=payload, headers={"content-type": "application/json"}
        )
        assert response.status_code in (400, 422), raw

    assert values() == before
    assert client.get("/api/mock/fresh_air_plant").json()["writes"] == 0


# --------------------------------------------------------------------------- #
# 5. SQL 控制台：只允许操作历史库，写语句必须确认
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "sql",
    [
        "ATTACH DATABASE 'other.db' AS other",
        "DETACH DATABASE main",
        "SELECT load_extension('evil.dll')",
        "VACUUM INTO 'leak.db'",
        "SELECT 1; ATTACH DATABASE 'other.db' AS other",
        "PRAGMA writable_schema = 1",
        "SELECT 1; PRAGMA temp.writable_schema = 1",
    ],
)
def test_history_sql_blocks_file_and_extension_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sql: str
) -> None:
    client, _ = _client(monkeypatch, history_dir=tmp_path / "history")

    response = client.post("/api/history/sql", json={"sql": sql})

    assert response.status_code == 400, sql


def test_history_sql_write_needs_explicit_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _client(monkeypatch, history_dir=tmp_path / "history")

    blocked = client.post(
        "/api/history/sql",
        json={"sql": "CREATE TABLE sec_probe (x INTEGER)"},
    ).json()
    assert blocked["ok"] is False
    assert blocked["requires_confirmation"] is True

    done = client.post(
        "/api/history/sql",
        json={"sql": "CREATE TABLE sec_probe (x INTEGER)", "confirm_write": True},
    ).json()
    assert done["ok"] is True


# --------------------------------------------------------------------------- #
# 6. 路径遍历：静态资源与会话 id
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path",
    [
        "/static/..%2Fserver.py",
        "/static/%2e%2e%2fserver.py",
        "/static/assets/..%2F..%2Fserver.py",
        "/static/..%5Cserver.py",
        "/static/assets/..%5C..%5Cserver.py",
        "/static//etc/passwd",
    ],
)
def test_static_files_reject_path_traversal(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    client, _ = _client(monkeypatch)

    response = client.get(path)

    assert response.status_code in (400, 404), path
    assert "def create_app" not in response.text
    assert "root:" not in response.text


def test_history_session_id_traversal_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _client(monkeypatch, history_dir=tmp_path / "history")

    for sid in ("..%2F..%2Fetc%2Fpasswd", "..%5Cserver.py", "normal-but-missing"):
        assert client.get(f"/api/history/sessions/{sid}").status_code == 404, sid
        assert client.delete(f"/api/history/sessions/{sid}").status_code in (400, 404), sid


# --------------------------------------------------------------------------- #
# 7. 响应头加固
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", ["/", "/api/health", "/api/state"])
def test_security_headers_are_present(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    client, _ = _client(monkeypatch)

    response = client.get(path)

    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("x-frame-options") == "DENY"
    assert response.headers.get("referrer-policy") == "no-referrer"
    csp = response.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp


def test_security_headers_on_error_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWITCHBOARD_TOKEN", "s3cret-token")
    client, _ = _client(monkeypatch)

    response = client.get("/api/health")

    assert response.status_code == 401
    assert response.headers.get("x-content-type-options") == "nosniff"


# --------------------------------------------------------------------------- #
# 8. 自检的状态隔离：不写共享急停闩锁 / 调度库，可以重复执行
# --------------------------------------------------------------------------- #


def test_selftest_does_not_touch_shared_estop_or_schedule_state(tmp_path: Path) -> None:
    config_dir = _temp_config(tmp_path)
    runtime_path = config_dir / "runtime.yaml"
    runtime_cfg = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime_cfg["scheduler"] = {
        "enabled": True,
        "path": str(tmp_path / "schedules" / "schedules.db"),
        "timezone": "Asia/Shanghai",
    }
    runtime_cfg["audit"] = {
        "enabled": True,
        "path": str(tmp_path / "audit" / "audit.jsonl"),
    }
    runtime_cfg["history"] = {"enabled": True, "dir": str(tmp_path / "history")}
    runtime_path.write_text(
        yaml.safe_dump(runtime_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT_ROOT / "src"),
        "PYTHONIOENCODING": "utf-8",
    }

    def run_selftest() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "switchboard.cli", "selftest", "--config", str(config_dir)],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=60,
        )

    for _ in range(2):
        proc = run_selftest()
        assert proc.returncode == 0, proc.stdout + proc.stderr

    # 自检里的急停只作用于进程内状态：共享急停库、调度库与历史库都不应被创建/改动。
    assert not (tmp_path / "schedules" / "estop_state.db").exists()
    assert not (tmp_path / "schedules" / "schedules.db").exists()
    assert not (tmp_path / "history").exists()
    assert (tmp_path / "audit" / "audit.jsonl").is_file()
