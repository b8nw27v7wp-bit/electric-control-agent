"""全量 code review 中优先级（runtime 部分）回归测试。

覆盖：历史 SQL 禁用词、SSE 订阅泄漏、历史坏行容错、遥测事务/采样迁移/
周期清理、天气载荷与配置有限性、Open-Meteo HTTP 适配、影子状态 forget/
capacity、poller 隔离与自愈、传输层位区写值与 Mock 读上限、RTU 释放。
"""

from __future__ import annotations

import asyncio
import gc
import sqlite3
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from support import make_rig

from switchboard.errors import WeatherError
from switchboard.history import (
    HistoryError,
    HistoryStore,
    TelemetryStore,
    classify_sql,
    forbidden_reason,
)
from switchboard.models import (
    PointKind,
    PointReading,
    Quality,
    TransportKind,
    utcnow,
)
from switchboard.state.poller import StatePoller
from switchboard.state.shadow import ChangeEvent, ShadowState
from switchboard.state.stream import ShadowBroadcaster
from switchboard.transport._modbus import _check_write_request
from switchboard.transport.base import TransportConfig
from switchboard.transport.mock import MockTransport
from switchboard.transport.modbus_rtu import ModbusRtuTransport, SerialBusPool
from switchboard.weather.config import WeatherConfig, load_weather_config
from switchboard.weather.service import (
    OpenMeteoWeatherProvider,
    parse_open_meteo,
)

NOW = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- #
# SQL 控制台：quoted identifier / schema 前缀绕过
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "sql",
    [
        'PRAGMA "writable_schema"=1',
        "PRAGMA [writable_schema]=1",
        "PRAGMA `writable_schema`=1",
        "PRAGMA 'writable_schema'=1",
        "PRAGMA temp.writable_schema=1",
        'PRAGMA "temp".writable_schema=1',
        'PRAGMA temp."writable_schema"=1',
        "SELECT 1; PRAGMA [temp].[writable_schema]=1",
    ],
)
def test_forbidden_writable_schema_cannot_be_quoted_around(sql: str) -> None:
    assert forbidden_reason(sql) is not None
    assert classify_sql(sql) == "write"


def test_sql_guard_still_allows_legit_reads_and_quoted_table_names() -> None:
    assert forbidden_reason('SELECT "ATTACH" FROM chat_sessions') is None
    assert forbidden_reason("SELECT 'PRAGMA writable_schema=1' AS text") is None
    assert forbidden_reason("-- PRAGMA writable_schema=1\nSELECT 1") is None
    assert classify_sql('PRAGMA "journal_mode"') == "read"
    assert classify_sql("PRAGMA `table_info`(chat_sessions)") == "read"
    assert classify_sql('PRAGMA "cache_size"') == "read"
    assert classify_sql('PRAGMA "journal_mode"=WAL') == "write"


# --------------------------------------------------------------------------- #
# SSE：未迭代/早断开不能泄漏订阅队列
# --------------------------------------------------------------------------- #


async def test_stream_aclose_without_iteration_unregisters() -> None:
    broadcaster = ShadowBroadcaster(ShadowState())
    stream = broadcaster.stream()
    assert broadcaster.subscribers == 1
    await stream.aclose()
    assert broadcaster.subscribers == 0


async def test_stream_gc_without_iteration_unregisters() -> None:
    broadcaster = ShadowBroadcaster(ShadowState())
    stream = broadcaster.stream()
    assert broadcaster.subscribers == 1
    del stream
    gc.collect()
    assert broadcaster.subscribers == 0


async def test_frames_disconnect_before_inner_iteration_unregisters() -> None:
    broadcaster = ShadowBroadcaster(ShadowState())

    async def frames():
        changes = broadcaster.stream()
        yield "hello"
        yield "snapshot"
        async for change in changes:
            yield change

    frames_iter = frames()
    assert await anext(frames_iter) == "hello"
    assert broadcaster.subscribers == 1
    await frames_iter.aclose()
    gc.collect()
    assert broadcaster.subscribers == 0
    broadcaster.close()


# --------------------------------------------------------------------------- #
# 历史：坏行容错
# --------------------------------------------------------------------------- #


def test_totals_bad_row_falls_back_to_zero(tmp_path) -> None:
    store = HistoryStore(tmp_path)
    with store.db.connect() as conn:
        conn.execute(
            "UPDATE telemetry_totals SET peak_at = ?, energy_kwh = 1.5 WHERE id = 1",
            ("not-a-date",),
        )
    reloaded = TelemetryStore(store.db)
    assert reloaded.totals.energy_kwh == 0.0
    assert reloaded.totals.peak_at is None

    with store.db.connect() as conn:
        conn.execute(
            "UPDATE telemetry_totals SET peak_at = NULL, energy_kwh = 'oops' WHERE id = 1"
        )
    assert TelemetryStore(store.db).totals.energy_kwh == 0.0


def test_list_sessions_skips_corrupt_timestamp_row(tmp_path) -> None:
    chats = HistoryStore(tmp_path).chats
    chats.append_turn("ok", user_text="好", reply_text="收到")
    chats.append_turn("bad", user_text="坏", reply_text="坏")
    with chats.db.connect() as conn:
        conn.execute(
            "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?",
            ("not-a-timestamp", "bad"),
        )
    listed = chats.list_sessions()
    assert [item.session_id for item in listed] == ["ok"]


# --------------------------------------------------------------------------- #
# 遥测：同毫秒不覆盖、失败回滚、周期清理、旧库迁移
# --------------------------------------------------------------------------- #


KW_PROFILE = {
    "id": "board",
    "transport": {"kind": "mock", "initial": {"power": 10.0}},
    "points": {
        "power": {
            "kind": "input_register",
            "address": 0,
            "dtype": "uint16",
            "scale": 0.1,
            "unit": "kW",
        },
    },
}


async def _kw_rig():
    gateway, registry, _ = make_rig(profile=KW_PROFILE)
    await registry.connect_all()
    await gateway.read("board", "power")
    return gateway, registry


async def test_telemetry_same_millisecond_samples_are_both_kept(tmp_path) -> None:
    gateway, registry = await _kw_rig()
    telemetry = HistoryStore(tmp_path).telemetry
    t0 = utcnow()
    first = telemetry.record(gateway.shadow, registry, now=t0)
    second = telemetry.record(gateway.shadow, registry, now=t0)
    assert first.energy_kwh == 0.0
    assert second.energy_kwh == 0.0
    assert len(telemetry.series(limit=10)) == 2


async def test_telemetry_record_failure_does_not_advance_memory(
    tmp_path, monkeypatch
) -> None:
    gateway, registry = await _kw_rig()
    telemetry = HistoryStore(tmp_path).telemetry
    t0 = utcnow()
    telemetry.record(gateway.shadow, registry, now=t0)
    before = telemetry.totals.model_dump()
    t1 = t0 + timedelta(seconds=1)

    def boom(conn, totals=None):
        raise HistoryError("磁盘满")

    monkeypatch.setattr(telemetry, "_write_totals", boom)
    with pytest.raises(HistoryError):
        telemetry.record(gateway.shadow, registry, now=t1)
    assert telemetry.totals.model_dump() == before

    monkeypatch.undo()
    after = telemetry.record(gateway.shadow, registry, now=t1)
    assert after.energy_kwh > 0


async def test_telemetry_prunes_expired_samples_periodically(tmp_path) -> None:
    gateway, registry = await _kw_rig()
    telemetry = HistoryStore(tmp_path, retention_days=7).telemetry
    now = utcnow()
    old_ms = int((now - timedelta(days=30)).timestamp() * 1000)
    with telemetry.db.connect() as conn:
        conn.execute(
            "INSERT INTO telemetry_samples"
            " (t_ms, t_iso, energy_kwh, circuits) VALUES (?, ?, 1.0, '{}')",
            (old_ms, (now - timedelta(days=30)).isoformat()),
        )
    telemetry._last_prune = now - timedelta(days=1)
    telemetry.record(gateway.shadow, registry, now=now)
    remaining = telemetry.series(limit=100)
    assert len(remaining) == 1
    assert remaining[0].t >= now - timedelta(seconds=1)


def test_old_telemetry_schema_is_migrated(tmp_path) -> None:
    db_path = tmp_path / "history.db"
    old_t = utcnow() - timedelta(days=1)
    old_ms = int(old_t.timestamp() * 1000)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE telemetry_samples (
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
        "INSERT INTO telemetry_samples"
        " (t_ms, t_iso, energy_kwh, circuits) VALUES (?, ?, 1.0, '{}')",
        (old_ms, old_t.isoformat()),
    )
    conn.commit()
    conn.close()

    store = HistoryStore(tmp_path)
    dup_ms = old_ms + 1000
    with store.db.connect() as db:
        columns = {
            row["name"] for row in db.execute("PRAGMA table_info(telemetry_samples)")
        }
        rows = db.execute("SELECT t_ms, energy_kwh FROM telemetry_samples").fetchall()
        # 同毫秒两条现在都能保留
        for _ in range(2):
            db.execute(
                "INSERT INTO telemetry_samples"
                " (t_ms, t_iso, energy_kwh, circuits) VALUES (?, ?, 2.0, '{}')",
                (dup_ms, old_t.isoformat()),
            )
    assert "id" in columns
    assert [(row["t_ms"], row["energy_kwh"]) for row in rows] == [(old_ms, 1.0)]
    assert len(store.telemetry.series(limit=10)) == 3


# --------------------------------------------------------------------------- #
# 天气：weather_code 有限整数、配置有限性、Open-Meteo HTTP 路径
# --------------------------------------------------------------------------- #


def _weather_payload(code: Any = 1) -> dict[str, Any]:
    return {
        "current": {
            "temperature_2m": 27.4,
            "relative_humidity_2m": 68,
            "apparent_temperature": 30.1,
            "weather_code": code,
        },
        "daily": {
            "time": ["2026-12-15"],
            "temperature_2m_max": [33.2],
            "temperature_2m_min": [23.8],
        },
    }


def _open_meteo_config() -> WeatherConfig:
    config = load_weather_config("config/weather.yaml")
    assert config is not None
    return config


@pytest.mark.parametrize("code", [float("nan"), float("inf"), 1.9, True, "1"])
def test_parse_open_meteo_rejects_non_finite_or_fractional_code(code: Any) -> None:
    with pytest.raises(WeatherError):
        parse_open_meteo(_weather_payload(code), _open_meteo_config(), now=NOW)


def test_parse_open_meteo_accepts_integral_float_code() -> None:
    snapshot = parse_open_meteo(_weather_payload(1.0), _open_meteo_config(), now=NOW)
    assert snapshot.weather_code == 1


def test_mock_weather_nan_rejected_at_load(tmp_path) -> None:
    raw = yaml.safe_load(Path("config/weather.yaml").read_text(encoding="utf-8"))
    raw["provider"] = {"kind": "mock", "mock": {"temperature_c": float("nan")}}
    path = tmp_path / "weather.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    with pytest.raises(WeatherError):
        load_weather_config(path)

    with pytest.raises(ValidationError):
        WeatherConfig.model_validate(
            {
                **raw,
                "provider": {
                    "kind": "mock",
                    "mock": {"temperature_c": 25.0, "humidity_percent": float("nan")},
                },
            }
        )


class _FakeResponse:
    def __init__(self, payload: Any = None, *, error: str | None = None) -> None:
        self._payload = payload
        self._error = error

    def raise_for_status(self) -> None:
        if self._error:
            raise RuntimeError(self._error)

    def json(self) -> Any:
        return self._payload


class _FakeAsyncClient:
    response: _FakeResponse = _FakeResponse(_weather_payload())
    error: BaseException | None = None
    last_params: dict[str, Any] | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def get(self, url: str, *, params: dict[str, Any]) -> _FakeResponse:
        type(self).last_params = params
        if type(self).error is not None:
            raise type(self).error  # type: ignore[misc]
        return type(self).response


async def test_open_meteo_fetch_success(monkeypatch) -> None:
    import httpx

    _FakeAsyncClient.response = _FakeResponse(_weather_payload())
    _FakeAsyncClient.error = None
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    snapshot = await OpenMeteoWeatherProvider().fetch(_open_meteo_config(), NOW)
    assert snapshot.temperature_c == 27.4
    assert snapshot.weather_code == 1
    assert _FakeAsyncClient.last_params is not None
    assert _FakeAsyncClient.last_params["timezone"] == "Asia/Shanghai"


async def test_open_meteo_fetch_http_error_and_timeout_normalized(monkeypatch) -> None:
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    _FakeAsyncClient.response = _FakeResponse(error="500 Server Error")
    _FakeAsyncClient.error = None
    with pytest.raises(WeatherError, match="访问 Open-Meteo 失败"):
        await OpenMeteoWeatherProvider().fetch(_open_meteo_config(), NOW)

    _FakeAsyncClient.error = TimeoutError("timed out")
    with pytest.raises(WeatherError, match="访问 Open-Meteo 失败"):
        await OpenMeteoWeatherProvider().fetch(_open_meteo_config(), NOW)
    _FakeAsyncClient.error = None


# --------------------------------------------------------------------------- #
# 影子状态：capacity、forget 通知；poller 隔离与自愈
# --------------------------------------------------------------------------- #


def test_shadow_capacity_must_be_positive() -> None:
    with pytest.raises(ValueError):
        ShadowState(capacity=0)
    with pytest.raises(ValueError):
        ShadowState(capacity=-1)


def test_shadow_forget_notifies_listeners_with_removed_event() -> None:
    shadow = ShadowState()
    events: list[ChangeEvent] = []
    shadow.add_listener(events.append)
    shadow.update(PointReading(device_id="board", point="r1", value=True))
    shadow.update(PointReading(device_id="other", point="r9", value=1))
    events.clear()

    shadow.forget("board")

    assert len(events) == 1
    event = events[0]
    assert event.device_id == "board" and event.point == "r1"
    assert event.removed is True
    assert event.previous is not None
    assert event.current.quality is Quality.ERROR
    assert event.current.error == "forgotten"
    assert shadow.get("board", "r1") is None
    assert shadow.get("other", "r9") is not None


class _NonProtocolGateway:
    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()

    async def read(self, device_id: str, point: str) -> PointReading:
        self.calls[point] += 1
        if point == "bad":
            raise ValueError("单点配置错误")
        return PointReading(device_id=device_id, point=point, value=0)


async def test_poller_isolates_non_protocol_exception_to_point() -> None:
    gateway = _NonProtocolGateway()
    now = [0.0]
    poller = StatePoller(
        gateway,  # type: ignore[arg-type]
        [("dev", "bad"), ("dev", "good")],
        interval_s=1.0,
        max_consecutive_errors=2,
        clock=lambda: now[0],
    )
    await poller._tick()
    now[0] = 2.0
    await poller._tick()
    now[0] = 3.0
    await poller._tick()

    assert gateway.calls["bad"] == 2
    assert gateway.calls["good"] == 3


async def test_poller_run_survives_unexpected_tick_exception() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    poller = StatePoller(gateway, [("board", "r1")], interval_s=0.01)
    original = poller._tick
    calls = 0

    async def flaky() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("意外异常")
        await original()

    poller._tick = flaky  # type: ignore[method-assign]
    await poller.start()
    await asyncio.sleep(0.06)
    running = poller.running
    await poller.stop()

    assert running
    assert calls >= 2
    assert poller.ticks >= 1


# --------------------------------------------------------------------------- #
# 传输层
# --------------------------------------------------------------------------- #


def test_bit_region_write_only_accepts_zero_or_one() -> None:
    _check_write_request(PointKind.COIL, [0, 1])
    _check_write_request(PointKind.COIL, [True, False])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        _check_write_request(PointKind.COIL, [2])
    with pytest.raises(ValueError):
        _check_write_request(PointKind.DISCRETE_INPUT, [0])
    with pytest.raises(ValueError):
        _check_write_request(PointKind.HOLDING_REGISTER, [True])  # type: ignore[list-item]


async def test_mock_read_enforces_protocol_frame_limits() -> None:
    transport = MockTransport(TransportConfig(kind=TransportKind.MOCK))
    await transport.connect()
    with pytest.raises(ValueError):
        await transport.read(PointKind.COIL, 0, 2001)
    with pytest.raises(ValueError):
        await transport.read(PointKind.HOLDING_REGISTER, 0, 126)
    assert await transport.read(PointKind.COIL, 0, 2000) == [0] * 2000
    assert await transport.read(PointKind.HOLDING_REGISTER, 0, 125) == [0] * 125


async def test_rtu_release_stale_bus_does_not_remove_new_bus() -> None:
    pool = SerialBusPool()
    config = TransportConfig(kind=TransportKind.MODBUS_RTU, serial_port="COM9")
    old_transport = ModbusRtuTransport(config, lambda: object(), pool)
    old_bus = old_transport._bus
    assert old_bus is not None

    pool.close_all()
    new_bus = pool.acquire(config)
    assert len(pool) == 1
    assert pool._port_key["COM9"] == new_bus.key

    pool.release(old_bus)

    assert len(pool) == 1
    assert pool._buses[new_bus.key] is new_bus
    assert pool._port_key["COM9"] == new_bus.key

    pool.release(new_bus)
    assert len(pool) == 0
    assert "COM9" not in pool._port_key
