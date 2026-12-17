"""功能补充用例：策略规则模型校验、预演 token 语义与场景 HTTP 接口。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from switchboard.config import build_runtime
from switchboard.models import PolicyVerdict, ReceiptStatus, RiskLevel
from switchboard.policy.engine import (
    InterlockCondition,
    InterlockTarget,
    MinIntervalRule,
    PolicyConfig,
    PolicyEngine,
    RangeRule,
)
from switchboard.server import create_app
from switchboard.settings import (
    AuditSettings,
    RuntimeSettings,
    ServerSettings,
    StateRefreshSettings,
)
from switchboard.transport.mock import MockTransportFactory
from tests.support import command, fake_llm_config, make_rig


def _range_rule(rule_id: str = "R-1") -> dict[str, Any]:
    return {
        "id": rule_id,
        "type": "range",
        "device": "board",
        "points": ["dim"],
        "min": 0,
        "max": 100,
    }


@pytest.mark.parametrize(
    "rule_id",
    ["", "  ", " padded ", "static", "range", "estop_latch", "a.b", "a|b"],
)
def test_policy_rule_ids_reject_reserved_or_malformed(rule_id: str) -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"rules": [_range_rule(rule_id)]})


def test_policy_config_rejects_duplicate_ids_and_bad_thresholds() -> None:
    with pytest.raises(ValidationError, match="重复"):
        PolicyConfig.model_validate(
            {"rules": [_range_rule("dup"), _range_rule("dup")]}
        )
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"confirm_threshold": "urgent"})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"confirm_ttl_s": 0})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"confirm_ttl_s": float("nan")})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"max_points_per_command": 0})

    config = PolicyConfig.model_validate({"confirm_threshold": "medium"})
    assert config.confirm_threshold is RiskLevel.MEDIUM


def test_min_interval_rule_duration_coercion_and_bounds() -> None:
    rule = MinIntervalRule.model_validate(
        {"id": "MI-1", "type": "min_interval", "seconds": "500ms"}
    )
    assert rule.seconds == 0.5
    assert rule.interval == timedelta(milliseconds=500)
    assert (
        MinIntervalRule.model_validate(
            {"id": "MI-2", "type": "min_interval", "seconds": "2s"}
        ).seconds
        == 2.0
    )
    for bad in ("soon", 0, -1, float("nan"), 86400 * 365 + 1):
        with pytest.raises(ValidationError):
            MinIntervalRule.model_validate(
                {"id": "MI-bad", "type": "min_interval", "seconds": bad}
            )


def test_range_rule_and_interlock_condition_shape_validation() -> None:
    with pytest.raises(ValidationError):
        RangeRule.model_validate(
            {"id": "R-bad", "type": "range", "min": 10, "max": 5}
        )
    with pytest.raises(ValidationError):
        RangeRule.model_validate(
            {"id": "R-nan", "type": "range", "min": float("nan")}
        )

    with pytest.raises(ValidationError):
        InterlockCondition.model_validate({"device": "d", "point": "p"})
    with pytest.raises(ValidationError):
        InterlockCondition.model_validate(
            {"device": "d", "point": "p", "equals": True, "above": 1}
        )
    with pytest.raises(ValidationError):
        InterlockCondition.model_validate(
            {"device": "d", "point": "p", "above": float("inf")}
        )
    condition = InterlockCondition.model_validate(
        {"device": "d", "point": "p", "in": [1, 2]}
    )
    assert condition.in_ == (1, 2)
    assert condition.matches(None) is True

    target = InterlockTarget(device="d")
    assert target.covers("d", "anything")
    assert not target.covers("other", "p")
    constrained = InterlockTarget(device="d", points=["p1"])
    assert constrained.covers("d", "p1")
    assert not constrained.covers("d", "p2")


def test_confirm_policy_fingerprint_tracks_only_confirm_rules() -> None:
    _, registry, _ = make_rig()
    empty = PolicyConfig()
    plain_range = PolicyConfig.model_validate({"rules": [_range_rule()]})
    confirm_a = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "CF-a",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1"],
                    "risk_at_least": "low",
                }
            ]
        }
    )
    confirm_b = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "CF-b",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1"],
                    "risk_at_least": "high",
                }
            ]
        }
    )

    engine = PolicyEngine(empty, registry)
    empty_fingerprint = PolicyEngine(empty, registry).confirm_policy_fingerprint()
    assert engine.confirm_policy_fingerprint() == empty_fingerprint
    engine.reload(plain_range)
    assert engine.confirm_policy_fingerprint() == empty_fingerprint
    engine.reload(confirm_a)
    fp_a = engine.confirm_policy_fingerprint()
    assert fp_a == PolicyEngine(confirm_a, registry).confirm_policy_fingerprint()
    engine.reload(confirm_b)
    assert engine.confirm_policy_fingerprint() != fp_a


async def test_preview_confirm_token_cannot_be_confirmed() -> None:
    policy = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "CF-r1",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1"],
                    "risk_at_least": "low",
                    "reason": "需要确认",
                }
            ]
        }
    )
    gateway, registry, factory = make_rig(policy)
    await registry.connect_all()
    await gateway.refresh()
    try:
        decision = await gateway.preview(command("r1", True))
        assert decision.verdict is PolicyVerdict.CONFIRM
        assert decision.confirm_token
        receipt = await gateway.confirm(command("r1", True), decision.confirm_token)
        assert receipt.status is ReceiptStatus.REJECTED
        assert factory.created[0].write_log == []
    finally:
        await registry.close_all()


def test_scenes_http_get_and_unknown_scene() -> None:
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        server=ServerSettings(),
    )
    runtime = build_runtime(
        "config", factory=MockTransportFactory(), settings=settings
    )
    app = create_app(runtime, fake_llm_config())
    with TestClient(app) as client:
        listed = client.get("/api/scenes")
        assert listed.status_code == 200
        scenes = listed.json()
        assert "outpatient_day" in scenes
        scene = scenes["outpatient_day"]
        assert scene["label"]
        assert scene["steps"]
        assert set(scene["steps"][0]) == {"signal", "state", "percent"}

        missing = client.post("/api/scenes/not_a_scene")
        assert missing.status_code == 200
        body = missing.json()
        assert body["ok"] is False
        assert body["receipts"] == []
        assert "not_a_scene" in body["summary"]
