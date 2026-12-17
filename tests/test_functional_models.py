"""功能补充用例：核心领域模型的校验与派生语义。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from switchboard.models import (
    DataType,
    DeviceCommand,
    PointKind,
    PointReading,
    PolicyDecision,
    PolicyVerdict,
    Quality,
    ReceiptStatus,
    RiskLevel,
    Scene,
    SceneConfig,
    SceneStep,
    SkillResult,
    WordOrder,
    finite_or_none,
)

NOW = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)


def test_point_kind_and_dtype_capabilities() -> None:
    assert PointKind.COIL.is_bit
    assert PointKind.DISCRETE_INPUT.is_bit
    assert not PointKind.HOLDING_REGISTER.is_bit
    assert not PointKind.INPUT_REGISTER.is_bit

    assert PointKind.COIL.default_writable
    assert PointKind.HOLDING_REGISTER.default_writable
    assert not PointKind.DISCRETE_INPUT.default_writable
    assert not PointKind.INPUT_REGISTER.default_writable

    assert DataType.BOOL.register_count == 1
    assert DataType.INT16.register_count == 1
    assert DataType.UINT16.register_count == 1
    assert DataType.INT32.register_count == 2
    assert DataType.UINT32.register_count == 2
    assert DataType.FLOAT32.register_count == 2


def test_risk_level_ordering_and_labels() -> None:
    assert RiskLevel.READ < RiskLevel.LOW < RiskLevel.MEDIUM < RiskLevel.HIGH
    assert RiskLevel.READ.label == "只读"
    assert RiskLevel.LOW.label == "低风险"
    assert RiskLevel.MEDIUM.label == "中风险"
    assert RiskLevel.HIGH.label == "高风险"
    assert WordOrder.BIG.value == "big"
    assert WordOrder.LITTLE.value == "little"


def test_finite_or_none_filters_nonfinite_values() -> None:
    assert finite_or_none(float("nan")) is None
    assert finite_or_none(float("inf")) is None
    assert finite_or_none(float("-inf")) is None
    assert finite_or_none(None) is None
    assert finite_or_none(True) is True
    assert finite_or_none(42) == 42
    assert finite_or_none(1.5) == 1.5


def test_point_reading_quality_age_and_serialization() -> None:
    reading = PointReading(
        device_id="board",
        point="dim",
        value=50,
        unit="%",
        read_at=NOW - timedelta(seconds=5),
        read_mono=123.4,
        quality=Quality.GOOD,
    )
    assert reading.age(NOW) == timedelta(seconds=5)
    aged = reading.with_quality(Quality.STALE)
    assert aged.quality is Quality.STALE
    assert reading.quality is Quality.GOOD
    assert aged.value == 50 and aged.device_id == "board"

    dumped = reading.model_dump()
    assert "read_mono" not in dumped
    assert dumped["unit"] == "%"
    with pytest.raises(ValidationError):
        reading.value = 60  # type: ignore[misc]


def test_device_command_validation_fingerprint_and_immutability() -> None:
    for bad in ("on", b"1", float("nan"), float("inf"), -float("inf"), 10**400):
        with pytest.raises((ValidationError, ValueError)):
            DeviceCommand(
                device_id="board", point="r1", value=bad, actor="test"  # type: ignore[arg-type]
            )

    first = DeviceCommand(device_id="board", point="r1", value=True, actor="test")
    same = DeviceCommand(device_id="board", point="r1", value=True, actor="other")
    changed = DeviceCommand(device_id="board", point="r1", value=False, actor="test")
    assert first.fingerprint() == same.fingerprint()
    assert first.fingerprint() != changed.fingerprint()
    assert DeviceCommand(
        device_id="board", point="dim", value=12.5, actor="test"
    ).value == 12.5
    with pytest.raises(ValidationError):
        first.value = False  # type: ignore[misc]


def test_scene_step_requires_exactly_one_target() -> None:
    assert SceneStep(signal="light", state=True).state is True
    assert SceneStep(signal="dimmer", percent=0).percent == 0.0
    with pytest.raises(ValidationError):
        SceneStep(signal="light", state=True, percent=50)
    with pytest.raises(ValidationError):
        SceneStep(signal="light")
    with pytest.raises(ValidationError):
        SceneStep(signal="dimmer", percent=101)
    with pytest.raises(ValidationError):
        Scene(steps=[])


def test_scene_config_lookup_and_empty_defaults() -> None:
    empty = SceneConfig()
    assert empty.names() == []
    assert empty.get("away") is None

    config = SceneConfig.model_validate(
        {
            "scenes": {
                "night": {
                    "label": "夜间",
                    "steps": [{"signal": "light", "state": False}],
                }
            }
        }
    )
    assert config.names() == ["night"]
    assert config.get("night") is not None
    assert config.get("night").label == "夜间"
    assert config.get("missing") is None


def test_policy_decision_and_skill_result_helpers() -> None:
    allow = PolicyDecision.allow("ok")
    assert allow.verdict is PolicyVerdict.ALLOW and allow.allowed
    deny = PolicyDecision.deny("R-1", "超量程")
    assert deny.verdict is PolicyVerdict.DENY and not deny.allowed
    assert deny.rule_id == "R-1" and deny.reason == "超量程"
    confirm = PolicyDecision.confirm("R-2", "需确认", "tok-123")
    assert confirm.verdict is PolicyVerdict.CONFIRM
    assert confirm.confirm_token == "tok-123" and not confirm.allowed

    source = {"k": "v"}
    success = SkillResult.success("完成", data=source)
    assert success.ok and success.summary == "完成"
    assert success.data == {"k": "v"}
    assert success.receipts == []
    failure = SkillResult.failure("失败")
    assert not failure.ok and failure.summary == "失败"
    assert failure.data == {} and failure.receipts == []
    assert ReceiptStatus.EVENT.value == "event"
    assert ReceiptStatus.VERIFY_MISMATCH.value == "verify_mismatch"
