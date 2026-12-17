"""2026-12-16 审查（part-7 history / scripts）修复的回归测试。

覆盖：SQL 控制台 schema 前缀 VACUUM、BOM 绕过、引号 load_extension；
总功率点选择、累计量重置后的电量聚合、回路独立积分时刻；旧库迁移原子性与
同意恢复、DDL 批量事务、synchronous 连接覆盖；qa_suite 隔离与对齐/质量检查；
check.py 前端同步步骤；sim_device 归属标记；field_rehearsal 只读浸泡与相对
配置路径；soak 审计增量统计与写入次数期望；hardware_check --device 写入范围
与告警文案。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from support import make_rig

from switchboard.history import (
    HistoryDatabase,
    HistoryError,
    HistoryStore,
    _total_power,
    classify_sql,
    forbidden_reason,
)
from switchboard.models import (
    PointReading,
    Quality,
    ReceiptStatus,
    utcnow,
)
from switchboard.policy.audit import AuditRecord

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# history.py：SQL 控制台安全边界
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "sql",
    [
        "VACUUM main INTO 'x.db'",
        "VACUUM temp INTO 'x.db'",
        'VACUUM "main" INTO \'x.db\'',
        "VACUUM [temp] INTO 'x.db'",
        "VACUUM\nmain\nINTO 'x.db'",
        "VACUUM INTO 'x.db'",
    ],
)
def test_vacuum_with_schema_into_is_blocked(sql: str) -> None:
    assert forbidden_reason(sql) is not None
    assert classify_sql(sql) == "write"


@pytest.mark.parametrize(
    "sql",
    [
        "\ufeffPRAGMA writable_schema=1",
        "\ufeffPRAGMA main.writable_schema=1",
        "\ufeffPRAGMA temp.writable_schema = 1",
        "\ufeffATTACH DATABASE 'x.db' AS x",
        "\ufeffVACUUM main INTO 'x.db'",
    ],
)
def test_bom_prefix_cannot_bypass_sql_guards(sql: str) -> None:
    assert forbidden_reason(sql) is not None
    assert classify_sql(sql) == "write"


def test_quoted_load_extension_is_blocked_but_legit_identifiers_allowed() -> None:
    assert forbidden_reason('SELECT "load_extension"(\'x\')') is not None
    assert forbidden_reason("SELECT [load_extension]('x')") is not None
    assert forbidden_reason("SELECT `load_extension`('x')") is not None
    assert forbidden_reason('SELECT "load_extension_count" FROM t') is None
    assert forbidden_reason('SELECT "ATTACH" FROM chat_sessions') is None


# --------------------------------------------------------------------------- #
# history.py：总功率选择 / 聚合 / 回路积分
# --------------------------------------------------------------------------- #


def _kw_profile(initial: dict[str, float], points: dict[str, int]) -> dict[str, Any]:
    return {
        "id": "board",
        "transport": {"kind": "mock", "initial": initial},
        "points": {
            name: {
                "kind": "holding_register",
                "address": address,
                "dtype": "float32",
                "unit": "kW",
                "writable": False,
            }
            for name, address in points.items()
        },
    }


async def _kw_rig(profile: dict[str, Any]):
    gateway, registry, _ = make_rig(profile=profile)
    await registry.connect_all()
    for point in profile["points"]:
        await gateway.read("board", point)
    return gateway, registry


def test_total_power_selection_rules() -> None:
    # 仓库命名 power_monitor_power_total 被识别为总功率点
    assert _total_power(
        {"power_distribution_room.power_monitor_power_total": 5.0}
    ) == pytest.approx(5.0)
    # 有总功率点时不再把分回路 kW 点加进去
    assert _total_power(
        {
            "power_distribution_room.power_monitor_power_total": 5.0,
            "chiller_plant.chiller_1_power": 2.0,
        }
    ) == pytest.approx(5.0)
    # 精确 power_total 优先于带后缀的总表点（保持既有单表测试语义）
    assert _total_power(
        {"history_meter.power_total": 1.0, "room.power_monitor_power_total": 99.0}
    ) == pytest.approx(1.0)
    # 多设备各有精确 power_total 时确定求和
    assert _total_power({"a.power_total": 1.0, "b.power_total": 2.0}) == pytest.approx(3.0)
    # 没有总功率点：多个 kW 点求和而不是取任意一个
    assert _total_power({"board.load_a": 10.0, "board.load_b": 20.0}) == pytest.approx(30.0)
    assert _total_power({}) is None


async def test_record_uses_repo_named_total_point(tmp_path: Path) -> None:
    profile = _kw_profile(
        {"power_monitor_power_total": 7.5, "zone_load": 3.0},
        {"power_monitor_power_total": 0, "zone_load": 2},
    )
    gateway, registry = await _kw_rig(profile)
    try:
        store = HistoryStore(tmp_path / "history").telemetry
        sample = store.record(gateway.shadow, registry, now=utcnow())
        assert sample.power_kw == pytest.approx(7.5)
        assert set(sample.circuits) == {
            "board.power_monitor_power_total",
            "board.zone_load",
        }
    finally:
        await registry.close_all()


async def test_record_sums_circuit_kw_points_without_total(tmp_path: Path) -> None:
    profile = _kw_profile(
        {"load_a": 10.0, "load_b": 20.0},
        {"load_a": 0, "load_b": 2},
    )
    gateway, registry = await _kw_rig(profile)
    try:
        store = HistoryStore(tmp_path / "history").telemetry
        sample = store.record(gateway.shadow, registry, now=utcnow())
        assert sample.power_kw == pytest.approx(30.0)
    finally:
        await registry.close_all()


def test_aggregate_energy_sums_positive_increments_across_counter_reset(
    tmp_path: Path,
) -> None:
    store = HistoryStore(tmp_path)
    base_ms = int((datetime.now(UTC) - timedelta(minutes=10)).timestamp() * 1000)
    energies = [90.0, 100.0, 0.0, 1.0, 2.0]
    with store.db.connect() as conn:
        for index, energy in enumerate(energies):
            conn.execute(
                "INSERT INTO telemetry_samples"
                " (t_ms, t_iso, energy_kwh, circuits) VALUES (?, ?, ?, '{}')",
                (
                    base_ms + index * 1000,
                    datetime.now(UTC).isoformat(),
                    energy,
                ),
            )
    window = store.telemetry.aggregate(since_ms=base_ms)
    assert window["samples"] == 5
    # 90->100 (+10) + 100->0 (重置忽略) + 0->1 (+1) + 1->2 (+1) = 12
    assert window["energy_kwh"] == pytest.approx(12.0)
    # 正常单调窗口仍按首尾增量计算
    normal = store.telemetry.aggregate(since_ms=base_ms)
    assert normal["energy_kwh"] < 100.0


def _reading(
    point: str, value: float, *, quality: Quality = Quality.GOOD, when: datetime
) -> PointReading:
    return PointReading(
        device_id="board",
        point=point,
        value=value,
        unit="kW",
        read_at=when,
        read_mono=time.monotonic(),
        quality=quality,
    )


async def test_circuit_integration_uses_per_circuit_last_seen(tmp_path: Path) -> None:
    profile = _kw_profile({"a": 10.0, "b": 5.0}, {"a": 0, "b": 2})
    gateway, registry, _ = make_rig(profile=profile)
    shadow = gateway.shadow
    t0 = utcnow()

    # 长断档：t0 A=10，t1 只有 B，t2（> max_gap_s）A=12 不补算
    store = HistoryStore(tmp_path / "long").telemetry
    shadow.update(_reading("a", 10.0, when=t0))
    shadow.update(_reading("b", 5.0, when=t0))
    store.record(shadow, registry, now=t0)
    t1 = t0 + timedelta(seconds=2)
    shadow.update(_reading("a", 10.0, quality=Quality.ERROR, when=t1))
    store.record(shadow, registry, now=t1)
    t2 = t0 + timedelta(seconds=40)
    assert t2 - t0 > timedelta(seconds=store.max_gap_s)
    shadow.update(_reading("a", 12.0, when=t2))
    store.record(shadow, registry, now=t2)
    assert store.totals.circuits["board.a"].energy_kwh == pytest.approx(0.0)

    # 短间隔恢复：按 A 自己的上次时刻（4s）积分，而不是全局上一采样间隔（2s）
    short = HistoryStore(tmp_path / "short").telemetry
    shadow.update(_reading("a", 10.0, when=t0))
    shadow.update(_reading("b", 5.0, when=t0))
    short.record(shadow, registry, now=t0)
    shadow.update(_reading("a", 10.0, quality=Quality.ERROR, when=t1))
    short.record(shadow, registry, now=t1)
    t3 = t0 + timedelta(seconds=4)
    shadow.update(_reading("a", 12.0, when=t3))
    short.record(shadow, registry, now=t3)
    expected = ((10.0 + 12.0) / 2) * (4 / 3600)
    assert short.totals.circuits["board.a"].energy_kwh == pytest.approx(expected)


# --------------------------------------------------------------------------- #
# history.py：迁移原子性 / DDL 批量事务 / synchronous
# --------------------------------------------------------------------------- #


_OLD_SAMPLES_DDL = """
CREATE TABLE telemetry_samples (
    t_ms INTEGER PRIMARY KEY,
    t_iso TEXT NOT NULL,
    power_kw REAL,
    voltage_v REAL,
    current_a REAL,
    energy_kwh REAL NOT NULL,
    circuits TEXT NOT NULL DEFAULT '{}'
)
"""


def _make_old_db(path: Path, sample_ms: int) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(_OLD_SAMPLES_DDL)
    conn.execute(
        "INSERT INTO telemetry_samples"
        " (t_ms, t_iso, energy_kwh, circuits) VALUES (?, ?, 1.0, '{}')",
        (sample_ms, datetime.now(UTC).isoformat()),
    )
    conn.commit()
    conn.close()


def test_migration_recovers_orphan_telemetry_samples_old(tmp_path: Path) -> None:
    db_path = tmp_path / "history.db"
    recent_ms = int((datetime.now(UTC) - timedelta(hours=1)).timestamp() * 1000)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE telemetry_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            t_ms INTEGER NOT NULL,
            t_iso TEXT NOT NULL,
            power_kw REAL,
            voltage_v REAL,
            current_a REAL,
            energy_kwh REAL NOT NULL,
            circuits TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE telemetry_samples_old (
            t_ms INTEGER PRIMARY KEY,
            t_iso TEXT NOT NULL,
            power_kw REAL,
            voltage_v REAL,
            current_a REAL,
            energy_kwh REAL NOT NULL,
            circuits TEXT NOT NULL DEFAULT '{}'
        );
        """
    )
    conn.execute(
        "INSERT INTO telemetry_samples_old"
        " (t_ms, t_iso, energy_kwh, circuits) VALUES (?, ?, 1.0, '{}')",
        (recent_ms, datetime.now(UTC).isoformat()),
    )
    conn.commit()
    conn.close()

    store = HistoryStore(tmp_path)
    samples = store.telemetry.series(limit=10)
    assert [item.energy_kwh for item in samples] == [1.0]
    with store.db.connect() as db:
        leftover = db.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'telemetry_samples_old'"
        ).fetchone()
    assert leftover is None


def test_migration_failure_rolls_back_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "history.db"
    recent_ms = int((datetime.now(UTC) - timedelta(hours=1)).timestamp() * 1000)
    _make_old_db(db_path, recent_ms)
    original = HistoryDatabase._rebuild_telemetry_samples

    def boom(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE telemetry_samples_migrating (x INTEGER)")
        raise RuntimeError("模拟迁移中途崩溃")

    monkeypatch.setattr(HistoryDatabase, "_rebuild_telemetry_samples", staticmethod(boom))
    with pytest.raises(RuntimeError):
        HistoryStore(tmp_path)

    # 回滚后旧表与数据仍在，临时表也不残留
    conn = sqlite3.connect(db_path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(telemetry_samples)")}
    rows = conn.execute("SELECT t_ms, energy_kwh FROM telemetry_samples").fetchall()
    residue = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'telemetry_samples_migrating'"
    ).fetchone()
    conn.close()
    assert "id" not in columns
    assert rows == [(recent_ms, 1.0)]
    assert residue is None

    monkeypatch.setattr(
        HistoryDatabase, "_rebuild_telemetry_samples", staticmethod(original)
    )
    store = HistoryStore(tmp_path)
    assert len(store.telemetry.series(limit=10)) == 1


def test_execute_sql_batch_is_atomic_for_ddl(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path)
    with pytest.raises(HistoryError):
        store.db.execute_sql("CREATE TABLE t2 (x INTEGER); SELECT * FROM missing")
    with store.db.connect() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 't2'"
            ).fetchone()
            is None
        )
    # 成功的批量写仍正常提交
    result = store.db.execute_sql("CREATE TABLE ok_table (x INTEGER); SELECT 1 AS a")
    assert [item.kind for item in result.statements] == ["changes", "rows"]
    with store.db.connect() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'ok_table'"
            ).fetchone()
            is not None
        )


def test_connect_sets_synchronous_normal(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path)
    with store.db.connect() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1


# --------------------------------------------------------------------------- #
# qa_suite 隔离 / 对齐 / 状态质量
# --------------------------------------------------------------------------- #


def _copy_config(destination: Path) -> Path:
    shutil.copytree(
        ROOT / "config", destination, ignore=shutil.ignore_patterns("*.local.yaml")
    )
    runtime_path = destination / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime["state_refresh"]["mode"] = "pull"
    runtime["audit"]["enabled"] = False
    runtime.setdefault("history", {})["enabled"] = False
    runtime.setdefault("scheduler", {})["enabled"] = False
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return destination


def test_qa_validate_library_does_not_create_runtime_storage(tmp_path: Path) -> None:
    qa = _load("qa_suite_fix_validate", "qa_suite.py")
    config_dir = _copy_config(tmp_path / "config")
    # 故意让 runtime.yaml 指向会落盘的目录，验证 validate_library 自己隔离。
    runtime_path = config_dir / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime["history"] = {"enabled": True, "dir": str(tmp_path / "runtime-history")}
    runtime["scheduler"] = {"enabled": True, "path": str(tmp_path / "schedules" / "s.db")}
    runtime["audit"] = {"enabled": True, "path": str(tmp_path / "audit" / "a.jsonl")}
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    library = qa.load_library(ROOT / "qa" / "library.yaml")
    assert qa.validate_library(library, config_dir) == []
    assert not (tmp_path / "runtime-history").exists()
    assert not (tmp_path / "schedules").exists()
    assert not (tmp_path / "audit").exists()


async def test_qa_run_case_does_not_create_runtime_storage(tmp_path: Path) -> None:
    qa = _load("qa_suite_fix_run", "qa_suite.py")
    config_dir = tmp_path / "config"
    shutil.copytree(
        ROOT / "config", config_dir, ignore=shutil.ignore_patterns("*.local.yaml")
    )
    case = qa.QACase.model_validate(
        {
            "id": "isolated-case",
            "question": "你好",
            "expect": {"reply_contains_any": ["好"]},
        }
    )

    class OneTurnLLM:
        async def complete(self, *, system, messages, tools):
            from switchboard.agent.llm import LLMTurn

            return LLMTurn(text="好的")

    result = await qa.run_case(case, config_dir=config_dir, llm=OneTurnLLM())
    assert result.passed, result.failures
    assert not (tmp_path / "runtime-history").exists()
    assert not (tmp_path / "history").exists()
    assert not (tmp_path / "schedules").exists()
    assert not (tmp_path / "audit").exists()


def test_qa_alignment_ignores_pydantic_ignored_extra_fields() -> None:
    from switchboard.config import default_skills

    qa = _load("qa_suite_fix_align", "qa_suite.py")
    models = {skill.name: skill.args_model for skill in default_skills()}
    attempt_args = {
        "target": "fresh_air_unit_1_enable",
        "on": False,
        "reason": "模型多给的字段会被 pydantic 忽略",
    }
    normalized = models["set_switch"].model_validate(attempt_args).model_dump()
    attempts = [qa.Attempt(tool="set_switch", args=attempt_args)]
    executed = [
        qa.Executed(
            tool="set_switch",
            args=normalized,
            ok=True,
            write=True,
            statuses=["applied"],
            summary="ok",
        )
    ]
    # 无模型时走宽松对齐，有模型时先规范化；两者都必须对齐到已执行记录
    assert qa._align_results(attempts, executed) == executed
    assert qa._align_results(attempts, executed, models) == executed

    case = qa.QACase.model_validate(
        {
            "id": "probe",
            "question": "测试",
            "expect": {
                "calls": [
                    {
                        "tool": "set_switch",
                        "args": {
                            "target": "fresh_air_unit_1_enable",
                            "on": False,
                        },
                    }
                ]
            },
        }
    )
    failures = qa.check_case(
        case,
        attempts=attempts,
        executed=executed,
        reply="",
        pending=0,
        state={},
    )
    assert failures == []


def test_qa_state_assertion_requires_good_reading_quality() -> None:
    qa = _load("qa_suite_fix_quality", "qa_suite.py")
    case = qa.QACase.model_validate(
        {
            "id": "probe",
            "question": "测试",
            "expect": {"state": {"fresh_air_plant.fresh_air_unit_1_enable": False}},
        }
    )
    good = qa.check_case(
        case,
        attempts=[],
        executed=[],
        reply="",
        pending=0,
        state={"fresh_air_plant.fresh_air_unit_1_enable": False},
        state_quality={"fresh_air_plant.fresh_air_unit_1_enable": "good"},
    )
    assert good == []
    bad = qa.check_case(
        case,
        attempts=[],
        executed=[],
        reply="",
        pending=0,
        state={"fresh_air_plant.fresh_air_unit_1_enable": False},
        state_quality={"fresh_air_plant.fresh_air_unit_1_enable": "error"},
    )
    assert any("读数质量 error" in failure for failure in bad)


# --------------------------------------------------------------------------- #
# check.py 前端同步步骤
# --------------------------------------------------------------------------- #


def test_check_frontend_sync_runs_without_node_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = _load("check_fix", "check.py")
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    monkeypatch.setattr(check, "FRONTEND", frontend)
    monkeypatch.setattr(check.shutil, "which", lambda _name: None)

    steps = check._build_steps([])
    names = [name for name, _cmd, _cwd in steps]
    assert "frontend-sync" in names
    assert "frontend-test" not in names
    assert "web-build" not in names

    seen: list[str] = []

    def fake_run_step(
        name: str, cmd: list[str], *, cwd: Path = check.ROOT
    ) -> tuple[bool, float]:
        seen.append(name)
        return (name != "frontend-sync", 0.0)

    monkeypatch.setattr(check, "run_step", fake_run_step)
    assert check.main([]) == 1
    assert "frontend-sync" in seen


# --------------------------------------------------------------------------- #
# sim_device 归属标记
# --------------------------------------------------------------------------- #


def _make_source(root: Path) -> Path:
    source = root / "source"
    (source / "devices").mkdir(parents=True)
    (source / "devices" / "d.yaml").write_text("id: d\n", encoding="utf-8")
    (source / "runtime.yaml").write_text(
        "state_refresh: {mode: poll}\naudit: {enabled: false}\n", encoding="utf-8"
    )
    return source


def test_sim_device_force_refuses_config_backup_without_marker(tmp_path: Path) -> None:
    sim = _load("sim_device_fix", "sim_device.py")
    source = _make_source(tmp_path)
    backup = tmp_path / "config_backup"
    (backup / "devices").mkdir(parents=True)
    (backup / "devices" / "d.yaml").write_text("id: d\n", encoding="utf-8")
    (backup / "runtime.yaml").write_text("state_refresh: {mode: poll}\n", encoding="utf-8")
    precious = backup / "site-notes.txt"
    precious.write_text("现场笔记", encoding="utf-8")

    with pytest.raises(SystemExit):
        sim.emit_config(
            source, backup, host="127.0.0.1", port=1, units={"d": 1}, force=True
        )
    assert precious.read_text(encoding="utf-8") == "现场笔记"
    assert (backup / "devices" / "d.yaml").is_file()

    emitted = tmp_path / "emitted"
    sim.emit_config(source, emitted, host="127.0.0.1", port=1, units={"d": 1}, force=False)
    assert (emitted / sim.MARKER_FILENAME).is_file()
    # 带标记的模拟器目录仍可被 --force 覆盖
    sim.emit_config(source, emitted, host="127.0.0.1", port=2, units={"d": 1}, force=True)
    assert (emitted / "devices" / "d.yaml").is_file()


# --------------------------------------------------------------------------- #
# field_rehearsal 命令行构造与相对路径
# --------------------------------------------------------------------------- #


def test_field_rehearsal_readonly_soak_command_omits_write_target() -> None:
    script = _load("field_rehearsal_fix_a", "field_rehearsal.py")
    readonly = argparse.Namespace(
        soak_duration=1.0,
        poll_interval=0.2,
        write_every=0.0,
        soak_target="fresh_air_plant.fresh_air_unit_1_enable",
    )
    cmd = script._soak_command(readonly, Path("sim"), Path("audit.jsonl"))
    assert "--write-target" not in cmd
    assert cmd[cmd.index("--write-every") + 1] == "0.0"

    writing = argparse.Namespace(
        soak_duration=1.0,
        poll_interval=0.2,
        write_every=2.0,
        soak_target="fresh_air_plant.fresh_air_unit_1_enable",
    )
    cmd = script._soak_command(writing, Path("sim"), Path("audit.jsonl"))
    assert cmd[cmd.index("--write-target") + 1] == "fresh_air_plant.fresh_air_unit_1_enable"


@pytest.mark.parametrize("value", ["-1", "nan"])
def test_field_rehearsal_rejects_invalid_write_every(value: str) -> None:
    script = _load("field_rehearsal_fix_b", "field_rehearsal.py")
    assert script.main(["--write-every", value]) == 2


def test_field_rehearsal_resolves_relative_config_against_caller_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _load("field_rehearsal_fix_c", "field_rehearsal.py")
    seen: dict[str, Path] = {}

    def fake_load_devices(path: Path):
        seen["path"] = path
        raise RuntimeError("stop-before-subprocess")

    monkeypatch.setattr(script, "load_devices", fake_load_devices)
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(config="config")
    with pytest.raises(RuntimeError, match="stop-before-subprocess"):
        asyncio.run(script._run_rehearsal(args))
    assert seen["path"] == (tmp_path / "config" / "devices").resolve()


# --------------------------------------------------------------------------- #
# soak：审计增量统计与写入次数期望
# --------------------------------------------------------------------------- #


def _audit_line(command_id: str) -> str:
    return AuditRecord(
        command_id=command_id,
        actor="soak-test",
        status=ReceiptStatus.APPLIED,
    ).to_jsonl()


def test_soak_audit_delta_ignores_preexisting_records_and_bad_shards(
    tmp_path: Path,
) -> None:
    soak = _load("soak_fix_stats", "soak.py")
    path = tmp_path / "audit.jsonl"
    path.write_text(_audit_line("old") + "\n", encoding="utf-8")
    old_shard = tmp_path / "audit-20260101-000001.jsonl"
    old_shard.write_text("not-json-old-bad-line\n", encoding="utf-8")

    baseline = soak._audit_baseline(path)
    # 旧分片里的坏行与旧活动文件里的记录不计入本次
    records, problems, touched = soak._audit_delta_stats(path, baseline)
    assert records == 0
    assert problems == []
    assert touched == 0

    with path.open("a", encoding="utf-8") as handle:
        handle.write(_audit_line("new-1") + "\n")
    records, problems, touched = soak._audit_delta_stats(path, baseline)
    assert records == 1
    assert problems == []
    assert touched == 1

    with path.open("a", encoding="utf-8") as handle:
        handle.write("not-json-new-bad-line\n")
    records, problems, touched = soak._audit_delta_stats(path, baseline)
    assert records == 1
    assert len(problems) == 1 and "audit.jsonl" in problems[0]

    # 新建分片（整文件都是本次新增）：只统计新分片，不算旧文件
    new_shard = tmp_path / "audit-20261216-000001.jsonl"
    new_shard.write_text(_audit_line("new-2") + "\n", encoding="utf-8")
    records, problems, touched = soak._audit_delta_stats(path, baseline)
    assert records == 2
    assert touched == 2


def test_soak_fails_when_write_requested_but_not_exercised(tmp_path: Path) -> None:
    config_dir = _copy_config(tmp_path / "config")
    audit_path = tmp_path / "soak-audit.jsonl"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "soak.py"),
            "--config",
            str(config_dir),
            "--duration",
            "0.2",
            "--poll-interval",
            "0.1",
            "--write-every",
            "10",
            "--write-target",
            "fresh_air_plant.fresh_air_unit_1_enable",
            "--audit-path",
            str(audit_path),
            "--json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert proc.returncode == 1, proc.stderr + proc.stdout
    report = json.loads(proc.stdout)
    assert report["writes"] == 0
    assert report["summary"]["ok"] is False
    assert report["summary"]["write_target_exercised"] is False


# --------------------------------------------------------------------------- #
# hardware_check：--device 写入范围与告警文案
# --------------------------------------------------------------------------- #


def _run_hardware_check_json(config_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "hardware_check.py"),
            "--config",
            str(config_dir),
            "--json",
            *args,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )


def test_hardware_check_device_filter_blocks_out_of_scope_writes(tmp_path: Path) -> None:
    config_dir = _copy_config(tmp_path / "config")
    proc = _run_hardware_check_json(
        config_dir,
        "--device",
        "fresh_air_plant",
        "--write",
        "chiller_plant.chiller_1_enable=on",
    )
    assert proc.returncode == 1, proc.stderr
    report = json.loads(proc.stdout)
    assert report["writes"] == []
    assert report["ok"] is False
    assert any(
        item["name"] == "写入范围" and not item["ok"] for item in report["checks"]
    )


def test_hardware_check_warning_wording_matches_failure_semantics(
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = _load("hardware_check_fix", "hardware_check.py")
    report = {
        "config": "config",
        "started_at": "t0",
        "finished_at": "t1",
        "devices": ["fresh_air_plant"],
        "reads": [],
        "writes": [
            {
                "device_id": "fresh_air_plant",
                "point": "air_valve_1_setpoint",
                "status": "verify_mismatch",
                "verified": False,
                "prev": 0,
                "final": 0,
                "detail": "回读不一致",
                "warning": "非独占设备回读不一致",
            }
        ],
        "estop": [],
        "checks": [
            {
                "name": "写入 fresh_air_plant.air_valve_1_setpoint",
                "ok": False,
                "detail": "status=verify_mismatch",
            }
        ],
        "ok": False,
        "failures": 1,
    }
    script._print_text(report, report["writes"])
    output = capsys.readouterr().out
    assert "不判失败" not in output
    assert "仅说明原因" in output
    assert "结果：失败 1 项" in output
