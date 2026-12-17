"""天气配置完善、自动任务规划与天气 HTTP/展示契约（全离线）。"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError
from support import StaticLLM, fake_llm_config, make_rig

from switchboard.cli import main as cli_main
from switchboard.config import build_runtime
from switchboard.devices.resolver import DeviceResolver, SignalConfig
from switchboard.errors import WeatherError
from switchboard.scheduling.models import ApprovalStatus, ScheduleKind
from switchboard.scheduling.planner import (
    AUTO_PLAN_SKILL,
    next_runs,
    plan_weather_auto_task,
)
from switchboard.scheduling.store import ScheduleStore
from switchboard.server import create_app
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.schedule import (
    PlanWeatherScheduleArgs,
    PlanWeatherScheduleSkill,
)
from switchboard.transport.mock import MockTransportFactory
from switchboard.weather.config import (
    MockWeatherValues,
    WeatherConfig,
    WeatherSnapshot,
    load_weather_config,
)
from switchboard.weather.service import (
    MockWeatherProvider,
    WeatherProvider,
    WeatherService,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SHANGHAI = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)  # 北京时间 08:00


def _config(**overrides: Any) -> WeatherConfig:
    base: dict[str, Any] = {
        "location_name": "测试地点",
        "target_signal": "temp_setpoint",
        "default_target_c": 22.0,
        "rules": [
            {"min_outdoor_c": 30.0, "target_c": 26.0},
            {"min_outdoor_c": 10.0, "target_c": 24.0},
        ],
        "provider": {"kind": "mock"},
    }
    base.update(overrides)
    return WeatherConfig.model_validate(base)


def _snapshot(**overrides: Any) -> WeatherSnapshot:
    base: dict[str, Any] = {
        "location_name": "测试地点",
        "temperature_c": 21.5,
        "feels_like_c": 20.0,
        "humidity_percent": 60.0,
        "today_max_c": 30.0,
        "today_min_c": 15.0,
        "weather_code": 1,
        "forecast_date": NOW.date(),
        "fetched_at": NOW,
        "source": "test",
    }
    base.update(overrides)
    return WeatherSnapshot.model_validate(base)


# --------------------------------------------------------------------------- #
# 天气配置
# --------------------------------------------------------------------------- #


def test_weather_config_has_display_and_auto_plan_defaults() -> None:
    config = _config()
    assert config.display.show is True
    assert config.display.refresh_s == 600.0
    assert config.auto_plan.enabled is False
    assert config.auto_plan.when == "0 8 * * *"
    assert config.auto_plan.name == "每日天气调温"


def test_shipped_weather_config_enables_display_and_auto_plan() -> None:
    config = load_weather_config(PROJECT_ROOT / "config" / "weather.yaml")
    assert config is not None
    assert config.display.show is True
    assert config.auto_plan.enabled is True
    assert config.auto_plan.when == "0 8 * * *"
    assert config.auto_plan.catch_up_grace_min == 30


@pytest.mark.parametrize(
    "overrides",
    [
        {"auto_plan": {"enabled": True, "when": "not a cron"}},
        {"auto_plan": {"enabled": True, "when": "0 8 * *"}},
        {"auto_plan": {"enabled": True, "when": "0 25 * * *"}},
        {"auto_plan": {"enabled": True, "name": "   "}},
        {"auto_plan": {"enabled": True, "catch_up_grace_min": -1}},
        {"auto_plan": {"enabled": True, "catch_up_grace_min": 1441}},
        {"auto_plan": {"enabled": True, "expires_days": 0}},
        {"auto_plan": {"enabled": True, "expires_days": 366}},
        {"display": {"refresh_s": 10}},
        {"display": {"refresh_s": 3601}},
        {"provider": {"kind": "mock", "mock": {"weather_code": -1}}},
        {"provider": {"kind": "mock", "mock": {"weather_code": 100}}},
    ],
)
def test_weather_config_rejects_invalid_display_and_auto_plan(
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        _config(**overrides)


def test_load_weather_config_wraps_invalid_auto_plan_cron(tmp_path: Path) -> None:
    path = tmp_path / "weather.yaml"
    path.write_text(
        """\
location_name: 测试地点
target_signal: temp_setpoint
default_target_c: 22
auto_plan:
  enabled: true
  when: "bad cron"
""",
        encoding="utf-8",
    )
    with pytest.raises(WeatherError, match="cron"):
        load_weather_config(path)


def test_mock_weather_values_accepts_valid_weather_code() -> None:
    assert MockWeatherValues(weather_code=0).weather_code == 0
    assert MockWeatherValues(weather_code=99).weather_code == 99


def test_weather_snapshot_public_dict_for_display() -> None:
    data = _snapshot(cached=True).public_dict()
    assert data == {
        "location": "测试地点",
        "temperature_c": 21.5,
        "feels_like_c": 20.0,
        "humidity_percent": 60.0,
        "today_max_c": 30.0,
        "today_min_c": 15.0,
        "condition": "多云",
        "weather_code": 1,
        "forecast_date": "2026-12-15",
        "fetched_at": NOW.isoformat(),
        "source": "test",
        "cached": True,
    }


# --------------------------------------------------------------------------- #
# 规划器
# --------------------------------------------------------------------------- #


def test_next_runs_returns_local_iso_times() -> None:
    runs = next_runs("0 8 * * *", "Asia/Shanghai", NOW, count=2)
    assert runs == [
        datetime(2026, 12, 16, 8, 0, tzinfo=SHANGHAI).isoformat(),
        datetime(2026, 12, 17, 8, 0, tzinfo=SHANGHAI).isoformat(),
    ]


def test_auto_plan_preview_create_idempotent_and_disabled(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    config = _config(
        auto_plan={
            "enabled": True,
            "name": "测试天气计划",
            "when": "0 8 * * *",
            "catch_up_grace_min": 15,
            "expires_days": 7,
        }
    )

    preview = plan_weather_auto_task(store, config, create=False, now=NOW)
    assert preview.enabled is True
    assert preview.created is False
    assert preview.task is None
    assert preview.next_runs[0] == datetime(2026, 12, 16, 8, 0, tzinfo=SHANGHAI).isoformat()
    assert store.list_tasks() == []

    created = plan_weather_auto_task(
        store, config, create=True, actor="tester", now=NOW
    )
    assert created.created is True and created.task is not None
    task = store.get_task(created.task.id)
    assert task is not None
    assert task.name == "测试天气计划"
    assert task.action_skill == AUTO_PLAN_SKILL
    assert task.action_args == {}
    assert task.schedule_kind is ScheduleKind.CRON
    assert task.cron == "0 8 * * *"
    assert task.timezone == "Asia/Shanghai"
    assert task.created_by == "tester"
    assert task.catch_up_grace_s == 900
    assert task.expires_at == NOW + timedelta(days=7)
    assert task.approval_status is ApprovalStatus.PENDING

    again = plan_weather_auto_task(store, config, create=True, now=NOW)
    assert again.created is False
    assert again.existing is not None and again.existing.id == task.id
    assert len(store.list_tasks()) == 1

    disabled = config.model_copy(
        update={"auto_plan": config.auto_plan.model_copy(update={"enabled": False})}
    )
    result = plan_weather_auto_task(store, disabled, create=True, now=NOW)
    assert result.enabled is False and result.created is False
    assert "auto_plan.enabled" in result.detail
    assert len(store.list_tasks()) == 1


def test_auto_plan_respects_cancelled_task(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    config = _config(
        auto_plan={"enabled": True, "name": "测试天气计划", "when": "0 8 * * *"}
    )
    created = plan_weather_auto_task(store, config, create=True, now=NOW)
    assert created.task is not None
    store.cancel_task(created.task.id, actor="tester", now=NOW)

    again = plan_weather_auto_task(store, config, create=True, now=NOW)
    assert again.created is False
    assert again.existing is not None
    assert again.existing.approval_status is ApprovalStatus.REVOKED
    assert "取消" in again.detail
    assert len(store.list_tasks()) == 1


# --------------------------------------------------------------------------- #
# Agent 工具
# --------------------------------------------------------------------------- #

TEMP_PROFILE = {
    "id": "board",
    "transport": {"kind": "mock", "initial": {"temp": 24.0}},
    "points": {
        "temp": {
            "kind": "holding_register",
            "address": 10,
            "dtype": "uint16",
            "scale": 0.1,
            "unit": "°C",
            "label": "送风温度设定",
            "writable": True,
            "min_value": 18,
            "max_value": 28,
            "min_interval": "100ms",
        }
    },
}

TEMP_SIGNALS = {
    "signals": {
        "temp_setpoint": {
            "device": "board",
            "point": "temp",
            "label": "送风温度设定",
        }
    }
}


async def _temp_rig() -> tuple[Any, Any, DeviceResolver]:
    gateway, registry, _ = make_rig(profile=TEMP_PROFILE)
    await registry.connect_all()
    resolver = DeviceResolver(SignalConfig.model_validate(TEMP_SIGNALS), registry)
    return gateway, registry, resolver


async def _skill_ctx(tmp_path: Path, *, weather_config: WeatherConfig | None = None):
    gateway, registry, resolver = await _temp_rig()
    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    config = weather_config or _config(
        auto_plan={"enabled": True, "name": "测试天气计划", "when": "0 8 * * *"}
    )
    weather = WeatherService(config, MockWeatherProvider(), now=lambda: NOW)
    ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        resolver,
        weather=weather,
        schedules=store,
        session_id="test",
    )
    return ctx, store


async def test_plan_weather_schedule_skill_preview_and_create(tmp_path: Path) -> None:
    ctx, store = await _skill_ctx(tmp_path)
    skill = PlanWeatherScheduleSkill()

    preview = await skill.run(PlanWeatherScheduleArgs(create=False), ctx)
    assert preview.ok
    assert preview.data["plan"]["created"] is False
    assert preview.data["weather"]["condition"] == "多云"
    assert preview.data["decision"]["target_c"] == 26.0
    assert "26℃" in preview.summary
    assert store.list_tasks() == []

    created = await skill.run(PlanWeatherScheduleArgs(create=True), ctx)
    assert created.ok
    assert created.data["plan"]["created"] is True
    assert "待人工批准" in created.summary
    task_id = created.data["plan"]["task"]["id"]
    task = store.get_task(task_id)
    assert task is not None and task.approval_status is ApprovalStatus.PENDING

    again = await skill.run(PlanWeatherScheduleArgs(create=True), ctx)
    assert again.ok
    assert again.data["plan"]["created"] is False
    assert again.data["plan"]["existing"]["id"] == task_id
    assert len(store.list_tasks()) == 1


async def test_plan_weather_schedule_skill_failures(tmp_path: Path) -> None:
    gateway, registry, resolver = await _temp_rig()
    base_ctx = SkillContext(gateway, gateway.shadow, registry, resolver)
    skill = PlanWeatherScheduleSkill()

    missing_weather = await skill.run(PlanWeatherScheduleArgs(), base_ctx)
    assert not missing_weather.ok and "未配置天气服务" in missing_weather.summary

    weather = WeatherService(_config(), MockWeatherProvider(), now=lambda: NOW)
    missing_store = SkillContext(
        gateway, gateway.shadow, registry, resolver, weather=weather
    )
    result = await skill.run(PlanWeatherScheduleArgs(), missing_store)
    assert not result.ok and "定时任务未启用" in result.summary

    store = ScheduleStore(tmp_path / "schedules.db", timezone="Asia/Shanghai")
    disabled_ctx = SkillContext(
        gateway,
        gateway.shadow,
        registry,
        resolver,
        weather=weather,
        schedules=store,
    )
    disabled = await skill.run(PlanWeatherScheduleArgs(), disabled_ctx)
    assert not disabled.ok and "auto_plan.enabled" in disabled.summary


# --------------------------------------------------------------------------- #
# HTTP 与启动自动规划
# --------------------------------------------------------------------------- #


def _copy_config(
    tmp_path: Path,
    *,
    scheduler: bool = True,
    auto_plan_weather: bool = False,
    auto_plan_enabled: bool = True,
    weather_kind: str = "mock",
) -> tuple[Path, Path]:
    target = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", target)
    weather_path = target / "weather.yaml"
    weather = yaml.safe_load(weather_path.read_text(encoding="utf-8"))
    weather["provider"]["kind"] = weather_kind
    weather["auto_plan"]["enabled"] = auto_plan_enabled
    weather_path.write_text(
        yaml.safe_dump(weather, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    db_path = tmp_path / "schedules.db"
    scheduler_yaml = (
        "scheduler:\n"
        "  enabled: true\n"
        f"  path: {json.dumps(db_path.as_posix())}\n"
        "  timezone: Asia/Shanghai\n"
        "  poll_interval_s: 60\n"
        "  approval_ttl_days: 30\n"
        f"  auto_plan_weather: {'true' if auto_plan_weather else 'false'}\n"
        if scheduler
        else "scheduler:\n  enabled: false\n"
    )
    (target / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\n"
        "audit:\n  enabled: false\n"
        "history:\n  enabled: false\n"
        + scheduler_yaml
        + "server:\n  bind: 127.0.0.1\n  port: 8080\n  token_env: SWITCHBOARD_TOKEN\n",
        encoding="utf-8",
    )
    return target, db_path


def test_api_weather_returns_snapshot_and_display_settings(tmp_path: Path) -> None:
    config_dir, _ = _copy_config(tmp_path)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        response = client.get("/api/weather")
        assert response.status_code == 200
        body = response.json()
    assert body["enabled"] is True
    assert body["available"] is True
    assert body["error"] is None
    assert body["display"] == {"show": True, "refresh_s": 600.0}
    weather = body["weather"]
    assert weather["location"] == "宁波市海曙区"
    assert weather["temperature_c"] == 28.0
    assert weather["condition"] == "多云"
    assert weather["today_max_c"] == 31.0
    assert weather["today_min_c"] == 24.0
    assert weather["source"] == "mock"
    assert weather["cached"] is False


class _FailingProvider(WeatherProvider):
    async def fetch(self, config: WeatherConfig, now: datetime) -> WeatherSnapshot:
        raise WeatherError("模拟上游失败")


def test_api_weather_upstream_failure_is_200_and_not_500(tmp_path: Path) -> None:
    config_dir, _ = _copy_config(tmp_path)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    assert runtime.weather is not None
    runtime.weather = WeatherService(
        runtime.weather.config, _FailingProvider(), now=lambda: NOW
    )
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        response = client.get("/api/weather")
        assert response.status_code == 200
        body = response.json()
    assert body["enabled"] is True
    assert body["available"] is False
    assert body["weather"] is None
    assert "模拟上游失败" in body["error"]


def test_api_weather_disabled_when_no_weather_config(tmp_path: Path) -> None:
    config_dir, _ = _copy_config(tmp_path)
    (config_dir / "weather.yaml").unlink()
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        body = client.get("/api/weather").json()
    assert body == {
        "enabled": False,
        "available": False,
        "weather": None,
        "error": None,
        "display": {"show": False, "refresh_s": 600.0},
    }


def test_api_schedules_plan_creates_pending_task_once(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    config_dir, _ = _copy_config(tmp_path)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        first = client.post("/api/schedules/plan")
        assert first.status_code == 200
        body = first.json()
        assert body["enabled"] is True
        assert body["created"] is True
        assert body["task"]["approval_status"] == "pending_approval"
        assert body["task"]["action_skill"] == AUTO_PLAN_SKILL
        assert body["next_runs"]

        second = client.post("/api/schedules/plan")
        assert second.status_code == 200
        again = second.json()
        assert again["created"] is False
        assert again["existing"]["id"] == body["task"]["id"]

        listed = client.get("/api/schedules").json()
        assert len(listed["tasks"]) == 1
        assert listed["tasks"][0]["approval_status"] == "pending_approval"
    events = [
        record.event
        for record in runtime.audit.recent(50)
        if record.kind == "event"
    ]
    assert events.count("schedule_planned") == 1


def test_api_schedules_plan_rejects_missing_subsystems(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())

    # 调度未启用 → 404
    config_dir, _ = _copy_config(tmp_path / "a", scheduler=False)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    with TestClient(create_app(runtime, fake_llm_config())) as client:
        assert client.post("/api/schedules/plan").status_code == 404

    # 未配置天气服务 → 409
    config_dir, _ = _copy_config(tmp_path / "b")
    (config_dir / "weather.yaml").unlink()
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    with TestClient(create_app(runtime, fake_llm_config())) as client:
        assert client.post("/api/schedules/plan").status_code == 409

    # auto_plan 关闭 → 409
    config_dir, _ = _copy_config(tmp_path / "c", auto_plan_enabled=False)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    with TestClient(create_app(runtime, fake_llm_config())) as client:
        response = client.post("/api/schedules/plan")
        assert response.status_code == 409
        assert "auto_plan.enabled" in response.json()["detail"]


def test_serve_startup_auto_plans_once_when_enabled(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    config_dir, _ = _copy_config(tmp_path, auto_plan_weather=True)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    app = create_app(runtime, fake_llm_config())
    with TestClient(app):
        store = runtime.scheduler_store
        assert store is not None
        tasks = store.list_tasks()
        assert len(tasks) == 1
        task = tasks[0]
        assert task.name == "每日天气调温"
        assert task.action_skill == AUTO_PLAN_SKILL
        assert task.approval_status is ApprovalStatus.PENDING
        assert task.created_by == "scheduler:auto-plan"
    assert any(
        record.kind == "event" and record.event == "schedule_planned"
        for record in runtime.audit.recent(50)
    )

    # 同一数据库再次启动不重复创建
    runtime2 = build_runtime(config_dir, factory=MockTransportFactory())
    app2 = create_app(runtime2, fake_llm_config())
    with TestClient(app2):
        assert len(runtime2.scheduler_store.list_tasks()) == 1  # type: ignore[union-attr]


def test_serve_startup_does_not_auto_plan_when_flag_disabled(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    config_dir, _ = _copy_config(tmp_path, auto_plan_weather=False)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    with TestClient(create_app(runtime, fake_llm_config())):
        assert runtime.scheduler_store is not None
        assert runtime.scheduler_store.list_tasks() == []


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def test_cli_schedule_plan_preview_create_and_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_dir, _ = _copy_config(tmp_path)
    config_arg = str(config_dir)

    assert cli_main(["schedule", "plan", "--preview", "--config", config_arg]) == 0
    out = capsys.readouterr().out
    assert "可创建" in out
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    assert runtime.scheduler_store is not None
    assert runtime.scheduler_store.list_tasks() == []

    assert cli_main(["schedule", "plan", "--config", config_arg]) == 0
    out = capsys.readouterr().out
    assert "待人工批准" in out
    assert "预计执行" in out
    tasks = runtime.scheduler_store.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].approval_status is ApprovalStatus.PENDING
    assert tasks[0].created_by == "cli:schedule-plan"

    assert cli_main(["schedule", "plan", "--json", "--config", config_arg]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["created"] is False
    assert payload["existing"]["id"] == tasks[0].id


def test_cli_schedule_plan_rejects_disabled_auto_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_dir, _ = _copy_config(tmp_path, auto_plan_enabled=False)
    assert cli_main(["schedule", "plan", "--config", str(config_dir)]) == 2
    assert "auto_plan.enabled" in capsys.readouterr().err
