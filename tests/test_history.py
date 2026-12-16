"""使用历史：对话记录与用电采样的离线测试。

全部落盘到 `tmp_path`，不连硬件、不联网、不写仓库目录。
"""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from support import PROFILE, StaticLLM, fake_llm_config, make_context, make_rig

from switchboard.config import build_runtime
from switchboard.history import (
    ChatSession,
    HistoryError,
    HistoryStore,
    classify_sql,
    forbidden_reason,
    split_sql,
)
from switchboard.models import utcnow
from switchboard.server import create_app
from switchboard.settings import (
    AuditSettings,
    HistorySettings,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
)
from switchboard.skills.builtin.history_data import (
    QueryHistoryArgs,
    QueryHistorySkill,
    UpdateHistoryArgs,
    UpdateHistorySkill,
)
from switchboard.transport.mock import MockTransportFactory


def history_runtime(tmp_path, *, chat_keep: int = 10):
    """临时 config 副本 + 一块专门提供 kW/V/A 点的测试电表。

    仓库默认配置只剩用电设备（没有功率/电压/电流传感器点）；用电历史采样
    的口径回归用这块独立电表驱动，不再依赖某个机房的真实档案。
    """
    import shutil
    from pathlib import Path

    config_dir = tmp_path / "config"
    if not config_dir.exists():
        shutil.copytree(
            Path(__file__).resolve().parent.parent / "config", config_dir
        )
        (config_dir / "devices" / "history_meter.yaml").write_text(
            """
id: history_meter
name: 历史测试电表
transport:
  kind: mock
  initial:
    power_total: 1267.25
    voltage_l_n: 220.0
    current_a: 1915.0
points:
  power_total: {kind: holding_register, address: 100, dtype: float32, unit: kW, writable: false}
  voltage_l_n: {kind: input_register, address: 0, dtype: uint16, scale: 0.1, unit: V}
  current_a: {kind: input_register, address: 1, dtype: uint16, unit: A}
            """,
            encoding="utf-8",
        )
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        history=HistorySettings(
            enabled=True,
            dir=str(tmp_path / "history"),
            sample_interval_s=60.0,
            chat_keep=chat_keep,
        ),
        server=ServerSettings(),
    )
    return build_runtime(
        config_dir, factory=MockTransportFactory(), settings=settings
    )


# --------------------------------------------------------------------------- #
# 对话记录
# --------------------------------------------------------------------------- #


def test_chat_store_roundtrip_and_listing(tmp_path) -> None:
    store = HistoryStore(tmp_path).chats
    store.append_turn(
        "session-a",
        user_text="把客厅灯打开",
        reply_text="已打开",
        provider="fake",
        model="fake-model",
        transcript=[{"role": "user", "content": "把客厅灯打开"}],
    )

    loaded = store.load("session-a")
    assert loaded is not None
    assert loaded.title == "把客厅灯打开"
    assert [entry.text for entry in loaded.messages] == ["把客厅灯打开", "已打开"]
    assert loaded.transcript == [{"role": "user", "content": "把客厅灯打开"}]

    listed = store.list_sessions()
    assert [item.session_id for item in listed] == ["session-a"]
    assert listed[0].message_count == 2


def test_chat_store_rejects_unsafe_session_id(tmp_path) -> None:
    store = HistoryStore(tmp_path).chats

    with pytest.raises(HistoryError):
        store.save(ChatSession(session_id="../evil"))

    assert store.load("../evil") is None


def test_chat_store_prunes_oldest_sessions(tmp_path) -> None:
    store = HistoryStore(tmp_path, chat_keep=2).chats
    for name in ("a", "b", "c"):
        store.append_turn(name, user_text=name, reply_text="ok")
        time.sleep(0.002)

    assert sorted(item.session_id for item in store.list_sessions()) == ["b", "c"]


def test_corrupt_database_raises_history_error(tmp_path) -> None:
    (tmp_path / "history.db").write_bytes(b"not a sqlite database")
    with pytest.raises(HistoryError):
        HistoryStore(tmp_path)


def test_rename_and_delete_are_recorded(tmp_path) -> None:
    store = HistoryStore(tmp_path)
    store.chats.append_turn("s1", user_text="原始标题", reply_text="收到")

    updated = store.chats.rename("s1", "  新标题  ", actor="test")

    assert updated is not None
    assert updated.title == "新标题"
    assert store.chats.load("s1") is not None

    assert store.chats.delete("s1", actor="test") is True
    assert store.chats.load("s1") is None

    with store.db.connect() as conn:
        events = conn.execute(
            "SELECT actor, action, target FROM history_events ORDER BY id"
        ).fetchall()
    assert [(row["action"], row["target"]) for row in events] == [
        ("rename_session", "s1"),
        ("delete_session", "s1"),
    ]
    assert {row["actor"] for row in events} == {"test"}


# --------------------------------------------------------------------------- #
# 用电采样
# --------------------------------------------------------------------------- #


async def test_telemetry_accumulates_and_reloads(tmp_path) -> None:
    runtime = history_runtime(tmp_path)
    await runtime.start()
    try:
        assert runtime.history is not None
        store = runtime.history.telemetry
        t0 = utcnow()

        first = store.record(runtime.shadow, runtime.registry, now=t0)
        assert first.power_kw == pytest.approx(1267.25)
        assert first.energy_kwh == 0.0
        assert "history_meter.power_total" in first.circuits

        second = store.record(
            runtime.shadow, runtime.registry, now=t0 + timedelta(seconds=1)
        )
        assert second.energy_kwh == pytest.approx(1267.25 / 3600, rel=1e-3)
        circuit = store.totals.circuits["history_meter.power_total"]
        assert circuit.energy_kwh == pytest.approx(second.energy_kwh)
        assert len(store.recent(60)) >= 2

        # 重启：SQLite 里的累计行被重新装载，而不是从零开始。
        reloaded = HistoryStore(tmp_path / "history").telemetry
        assert reloaded.totals.energy_kwh == pytest.approx(second.energy_kwh)
        assert reloaded.totals.peak_kw == pytest.approx(1267.25)

        window = reloaded.aggregate(since_ms=int((t0 - timedelta(minutes=1)).timestamp() * 1000))
        assert window["samples"] >= 2
        assert window["energy_kwh"] == pytest.approx(second.energy_kwh, rel=1e-3)
        assert window["peak_kw"] == pytest.approx(1267.25)
        assert window["first_t"] is not None

        # 断档超过 max_gap_s：不补算，也不把旧值当成刚刚读到。
        third = reloaded.record(
            runtime.shadow,
            runtime.registry,
            now=t0 + timedelta(seconds=reloaded.max_gap_s + 10),
        )
        assert third.energy_kwh == pytest.approx(second.energy_kwh)
    finally:
        await runtime.stop()


def test_history_store_layout(tmp_path) -> None:
    store = HistoryStore(tmp_path)
    store.chats.append_turn("s1", user_text="你好", reply_text="收到")

    assert store.db_path == tmp_path / "history.db"
    assert store.db_path.is_file()
    with store.db.connect() as conn:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"chat_sessions", "chat_messages", "telemetry_samples", "telemetry_totals"} <= tables


# --------------------------------------------------------------------------- #
# HTTP 接口
# --------------------------------------------------------------------------- #


def test_chat_history_is_persisted_and_restored(tmp_path, monkeypatch) -> None:
    """重启后，前端带着 session_id 回来应接上上下文而不是新开会话。"""
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app = create_app(history_runtime(tmp_path), fake_llm_config())

    with TestClient(app) as client:
        first = client.post("/api/chat", json={"message": "把客厅灯打开"}).json()
        session_id = first["session_id"]

        listed = client.get("/api/history/sessions").json()
        assert listed["enabled"] is True
        assert listed["sessions"][0]["session_id"] == session_id
        assert listed["sessions"][0]["title"] == "把客厅灯打开"

        detail = client.get(f"/api/history/sessions/{session_id}").json()
        assert [item["role"] for item in detail["messages"]] == ["user", "assistant"]
        assert "transcript" not in detail

    # 模拟存档被手工改坏：transcript 里混进非对象元素，恢复时应当被过滤掉。
    store = HistoryStore(tmp_path / "history")
    record = store.chats.load(session_id)
    assert record is not None
    record.transcript = ["not-a-message", {"role": "user", "content": "旧消息"}]
    store.chats.save(record)

    # 模拟服务重启：同一历史目录，新进程/新 Runtime。
    app2 = create_app(history_runtime(tmp_path), fake_llm_config())
    with TestClient(app2) as client:
        second = client.post(
            "/api/chat", json={"message": "继续", "session_id": session_id}
        ).json()
        assert second["session_id"] == session_id

        detail = client.get(f"/api/history/sessions/{session_id}").json()
        assert [item["text"] for item in detail["messages"]] == [
            "把客厅灯打开",
            "（测试）已收到。",
            "继续",
            "（测试）已收到。",
        ]


def test_history_endpoints_disabled_by_default(tmp_path) -> None:
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=ServerSettings(),
    )
    runtime = build_runtime("config", factory=MockTransportFactory(), settings=settings)
    app = create_app(runtime, fake_llm_config())

    with TestClient(app) as client:
        assert client.get("/api/history/sessions").json() == {
            "enabled": False,
            "sessions": [],
        }
        telemetry = client.get("/api/history/telemetry").json()
        assert telemetry["enabled"] is False
        assert telemetry["samples"] == []


def test_telemetry_endpoint_reports_persisted_totals(tmp_path) -> None:
    runtime = history_runtime(tmp_path)
    app = create_app(runtime, fake_llm_config())

    with TestClient(app) as client:
        # 后台采样在启动时立即跑一次；再手动补一次，确保至少两个样本。
        assert runtime.history is not None
        runtime.history.telemetry.record(runtime.shadow, runtime.registry)
        runtime.history.telemetry.record(runtime.shadow, runtime.registry)

        body = client.get("/api/history/telemetry?window_s=60").json()

        assert body["enabled"] is True
        assert body["sample_interval_s"] == 60.0
        assert body["energy_kwh"] >= 0
        assert body["peak_kw"] == pytest.approx(1267.25)
        assert body["samples"]
        assert isinstance(body["samples"][0]["t"], int)
        assert "history_meter.power_total" in body["circuits"]


def test_history_rename_and_delete_endpoints(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app = create_app(history_runtime(tmp_path), fake_llm_config())

    with TestClient(app) as client:
        first = client.post("/api/chat", json={"message": "你好"}).json()
        session_id = first["session_id"]

        renamed = client.patch(
            f"/api/history/sessions/{session_id}", json={"title": "改过的标题"}
        ).json()
        assert renamed["session"]["title"] == "改过的标题"
        assert (
            client.get(f"/api/history/sessions/{session_id}").json()["title"]
            == "改过的标题"
        )

        assert client.delete(f"/api/history/sessions/{session_id}").json()["ok"] is True
        assert client.get(f"/api/history/sessions/{session_id}").status_code == 404
        assert client.delete(f"/api/history/sessions/{session_id}").status_code == 404
        # 删除的是进程内还挂着的会话时，一并丢弃，避免下一条消息把它写回来。
        assert session_id not in app.state.sessions

        # 空白标题拒绝，未知会话 404。
        assert (
            client.patch(
                f"/api/history/sessions/{session_id}", json={"title": "   "}
            ).status_code
            == 400
        )


# --------------------------------------------------------------------------- #
# SQL 控制台
# --------------------------------------------------------------------------- #


def test_sql_statement_classification() -> None:
    assert split_sql("SELECT 1; SELECT 2;") == ["SELECT 1;", "SELECT 2;"]
    assert split_sql("-- 注释\nSELECT ';'") == ["-- 注释\nSELECT ';'"]

    assert classify_sql("SELECT * FROM chat_sessions") == "read"
    assert classify_sql("PRAGMA table_info(chat_sessions)") == "read"
    assert classify_sql("PRAGMA journal_mode") == "read"
    assert classify_sql("PRAGMA journal_mode=WAL") == "write"
    assert classify_sql("PRAGMA incremental_vacuum(10)") == "write"
    assert classify_sql("PRAGMA cache_size(100)") == "write"
    assert classify_sql("WITH x AS (SELECT 1) SELECT * FROM x") == "write"
    assert classify_sql("SELECT 1; DELETE FROM chat_sessions") == "write"

    # 字符串/注释里的禁用词不算。
    assert forbidden_reason("SELECT 'ATTACH' AS word") is None
    assert forbidden_reason("-- ATTACH\nSELECT 1") is None
    assert forbidden_reason("ATTACH DATABASE 'x.db' AS x") is not None
    assert forbidden_reason("VACUUM INTO 'x.db'") is not None


def test_sql_console_executes_reads_and_gates_writes(tmp_path) -> None:
    app = create_app(history_runtime(tmp_path), fake_llm_config())

    with TestClient(app) as client:
        assert app.state.runtime.history is not None
        app.state.runtime.history.chats.append_turn(
            "s1", user_text="原始标题", reply_text="收到"
        )

        read = client.post(
            "/api/history/sql",
            json={
                "sql": "SELECT name FROM sqlite_master"
                " WHERE type = 'table' ORDER BY name"
            },
        ).json()
        assert read["ok"] is True
        assert "chat_sessions" in [row[0] for row in read["statements"][0]["rows"]]

        pending = client.post(
            "/api/history/sql",
            json={"sql": "UPDATE chat_sessions SET title = '新标题'"},
        ).json()
        assert pending["ok"] is False
        assert pending["requires_confirmation"] is True
        # 未确认时没有执行。
        assert app.state.runtime.history.chats.load("s1").title == "原始标题"

        done = client.post(
            "/api/history/sql",
            json={
                "sql": "UPDATE chat_sessions SET title = '新标题'",
                "confirm_write": True,
            },
        ).json()
        assert done["ok"] is True
        assert done["statements"][0]["kind"] == "changes"
        assert done["statements"][0]["row_count"] == 1
        assert app.state.runtime.history.chats.load("s1").title == "新标题"

        multiple = client.post(
            "/api/history/sql", json={"sql": "SELECT 1 AS a; SELECT 2 AS b;"}
        ).json()
        assert multiple["ok"] is True
        assert [item["columns"] for item in multiple["statements"]] == [["a"], ["b"]]

        assert (
            client.post(
                "/api/history/sql", json={"sql": "ATTACH DATABASE 'x.db' AS x"}
            ).status_code
            == 400
        )

        error = client.post(
            "/api/history/sql", json={"sql": "SELECT * FROM missing_table"}
        ).json()
        assert error["ok"] is False
        assert "no such table" in error["error"]


# --------------------------------------------------------------------------- #
# Skill：通过会话查改历史
# --------------------------------------------------------------------------- #


def _power_profile():
    profile = dict(PROFILE)
    profile["transport"] = {
        **PROFILE["transport"],
        "initial": {**PROFILE["transport"]["initial"], "power": 2.0},
    }
    profile["points"] = {
        **PROFILE["points"],
        "power": {
            "kind": "holding_register",
            "address": 20,
            "dtype": "float32",
            "unit": "kW",
            "writable": False,
        },
    }
    return profile


async def test_history_skills_query_and_update(tmp_path) -> None:
    gateway, registry, _ = make_rig(profile=_power_profile())
    await registry.connect_all()
    try:
        await gateway.read("board", "power")
        store = HistoryStore(tmp_path)
        store.chats.append_turn(
            "s1",
            user_text="昨天用了多少电",
            reply_text="我查一下",
            provider="fake",
            model="fake-model",
        )
        t0 = utcnow()
        store.telemetry.record(gateway.shadow, registry, now=t0)
        store.telemetry.record(
            gateway.shadow, registry, now=t0 + timedelta(seconds=1)
        )
        ctx = make_context(gateway, registry, history=store.catalog)

        sessions = await QueryHistorySkill().run(
            QueryHistoryArgs(kind="sessions"), ctx
        )
        assert sessions.ok and "s1" in sessions.summary

        messages = await QueryHistorySkill().run(
            QueryHistoryArgs(kind="session", session_id="s1"), ctx
        )
        assert messages.ok and "昨天用了多少电" in messages.summary

        energy = await QueryHistorySkill().run(
            QueryHistoryArgs(kind="energy", hours=1), ctx
        )
        assert energy.ok and "累计" in energy.summary
        assert energy.data["totals"]["peak_kw"] == pytest.approx(2.0)

        series = await QueryHistorySkill().run(
            QueryHistoryArgs(kind="energy_series", hours=1, limit=10), ctx
        )
        assert series.ok and series.data["samples"]

        renamed = await UpdateHistorySkill().run(
            UpdateHistoryArgs(
                action="rename_session", session_id="s1", title="电费核查"
            ),
            ctx,
        )
        assert renamed.ok and "电费核查" in renamed.summary

        # 当前正在进行的会话不能删：本轮结束时会把它重新写回库里。
        self_ctx = make_context(
            gateway, registry, history=store.catalog, session_id="s1"
        )
        self_delete = await UpdateHistorySkill().run(
            UpdateHistoryArgs(action="delete_session", session_id="s1", confirm=True),
            self_ctx,
        )
        assert not self_delete.ok and "当前" in self_delete.summary
        assert store.chats.load("s1") is not None

        denied = await UpdateHistorySkill().run(
            UpdateHistoryArgs(action="delete_session", session_id="s1"), ctx
        )
        assert not denied.ok and "confirm=true" in denied.summary
        assert store.chats.load("s1") is not None

        deleted = await UpdateHistorySkill().run(
            UpdateHistoryArgs(action="delete_session", session_id="s1", confirm=True),
            ctx,
        )
        assert deleted.ok
        assert store.chats.load("s1") is None
    finally:
        await registry.close_all()


def test_sql_write_is_logged_and_drops_deleted_live_session(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr("switchboard.server.build_llm", lambda *a, **k: StaticLLM())
    app = create_app(history_runtime(tmp_path), fake_llm_config())

    with TestClient(app) as client:
        session_id = client.post(
            "/api/chat", json={"message": "你好"}
        ).json()["session_id"]
        assert session_id in app.state.sessions

        result = client.post(
            "/api/history/sql",
            json={
                "sql": f"DELETE FROM chat_sessions WHERE session_id = '{session_id}'",
                "confirm_write": True,
            },
        ).json()

        assert result["ok"] is True
        # 库里的会话没了，进程内会话也必须丢弃，避免下一条消息把它写回来。
        assert session_id not in app.state.sessions
        assert app.state.runtime.history is not None
        with app.state.runtime.history.db.connect() as conn:
            events = conn.execute(
                "SELECT actor, action, target FROM history_events ORDER BY id"
            ).fetchall()
        assert [(row["actor"], row["action"]) for row in events] == [
            ("web:sql", "sql")
        ]


async def test_history_skills_degrade_without_store(tmp_path) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    try:
        ctx = make_context(gateway, registry)
        result = await QueryHistorySkill().run(QueryHistoryArgs(kind="sessions"), ctx)
        assert not result.ok and "未启用" in result.summary
    finally:
        await registry.close_all()
