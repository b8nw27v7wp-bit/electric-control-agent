"""策略四类规则的正例/反例矩阵（CLAUDE.md「每个策略规则至少一正一反」）。

已有覆盖：

- `test_gateway.py::test_range_rejected_before_any_bus_traffic` —— 档案量程反例
- `test_gateway.py::test_interlock_denies_when_condition_met` —— 互锁条件成立反例
- `test_gateway.py::test_min_interval_rejects_second_write`
  与 `test_emergency_stop_ignores_min_interval`
- `test_gateway.py::test_confirm_token_roundtrip` —— 确认正例

这里补齐缺口：策略级 `RangeRule`、互锁条件不成立放行、`RequireConfirmRule`
（命中确认 / 低风险不触发）、以及策略级 `MinIntervalRule` 的间隔内/间隔外。
"""

from __future__ import annotations

import time

from support import PROFILE, command, interlock_config, make_rig

from switchboard.models import PolicyDecision, ReceiptStatus, RiskLevel
from switchboard.policy.engine import PolicyConfig, PolicyContext


def range_config() -> PolicyConfig:
    """档案量程是 0..100，策略再收紧到 10..80，验证两处取交集。"""
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "RG-dim",
                    "type": "range",
                    "device": "board",
                    "points": ["dim"],
                    "min": 10,
                    "max": 80,
                    "reason": "调光安全范围",
                }
            ]
        }
    )


def confirm_rule_config() -> PolicyConfig:
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "RC-r1",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1"],
                    "risk_at_least": "medium",
                    "reason": "该回路需要人工确认",
                }
            ]
        }
    )


def min_interval_config() -> PolicyConfig:
    """策略频率 5s 严于档案里的 200ms。"""
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "MI-r1",
                    "type": "min_interval",
                    "device": "board",
                    "points": ["r1"],
                    "seconds": 5,
                }
            ]
        }
    )


def profile_with_gate(closed: bool) -> dict:
    return {
        **PROFILE,
        "transport": {
            "kind": "mock",
            "initial": {"r1": False, "r2": False, "gate": closed},
        },
    }


# --------------------------------------------------------------------------- #
# RangeRule
# --------------------------------------------------------------------------- #


async def test_range_rule_denies_out_of_bounds_without_bus_write() -> None:
    gateway, registry, factory = make_rig(range_config())
    await registry.connect_all()

    receipt = await gateway.write(command("dim", 90))  # 档案允许、策略不允许

    assert receipt.status is ReceiptStatus.REJECTED
    assert receipt.decision is not None and receipt.decision.rule_id == "RG-dim"
    assert "调光安全范围" in receipt.decision.reason
    assert factory.created[0].write_log == [], "策略越界必须在总线之前拒绝"


async def test_range_rule_allows_value_inside_intersection() -> None:
    gateway, registry, factory = make_rig(range_config())
    await registry.connect_all()

    receipt = await gateway.write(command("dim", 50))

    assert receipt.status is ReceiptStatus.APPLIED
    assert receipt.verified is True
    assert factory.created[0].write_log, "允许的值必须真的下发"


# --------------------------------------------------------------------------- #
# InterlockRule
# --------------------------------------------------------------------------- #


async def test_interlock_allows_when_condition_not_met() -> None:
    """总闸断开（gate=False）时，同一个互锁必须放行。"""
    gateway, registry, _ = make_rig(
        interlock_config(), profile=profile_with_gate(closed=False)
    )
    await registry.connect_all()
    gate = await gateway.read("board", "gate")
    assert gate.value is False

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.APPLIED
    assert receipt.verified is True


async def test_interlock_does_not_over_block_unlisted_point() -> None:
    """条件成立时也只拦 deny.points 列出的点，r2 不受影响。"""
    gateway, registry, _ = make_rig(interlock_config())
    await registry.connect_all()
    await gateway.read("board", "gate")

    receipt = await gateway.write(command("r2", True))

    assert receipt.status is ReceiptStatus.APPLIED


# --------------------------------------------------------------------------- #
# RequireConfirmRule
# --------------------------------------------------------------------------- #


async def test_require_confirm_rule_triggers_above_its_threshold() -> None:
    gateway, registry, factory = make_rig(confirm_rule_config())
    await registry.connect_all()

    receipt = await gateway.write(command("r1", True), risk=RiskLevel.MEDIUM)

    assert receipt.status is ReceiptStatus.CONFIRM_PENDING
    assert receipt.decision is not None and receipt.decision.rule_id == "RC-r1"
    assert receipt.decision.confirm_token
    assert factory.created[0].write_log == [], "待确认状态不得提前写硬件"


async def test_require_confirm_rule_does_not_trigger_for_low_risk() -> None:
    """低风险写入不应被确认规则拦下（否则确认框会被滥用）。"""
    gateway, registry, _ = make_rig(confirm_rule_config())
    await registry.connect_all()

    receipt = await gateway.write(command("r1", True))  # 默认 LOW

    assert receipt.status is ReceiptStatus.APPLIED
    assert receipt.verified is True


# --------------------------------------------------------------------------- #
# MinIntervalRule
# --------------------------------------------------------------------------- #


def _evaluate(gateway, seconds_since_last_write: float) -> PolicyDecision:
    """`last_writes`/`now` 用单调时钟秒（与 gateway 实际传入口径一致）。"""
    now = time.monotonic()
    return gateway.policy.evaluate(
        command("r1", True),
        PolicyContext(
            snapshot={},
            last_writes={("board", "r1"): now - seconds_since_last_write},
            now=now,
        ),
    )


async def test_min_interval_rule_denies_inside_policy_interval() -> None:
    gateway, registry, _ = make_rig(min_interval_config())
    await registry.connect_all()

    decision = _evaluate(gateway, 1.0)

    assert decision.verdict.value == "deny"
    # 策略级频率规则命中时，审计要能回答是哪条规则（P3-12）。
    assert decision.rule_id == "MI-r1"


async def test_min_interval_rule_allows_after_interval_elapsed() -> None:
    gateway, registry, _ = make_rig(min_interval_config())
    await registry.connect_all()

    decision = _evaluate(gateway, 10.0)

    assert decision.verdict.value == "allow"
