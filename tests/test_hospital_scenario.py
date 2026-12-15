"""医院机房场景接入 harness 的回归（真实 config/ 目录 + Mock 传输层）。

覆盖：机房信号解析、阀位量程规则、设备启停确认、场景批量执行、急停覆盖、
医用气体与配电房保持只读。
"""

from __future__ import annotations

from switchboard.config import build_runtime
from switchboard.models import DeviceCommand, ReceiptStatus, RiskLevel
from switchboard.settings import (
    AuditSettings,
    HistorySettings,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
)
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.meter import ListDevicesArgs, ListDevicesSkill
from switchboard.skills.builtin.scene import SetSceneArgs, SetSceneSkill
from switchboard.skills.builtin.switch import SetLevelArgs, SetLevelSkill
from switchboard.transport.mock import MockTransportFactory


def _runtime():
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        history=HistorySettings(enabled=False),
        server=ServerSettings(),
    )
    return build_runtime("config", factory=MockTransportFactory(), settings=settings)


def test_room_signals_resolve_to_expected_points() -> None:
    rt = _runtime()
    cases = {
        "chiller_supply_temp": ("chiller_plant", "chilled_supply_temp"),
        "heating_boiler_outlet_pressure": ("heating_plant", "boiler_outlet_pressure"),
        "water_low_zone_pressure": ("water_pump_room", "low_zone_pressure"),
        "gas_oxygen_pressure": ("medical_gas_plant", "oxygen_pressure"),
        "power_room_power_total": ("power_distribution_room", "power_total"),
        "fresh_air_valve_setpoint": ("fresh_air_plant", "fresh_air_valve_setpoint"),
        "hx_valve_opening_setpoint": ("heat_exchanger_plant", "valve_opening_setpoint"),
        "dhw_pump_enable": ("dhw_plant", "dhw_pump_enable"),
        "fresh_diffuser_direction_setpoint": (
            "fresh_air_plant",
            "diffuser_direction_setpoint",
        ),
        "power_room_main_breaker": ("power_distribution_room", "main_breaker"),
    }
    for signal, (device_id, point) in cases.items():
        device, spec = rt.resolver.resolve(signal)
        assert (device.id, spec.name) == (device_id, point), signal


def test_medical_gas_and_power_rooms_stay_readonly() -> None:
    rt = _runtime()
    for device_id in ("medical_gas_plant", "power_distribution_room"):
        device = rt.registry.get(device_id)
        assert device.profile.writable_points() == [], f"{device_id} 必须保持只读"


async def test_room_valve_setpoint_goes_through_range_policy() -> None:
    rt = _runtime()
    await rt.registry.connect_all()

    rejected = await rt.gateway.write(
        DeviceCommand(
            device_id="heat_exchanger_plant",
            point="valve_opening_setpoint",
            value=120,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert rejected.status is ReceiptStatus.REJECTED
    assert rejected.decision is not None and rejected.decision.rule_id in {"range", "R-hx-valve"}

    applied = await rt.gateway.write(
        DeviceCommand(
            device_id="heat_exchanger_plant",
            point="valve_opening_setpoint",
            value=50,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert applied.status is ReceiptStatus.APPLIED
    reading = await rt.gateway.read("heat_exchanger_plant", "valve_opening_setpoint")
    assert float(reading.value) == 50.0


async def test_pump_start_requires_confirm_then_applies() -> None:
    rt = _runtime()
    await rt.registry.connect_all()

    command = DeviceCommand(
        device_id="dhw_plant", point="dhw_pump_enable", value=False, actor="test"
    )
    pending = await rt.gateway.write(command, risk=RiskLevel.LOW)

    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision is not None and pending.decision.rule_id == "CF-dhw"
    assert pending.decision.confirm_token

    applied = await rt.gateway.confirm(command, pending.decision.confirm_token)
    assert applied.status is ReceiptStatus.APPLIED
    reading = await rt.gateway.read("dhw_plant", "dhw_pump_enable")
    assert reading.value is False


async def test_scene_outpatient_day_applies_in_one_batch() -> None:
    rt = _runtime()
    await rt.registry.connect_all()
    # 直接预置 Mock 寄存器（与 qa_suite 的 setup 一致），避免触发 1s 变位间隔
    device = rt.registry.get("fresh_air_plant")
    for point, value in (
        ("supply_fan_enable", False),
        ("diffuser_enable", False),
        ("fresh_air_valve_setpoint", 10),
        ("diffuser_airflow_setpoint", 10),
    ):
        spec = device.spec(point)
        transport = device.transport
        transport.seed_words(spec.kind, spec.address, spec.encode(value))
        await rt.gateway.read("fresh_air_plant", point)

    ctx = SkillContext(
        rt.gateway,
        rt.shadow,
        rt.registry,
        rt.resolver,
        scenes=rt.scenes,
        session_id="test",
    )
    result = await SetSceneSkill().run(SetSceneArgs(scene="outpatient_day"), ctx)

    assert result.ok
    assert result.data["applied"] == 4
    fan = await rt.gateway.read("fresh_air_plant", "supply_fan_enable")
    valve = await rt.gateway.read("fresh_air_plant", "fresh_air_valve_setpoint")
    airflow = await rt.gateway.read("fresh_air_plant", "diffuser_airflow_setpoint")
    assert fan.value is True
    assert float(valve.value) == 80.0
    assert float(airflow.value) == 80.0


async def test_estop_covers_room_outputs_and_zeroes_valves() -> None:
    rt = _runtime()
    await rt.registry.connect_all()
    applied = await rt.gateway.write(
        DeviceCommand(
            device_id="fresh_air_plant",
            point="fresh_air_valve_setpoint",
            value=80,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert applied.status is ReceiptStatus.APPLIED

    receipts = await rt.gateway.emergency_stop(actor="test-estop")

    assert receipts and all(receipt.ok for receipt in receipts)
    points = {(receipt.device_id, receipt.point) for receipt in receipts}
    assert ("fresh_air_plant", "fresh_air_valve_setpoint") in points
    assert ("heating_plant", "boiler_enable") in points
    assert ("dhw_plant", "dhw_pump_enable") in points
    assert not any(device == "medical_gas_plant" for device, _ in points)
    assert not any(device == "power_distribution_room" for device, _ in points)
    valve = await rt.gateway.read("fresh_air_plant", "fresh_air_valve_setpoint")
    assert float(valve.value) == 0.0


async def test_skills_can_read_room_signals_and_set_level() -> None:
    rt = _runtime()
    await rt.registry.connect_all()
    ctx = SkillContext(
        rt.gateway,
        rt.shadow,
        rt.registry,
        rt.resolver,
        scenes=rt.scenes,
        session_id="test",
    )

    level = await SetLevelSkill().run(
        SetLevelArgs(target="hx_valve_opening_setpoint", percent=50), ctx
    )
    assert level.ok
    reading = await rt.gateway.read("heat_exchanger_plant", "valve_opening_setpoint")
    assert float(reading.value) == 50.0

    listed = await ListDevicesSkill().run(ListDevicesArgs(), ctx)
    assert listed.ok
    assert "heating_plant" in listed.data["devices"]
    assert "fresh_air_valve_setpoint" in listed.data["signals"]
    assert set(listed.data["scenes"]) == {"outpatient_day", "night_saving", "full_ventilation"}

