"""功能补充用例：设备档案、传输层、注册表与配置装载。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import (
    build_runtime,
    load_device_profile,
    load_devices,
    load_policy,
    load_scenes,
    load_signals,
    normalize_transport,
    validate_scenes,
)
from switchboard.devices.profile import DeviceProfile, PointSpec, parse_duration
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver, SignalConfig, empty_resolver
from switchboard.errors import (
    PolicyConfigError,
    ProfileError,
    ProtocolError,
    SettingsError,
    SignalError,
    TransportUnavailable,
)
from switchboard.estop_state import InMemoryEstopState
from switchboard.models import (
    PointKind,
    ReceiptStatus,
    TransportKind,
    WordOrder,
)
from switchboard.settings import RuntimeSettings
from switchboard.transport.base import TransportConfig
from switchboard.transport.mock import MockTransport, MockTransportFactory
from tests.support import command, make_rig


def _profile_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "board",
        "name": "测试板",
        "transport": {"kind": "mock"},
        "points": {
            "r1": {"kind": "coil", "address": 0, "dtype": "bool"},
            "dim": {
                "kind": "holding_register",
                "address": 10,
                "dtype": "uint16",
                "unit": "%",
                "min_value": 0,
                "max_value": 100,
            },
        },
    }
    base.update(overrides)
    return base


def test_profile_describe_redacts_transport_and_marks_flags() -> None:
    profile = DeviceProfile.model_validate(
        {
            "id": "board",
            "name": "测试板",
            "word_order": "little",
            "exclusive_write": False,
            "transport": {"kind": "modbus_tcp", "host": "10.1.2.3", "port": 502},
            "points": {
                "r1": {
                    "kind": "coil",
                    "address": 0,
                    "dtype": "bool",
                    "label": "灯",
                },
                "sensor": {
                    "kind": "input_register",
                    "address": 8,
                    "dtype": "uint16",
                    "label": "温度",
                    "unit": "°C",
                },
            },
        }
    )
    with_transport = profile.describe(include_transport=True)
    without_transport = profile.describe(include_transport=False)
    assert "10.1.2.3:502" in with_transport
    assert "10.1.2.3" not in without_transport
    assert "word_order=little" in without_transport
    assert "非独占写入" in without_transport
    assert "灯" in without_transport and "温度" in without_transport
    assert "只读" in without_transport.splitlines()[-1]
    assert profile.spec("sensor").display().startswith("sensor (温度) [°C]")


def test_point_spec_decode_encode_edge_cases() -> None:
    bit = PointSpec.model_validate(
        {"name": "r1", "kind": "coil", "address": 0, "dtype": "bool"}
    )
    assert bit.decode([0]) is False
    assert bit.decode([0xFFFF]) is True
    assert bit.encode(True) == [1]
    assert bit.encode(False) == [0]
    with pytest.raises(ProfileError):
        bit.encode(1)  # type: ignore[arg-type]

    wide = PointSpec.model_validate(
        {
            "name": "total",
            "kind": "holding_register",
            "address": 10,
            "dtype": "uint32",
        }
    )
    with pytest.raises(ProfileError):
        wide.decode([1])
    assert wide.register_count == 2
    assert wide.decode([0x0001, 0x0002], word_order=WordOrder.BIG) == 0x00010002
    assert wide.decode([0x0002, 0x0001], word_order=WordOrder.LITTLE) == 0x00010002
    assert wide.encode(0x00010002) == [1, 2]

    uint16 = PointSpec.model_validate(
        {"name": "u", "kind": "holding_register", "address": 0, "dtype": "uint16"}
    )
    assert uint16.decode([0x1_0005]) == 5
    with pytest.raises(ProfileError):
        uint16.encode(-1)
    with pytest.raises(ProfileError):
        uint16.encode(70000)


def test_parse_duration_accepts_timedelta_and_rejects_bad_input() -> None:
    assert parse_duration(timedelta(seconds=3)) == timedelta(seconds=3)
    assert parse_duration("1.5m") == timedelta(seconds=90)
    assert parse_duration(0.5) == timedelta(milliseconds=500)
    with pytest.raises(ValueError):
        parse_duration(True)
    with pytest.raises(ValueError):
        parse_duration(float("nan"))
    with pytest.raises(ValueError):
        parse_duration("10x")


def test_transport_config_validation_and_description() -> None:
    with pytest.raises(ValidationError):
        TransportConfig.model_validate({"kind": "modbus_tcp", "host": "10.0.0.1"})
    with pytest.raises(ValidationError):
        TransportConfig.model_validate({"kind": "modbus_rtu", "port": 502})
    with pytest.raises(ValidationError):
        TransportConfig.model_validate(
            {"kind": "modbus_tcp", "host": "h", "port": 502, "initial": {"r1": True}}
        )
    with pytest.raises(ValidationError):
        TransportConfig.model_validate({"kind": "mock", "unitid": 2})

    tcp = TransportConfig.model_validate(
        {"kind": "modbus_tcp", "host": "10.0.0.1", "port": 502, "unit_id": 3}
    )
    assert tcp.describe() == "modbus_tcp 10.0.0.1:502 unit=3"
    rtu = TransportConfig.model_validate(
        {
            "kind": "modbus_rtu",
            "serial_port": "COM3",
            "baudrate": 19200,
            "parity": "E",
            "stopbits": 2,
            "unit_id": 5,
        }
    )
    assert rtu.describe() == "modbus_rtu COM3@19200 8E2 unit=5"
    assert TransportConfig(kind=TransportKind.MOCK).describe() == "mock"


def test_normalize_transport_and_load_device_profile(tmp_path: Path) -> None:
    raw = {"kind": "modbus_rtu", "port": "/dev/ttyUSB0"}
    normalized = normalize_transport(raw)
    assert normalized["serial_port"] == "/dev/ttyUSB0"
    assert "port" not in normalized
    tcp = {"kind": "modbus_tcp", "host": "10.0.0.1", "port": 502}
    assert normalize_transport(tcp) == tcp

    path = tmp_path / "pump.yaml"
    path.write_text(
        """\
id: pump
transport: {kind: modbus_rtu, port: COM3}
points:
  r1: {kind: coil, address: 0, dtype: bool}
""",
        encoding="utf-8",
    )
    profile = load_device_profile(path)
    assert profile.id == "pump"
    assert profile.transport.serial_port == "COM3"
    assert profile.transport.port is None


def test_load_devices_rejects_missing_empty_and_duplicate(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="不存在"):
        load_devices(tmp_path / "missing")

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ProfileError, match="没有任何设备档案"):
        load_devices(empty)

    dup = tmp_path / "dup"
    dup.mkdir()
    text = """\
id: board
transport: {kind: mock}
points:
  r1: {kind: coil, address: 0, dtype: bool}
"""
    (dup / "a.yaml").write_text(text, encoding="utf-8")
    (dup / "b.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError, match="重复"):
        load_devices(dup)


def test_load_signals_and_scenes_validation(tmp_path: Path) -> None:
    _, registry, _ = make_rig()

    resolver = load_signals(tmp_path / "missing.yaml", registry)
    assert len(resolver) == 0
    assert resolver.catalog() == "（未配置信号别名表）"

    bad = tmp_path / "bad_signals.yaml"
    bad.write_text("signals: [1, 2]\n", encoding="utf-8")
    with pytest.raises(SignalError):
        load_signals(bad, registry)

    assert load_scenes(tmp_path / "missing_scenes.yaml").names() == []

    bad_scenes = tmp_path / "scenes.yaml"
    bad_scenes.write_text(
        """\
scenes:
  broken:
    label: 坏场景
    steps:
      - signal: no_such_signal
        state: true
""",
        encoding="utf-8",
    )
    scenes = load_scenes(bad_scenes)
    with pytest.raises(ProfileError, match="broken"):
        validate_scenes(scenes, empty_resolver(registry))

    good = tmp_path / "good_scenes.yaml"
    good.write_text(
        """\
scenes:
  good:
    label: 好场景
    steps:
      - signal: light
        state: false
""",
        encoding="utf-8",
    )
    signals = tmp_path / "signals.yaml"
    signals.write_text(
        """\
signals:
  light: {device: board, point: r1}
""",
        encoding="utf-8",
    )
    validate_scenes(load_scenes(good), load_signals(signals, registry))


def test_load_policy_missing_and_invalid(tmp_path: Path) -> None:
    assert load_policy(tmp_path / "missing.yaml").rules == []
    bad = tmp_path / "policy.yaml"
    bad.write_text("rules: [\n", encoding="utf-8")
    with pytest.raises(PolicyConfigError):
        load_policy(bad)


def test_build_runtime_rejects_short_confirm_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SWITCHBOARD_CONFIRM_SECRET", "too-short")
    with pytest.raises(SettingsError, match="SWITCHBOARD_CONFIRM_SECRET"):
        build_runtime(
            "config",
            factory=MockTransportFactory(),
            settings=RuntimeSettings(),
        )


async def test_device_registry_build_mismatch_and_connect_errors() -> None:
    profile = DeviceProfile.model_validate(_profile_dict())
    with pytest.raises(ProfileError, match="不一致"):
        DeviceRegistry.build({"other": profile}, MockTransportFactory())

    factory = MockTransportFactory()
    registry = DeviceRegistry.build({"board": profile}, factory)
    assert registry.ids() == ["board"]
    assert "board" in registry and len(registry) == 1
    assert "测试板" in registry.describe(include_transport=False)

    factory.created[0].offline = True
    results = await registry.connect_all()
    assert results["board"] and "离线" in results["board"]
    assert not registry.get("board").connected
    await registry.close_all()


async def test_device_probe_true_then_false_when_transport_offline() -> None:
    _, registry, factory = make_rig()
    await registry.connect_all()
    device = registry.get("board")
    assert await device.probe() is True
    factory.created[0].offline = True
    assert await device.probe() is False


async def test_mock_transport_fault_injection_and_span_bounds() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    transport = factory.created[0]

    transport.fail_next_write = True
    receipt = await gateway.write(command("r1", True))
    assert receipt.status is ReceiptStatus.VERIFY_MISMATCH
    assert len(transport.write_log) == 1
    assert transport.fail_next_write is False
    assert await transport.read(PointKind.COIL, 0, 1) == [0]

    transport.seed_register(PointKind.HOLDING_REGISTER, 10, 42)
    assert await transport.read(PointKind.HOLDING_REGISTER, 10, 1) == [42]
    with pytest.raises(ProtocolError, match="非法数据地址"):
        await transport.read(PointKind.COIL, 100, 1)

    transport.exception_code = 5
    with pytest.raises(ProtocolError, match="异常码 5"):
        await transport.read(PointKind.COIL, 0, 1)
    transport.exception_code = None
    transport.offline = True
    with pytest.raises(TransportUnavailable):
        await transport.connect()


async def test_mock_transport_connect_write_read_and_close() -> None:
    transport = MockTransport(TransportConfig(kind=TransportKind.MOCK))
    assert not transport.connected
    await transport.connect()
    assert transport.connected
    await transport.connect()  # 幂等
    transport.define_span(PointKind.COIL, 0, 2)
    await transport.write(PointKind.COIL, 0, [1, 0])
    assert await transport.read(PointKind.COIL, 0, 2) == [1, 0]
    transport.seed_words(PointKind.COIL, 1, [1])
    assert await transport.read(PointKind.COIL, 0, 2) == [1, 1]
    transport.link_feedback(
        PointKind.COIL, 0, PointKind.DISCRETE_INPUT, 4
    )
    await transport.write(PointKind.COIL, 0, [0])
    assert await transport.read(PointKind.DISCRETE_INPUT, 4, 1) == [0]
    await transport.write(PointKind.COIL, 0, [1])
    assert await transport.read(PointKind.DISCRETE_INPUT, 4, 1) == [1]
    # 寄存器设定值 → 实际开度反馈；seed_words(follow=True) 同样联动
    transport.link_feedback(
        PointKind.HOLDING_REGISTER, 10, PointKind.INPUT_REGISTER, 0
    )
    await transport.write(PointKind.HOLDING_REGISTER, 10, [42])
    assert await transport.read(PointKind.INPUT_REGISTER, 0, 1) == [42]
    transport.seed_words(PointKind.HOLDING_REGISTER, 10, [77], follow=True)
    assert await transport.read(PointKind.INPUT_REGISTER, 0, 1) == [77]
    transport.seed_words(PointKind.HOLDING_REGISTER, 10, [88])
    assert await transport.read(PointKind.HOLDING_REGISTER, 10, 1) == [88]
    assert await transport.read(PointKind.INPUT_REGISTER, 0, 1) == [77]
    await transport.close()
    assert not transport.connected
    with pytest.raises(TransportUnavailable):
        await transport.read(PointKind.COIL, 0, 1)


def test_resolver_helpers_alias_catalog_and_empty_resolver() -> None:
    _, registry, _ = make_rig()
    resolver = DeviceResolver(
        SignalConfig.model_validate(
            {
                "signals": {
                    "main_light": {
                        "device": "board",
                        "point": "r1",
                        "label": "主灯",
                        "aliases": ["客厅灯"],
                    },
                    "gate_state": {
                        "device": "board",
                        "point": "gate",
                        "label": "总闸",
                    },
                }
            }
        ),
        registry,
    )
    assert len(resolver) == 2
    assert [binding.name for binding in resolver] == ["gate_state", "main_light"]
    assert [binding.name for binding in resolver.bindings()] == [
        "gate_state",
        "main_light",
    ]
    assert [binding.name for binding in resolver.for_device("board")] == [
        "gate_state",
        "main_light",
    ]
    assert resolver.for_device("other") == []
    assert "客厅灯" in resolver and "missing" not in resolver
    assert resolver.binding("客厅灯").point == "r1"

    catalog = resolver.catalog()
    assert "main_light" in catalog and "也叫 客厅灯" in catalog
    assert "gate_state（总闸）：只读" in catalog

    empty = empty_resolver(registry)
    assert len(empty) == 0
    with pytest.raises(SignalError, match="没有叫"):
        empty.resolve("main_light")


def test_inmemory_estop_state_latch_and_reset() -> None:
    state = InMemoryEstopState()
    initial = state.snapshot()
    assert initial.halted is False and initial.generation == 0
    assert initial.estop_at is None

    moment = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    first = state.latch(moment)
    assert first.halted is True and first.generation == 1
    assert first.estop_at == moment
    second = state.latch(moment + timedelta(seconds=1))
    assert second.generation == 2
    reset = state.reset()
    assert reset.halted is False and reset.generation == 2
    assert reset.estop_at == moment + timedelta(seconds=1)

