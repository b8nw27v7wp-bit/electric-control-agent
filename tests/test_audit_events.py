"""系统审计事件（策略热更新等）的模型、落盘与 Runtime 记录。

审计记录现在分两类：`kind="command"` 的写操作/判定，以及 `kind="event"`
的系统事件。事件必须是独立的一行 JSONL，带 `event`/`event_data`，
但旧文件（没有这些字段）仍要能按 command 记录读出来。
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from switchboard.config import build_runtime
from switchboard.errors import PolicyConfigError
from switchboard.models import ReceiptStatus
from switchboard.policy.audit import AuditLog, JsonlSink, read_jsonl
from switchboard.server import create_app
from switchboard.settings import (
    AuditSettings,
    LLMConfig,
    RuntimeSettings,
    StateRefreshSettings,
)
from switchboard.transport.mock import MockTransportFactory

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _settings() -> RuntimeSettings:
    return RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
    )


def _runtime(tmp_path: Path):
    config_dir = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", config_dir)
    (config_dir / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\naudit:\n  enabled: false\n",
        encoding="utf-8",
    )
    return build_runtime(
        config_dir, factory=MockTransportFactory(), settings=_settings()
    )


def _append_rule(runtime, rule: dict) -> None:
    path = Path(runtime.config_dir) / "policy.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["rules"].append(rule)
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
# 模型与 JSONL
# --------------------------------------------------------------------------- #


def test_event_record_round_trips_through_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"

    async def run() -> None:
        log = AuditLog(sink=JsonlSink(path))
        await log.start()
        assert log.record_event(
            "policy_reload",
            actor="test",
            detail="策略热更新：4 条规则",
            data={"rules": 4, "rule_ids": ["R-dim"]},
        )
        await log.stop()

    asyncio.run(run())

    records, problems = read_jsonl(path)
    assert problems == []
    assert len(records) == 1
    record = records[0]
    assert record.kind == "event"
    assert record.status is ReceiptStatus.EVENT
    assert record.event == "policy_reload"
    assert record.event_data == {"rules": 4, "rule_ids": ["R-dim"]}
    assert record.detail == "策略热更新：4 条规则"

    raw = json.loads(path.read_text(encoding="utf-8").strip())
    assert raw["kind"] == "event"
    assert raw["status"] == "event"
    assert raw["event"] == "policy_reload"


def test_old_command_record_without_new_fields_still_parses(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text(
        json.dumps(
            {
                "ts": "2026-12-14T10:00:00+00:00",
                "command_id": "cmd-1",
                "actor": "test",
                "device": "board",
                "point": "r1",
                "requested": True,
                "status": "applied",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    records, problems = read_jsonl(path)

    assert problems == []
    assert records[0].kind == "command"
    assert records[0].event == ""
    assert records[0].event_data == {}


# --------------------------------------------------------------------------- #
# Runtime 记录
# --------------------------------------------------------------------------- #


async def test_successful_reload_records_policy_reload_event(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    _append_rule(
        runtime,
        {
            "id": "R-audit",
            "type": "range",
            "device": "heat_exchanger_plant",
            "points": ["valve_opening_setpoint"],
            "min": 0,
            "max": 70,
        },
    )

    await runtime.reload_policy_async(actor="test:reload")

    record = list(runtime.audit)[-1]
    assert record.kind == "event"
    assert record.status is ReceiptStatus.EVENT
    assert record.event == "policy_reload"
    assert record.actor == "test:reload"
    assert "R-audit" in record.event_data["rule_ids"]
    assert record.event_data["rules"] == len(runtime.policy.config.rules)


async def test_failed_reload_records_failure_and_keeps_old_policy(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path)
    before = runtime.policy_summary()
    (Path(runtime.config_dir) / "policy.yaml").write_text("rules: [\n", encoding="utf-8")

    with pytest.raises(PolicyConfigError):
        await runtime.reload_policy_async(actor="test:reload")

    record = list(runtime.audit)[-1]
    assert record.kind == "event"
    assert record.event == "policy_reload_failed"
    assert record.actor == "test:reload"
    assert "无法读取" in record.detail or "策略非法" in record.detail
    assert runtime.policy_summary() == before


def test_audit_api_lists_reload_events(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    _append_rule(
        runtime,
        {
            "id": "R-api-audit",
            "type": "range",
            "device": "heat_exchanger_plant",
            "points": ["valve_opening_setpoint"],
            "min": 0,
            "max": 60,
        },
    )
    app = create_app(runtime, LLMConfig())

    with TestClient(app) as client:
        reloaded = client.post("/api/policy/reload")
        assert reloaded.status_code == 200
        records = client.get("/api/audit?limit=20").json()["records"]

    events = [row for row in records if row.get("kind") == "event"]
    assert events, "策略重载必须出现在 /api/audit"
    latest = events[-1]
    assert latest["event"] == "policy_reload"
    assert latest["status"] == "event"
    assert latest["actor"] == "web:policy-reload"
    assert "R-api-audit" in latest["event_data"]["rule_ids"]
