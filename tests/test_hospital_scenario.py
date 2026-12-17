"""医院机房场景接入 harness 的回归（真实 config/ 目录 + Mock 传输层）。

覆盖：机房信号解析、阀位量程规则、设备启停确认、场景批量执行、急停覆盖、
逐台用电设备的可写点范围。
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
from switchboard.skills.builtin.switch import (
    SetLevelArgs,
    SetLevelSkill,
    SetValueArgs,
    SetValueSkill,
)
from switchboard.transport.mock import MockTransport, MockTransportFactory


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
        "boiler_1_run": ("heating_plant", "boiler_1_run"),
        "dhw_low_zone_pump_enable": ("dhw_plant", "dhw_low_zone_pump_enable"),
        "water_low_zone_pump_1_run": ("water_pump_room", "water_low_zone_pump_1_run"),
        "oxygen_pump_run": ("medical_gas_plant", "oxygen_pump_run"),
        "main_breaker_run": ("power_distribution_room", "main_breaker_run"),
        "air_valve_1_setpoint": ("fresh_air_plant", "air_valve_1_setpoint"),
        "hx_1_valve_setpoint": ("heat_exchanger_plant", "hx_1_valve_setpoint"),
        "fresh_air_unit_1_temp_setpoint": (
            "fresh_air_plant",
            "fresh_air_unit_1_temp_setpoint",
        ),
        "diffuser_1_direction_setpoint": (
            "fresh_air_plant",
            "diffuser_1_direction_setpoint",
        ),
    }
    for signal, (device_id, point) in cases.items():
        device, spec = rt.resolver.resolve(signal)
        assert (device.id, spec.name) == (device_id, point), signal


def test_only_electrical_devices_are_modelled() -> None:
    """传感器数值点不再存在；每台设备只保留启停/运行/故障（带设定量的另加设定点）。"""
    rt = _runtime()
    total = 0
    for device in rt.registry.all():
        names = set(device.profile.points)
        assert device.profile.groups, f"{device.id} 必须声明分组"
        for point in names:
            role = point.rsplit("_", 1)[-1]
            assert role not in {"temp", "pressure", "flow", "count"}, f"疑似传感器点: {point}"
        total += len(names)
    assert total == 185
    # 配电房保留 3 个只读监测点（kW / V / A），专供右侧「实时用电」折线图。
    power = rt.registry.get("power_distribution_room")
    for point in (
        "power_monitor_power_total",
        "power_monitor_voltage_l_n",
        "power_monitor_current_a",
    ):
        assert power.spec(point).effective_writable is False
    device = rt.registry.get("heating_plant")
    assert {
        "boiler_1_enable",
        "boiler_1_run",
        "boiler_1_fault",
        "boiler_4_enable",
        "circulator_3_enable",
        "steam_gen_3_enable",
    } <= set(device.profile.points)


def test_power_and_gas_rooms_are_controllable_per_unit() -> None:
    rt = _runtime()
    power = rt.registry.get("power_distribution_room")
    assert {
        "hv_cabinet_1_enable",
        "lv_cabinet_2_enable",
        "transformer_1_enable",
        "ups_2_enable",
        "main_breaker_enable",
    } <= {spec.name for spec in power.profile.writable_points()}
    gas = rt.registry.get("medical_gas_plant")
    assert {
        "oxygen_pump_enable",
        "vacuum_pump_enable",
        "compressed_air_pump_enable",
    } <= {spec.name for spec in gas.profile.writable_points()}


async def test_room_valve_setpoint_goes_through_range_policy() -> None:
    rt = _runtime()
    await rt.registry.connect_all()

    rejected = await rt.gateway.write(
        DeviceCommand(
            device_id="heat_exchanger_plant",
            point="hx_1_valve_setpoint",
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
            point="hx_1_valve_setpoint",
            value=50,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert applied.status is ReceiptStatus.APPLIED
    reading = await rt.gateway.read("heat_exchanger_plant", "hx_1_valve_setpoint")
    assert float(reading.value) == 50.0


async def test_pump_start_requires_confirm_then_applies() -> None:
    rt = _runtime()
    await rt.registry.connect_all()

    command = DeviceCommand(
        device_id="dhw_plant", point="dhw_low_zone_pump_enable", value=False, actor="test"
    )
    pending = await rt.gateway.write(command, risk=RiskLevel.LOW)

    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision is not None and pending.decision.rule_id == "CF-dhw"
    assert pending.decision.confirm_token

    applied = await rt.gateway.confirm(command, pending.decision.confirm_token)
    assert applied.status is ReceiptStatus.APPLIED
    reading = await rt.gateway.read("dhw_plant", "dhw_low_zone_pump_enable")
    assert reading.value is False


async def test_mock_enable_write_updates_run_feedback() -> None:
    """mock 模拟运行反馈：关掉设备后 `_run` 随访翻转，页面运行台数才会变。"""
    rt = _runtime()
    await rt.registry.connect_all()

    applied = await rt.gateway.write(
        DeviceCommand(
            device_id="fresh_air_plant",
            point="fresh_air_unit_1_enable",
            value=False,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert applied.status is ReceiptStatus.APPLIED
    run = await rt.gateway.read("fresh_air_plant", "fresh_air_unit_1_run")
    assert run.value is False
    assert rt.shadow.get("fresh_air_plant", "fresh_air_unit_1_run").value is False

    # 写失败（继电器没吸合）时反馈不能跟着变。
    device = rt.registry.get("fresh_air_plant")
    assert isinstance(device.transport, MockTransport)
    device.transport.fail_next_write = True
    mismatched = await rt.gateway.write(
        DeviceCommand(
            device_id="fresh_air_plant",
            point="fresh_air_unit_2_enable",
            value=False,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert mismatched.status is ReceiptStatus.VERIFY_MISMATCH
    run2 = await rt.gateway.read("fresh_air_plant", "fresh_air_unit_2_run")
    assert run2.value is True


async def test_mock_estop_zeroes_enable_and_run_feedback() -> None:
    rt = _runtime()
    await rt.registry.connect_all()
    await rt.gateway.emergency_stop(actor="test-estop")
    run = await rt.gateway.read("fresh_air_plant", "fresh_air_unit_1_run")
    assert run.value is False


async def test_power_room_breaker_requires_confirm() -> None:
    rt = _runtime()
    await rt.registry.connect_all()

    command = DeviceCommand(
        device_id="power_distribution_room",
        point="main_breaker_enable",
        value=False,
        actor="test",
    )
    pending = await rt.gateway.write(command, risk=RiskLevel.LOW)
    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision is not None and pending.decision.rule_id == "CF-power"


async def test_scene_outpatient_day_applies_in_one_batch() -> None:
    rt = _runtime()
    await rt.registry.connect_all()
    # 直接预置 Mock 寄存器（与 qa_suite 的 setup 一致），避免触发 1s 变位间隔
    device = rt.registry.get("fresh_air_plant")
    seeds = [
        ("fresh_air_unit_1_enable", False),
        ("fresh_air_unit_2_enable", False),
        ("diffuser_1_enable", False),
        ("diffuser_2_enable", False),
        ("air_valve_1_setpoint", 10),
        ("air_valve_2_setpoint", 10),
        ("diffuser_1_airflow_setpoint", 10),
        ("diffuser_2_airflow_setpoint", 10),
    ]
    for point, value in seeds:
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
    assert result.data["applied"] == 8
    unit1 = await rt.gateway.read("fresh_air_plant", "fresh_air_unit_1_enable")
    diffuser1 = await rt.gateway.read("fresh_air_plant", "diffuser_1_enable")
    valve = await rt.gateway.read("fresh_air_plant", "air_valve_1_setpoint")
    airflow = await rt.gateway.read("fresh_air_plant", "diffuser_1_airflow_setpoint")
    assert unit1.value is True
    assert diffuser1.value is True
    assert float(valve.value) == 80.0
    assert float(airflow.value) == 80.0


async def test_estop_covers_room_outputs_and_zeroes_valves() -> None:
    rt = _runtime()
    await rt.registry.connect_all()
    applied = await rt.gateway.write(
        DeviceCommand(
            device_id="fresh_air_plant",
            point="air_valve_1_setpoint",
            value=80,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert applied.status is ReceiptStatus.APPLIED

    receipts = await rt.gateway.emergency_stop(actor="test-estop")

    assert receipts and all(receipt.ok for receipt in receipts)
    points = {(receipt.device_id, receipt.point) for receipt in receipts}
    assert ("fresh_air_plant", "air_valve_1_setpoint") in points
    assert ("heating_plant", "boiler_1_enable") in points
    assert ("dhw_plant", "dhw_low_zone_pump_enable") in points
    assert ("power_distribution_room", "main_breaker_enable") in points
    assert ("medical_gas_plant", "oxygen_pump_enable") in points
    assert not any(point.endswith("_temp_setpoint") for _, point in points)
    assert not any(point.endswith("_direction_setpoint") for _, point in points)
    valve = await rt.gateway.read("fresh_air_plant", "air_valve_1_setpoint")
    assert float(valve.value) == 0.0


async def test_mock_valve_setpoint_updates_opening_feedback() -> None:
    """mock 模拟实际开度反馈：写板换阀开度设定后 `_opening` 同步，急停归零。"""
    rt = _runtime()
    await rt.registry.connect_all()

    applied = await rt.gateway.write(
        DeviceCommand(
            device_id="heat_exchanger_plant",
            point="hx_1_valve_setpoint",
            value=25,
            actor="test",
        ),
        risk=RiskLevel.LOW,
    )
    assert applied.status is ReceiptStatus.APPLIED
    opening = await rt.gateway.read("heat_exchanger_plant", "hx_1_valve_opening")
    assert opening.value == 25

    await rt.gateway.emergency_stop(actor="test-estop")
    opening = await rt.gateway.read("heat_exchanger_plant", "hx_1_valve_opening")
    assert opening.value == 0


async def test_set_value_skill_sets_direction_and_rejects_wrong_units() -> None:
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
    skill = SetValueSkill()

    applied = await skill.run(
        SetValueArgs(target="diffuser_1_direction_setpoint", value=90), ctx
    )
    assert applied.ok
    reading = await rt.gateway.read("fresh_air_plant", "diffuser_1_direction_setpoint")
    assert float(reading.value) == 90.0

    out_of_range = await skill.run(
        SetValueArgs(target="diffuser_1_direction_setpoint", value=400), ctx
    )
    assert not out_of_range.ok
    assert out_of_range.receipts[0].status is ReceiptStatus.REJECTED

    for signal, value in (
        ("air_valve_1_setpoint", 50),
        ("fresh_air_unit_1_temp_setpoint", 24),
        ("fresh_air_unit_1_enable", 1),
        ("diffuser_1_run", 1),
    ):
        rejected = await skill.run(SetValueArgs(target=signal, value=value), ctx)
        assert not rejected.ok, signal
        assert not rejected.receipts, signal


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
        SetLevelArgs(target="hx_1_valve_setpoint", percent=50), ctx
    )
    assert level.ok
    reading = await rt.gateway.read("heat_exchanger_plant", "hx_1_valve_setpoint")
    assert float(reading.value) == 50.0

    listed = await ListDevicesSkill().run(ListDevicesArgs(), ctx)
    assert listed.ok
    assert "heating_plant" in listed.data["devices"]
    assert "air_valve_1_setpoint" in listed.data["signals"]
    assert set(listed.data["scenes"]) == {"outpatient_day", "night_saving", "full_ventilation"}
