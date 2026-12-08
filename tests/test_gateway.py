"""写入闸口的端到端行为：策略、回读、急停。"""

from __future__ import annotations

from support import (
    PROFILE,
    command,
    interlock_config,
    make_resolver,
    make_rig,
)

from switchboard.models import ReceiptStatus
from switchboard.policy.engine import PolicyConfig
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.emergency import EmergencyStopSkill
from switchboard.skills.builtin.switch import SetSwitchArgs, SetSwitchSkill


async def test_write_applies_and_verifies() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.APPLIED
    assert receipt.verified is True
    assert receipt.prev is False
    assert receipt.final is True


async def test_min_interval_rejects_second_write() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    assert (await gateway.write(command("r1", True))).ok
    second = await gateway.write(command("r1", False))

    assert second.status is ReceiptStatus.REJECTED
    assert second.decision is not None
    assert second.decision.rule_id == "min_interval"


async def test_range_rejected_before_any_bus_traffic() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()

    receipt = await gateway.write(command("dim", 150))

    assert receipt.status is ReceiptStatus.REJECTED
    assert factory.created[0].write_log == [], "越界值不应该产生任何总线写入"


async def test_verify_mismatch_detected() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    factory.created[0].fail_next_write = True

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.VERIFY_MISMATCH
    assert receipt.verified is False
    assert "回读不一致" in receipt.detail
    assert "设备可能未执行" in receipt.detail
    assert receipt.warning == "", "独占设备上的不一致是故障，不是告警"


async def test_non_exclusive_mismatch_is_warning_not_fault() -> None:
    """PLC 也可能写同一批点时，回读不一致不能直接判成设备故障。"""
    gateway, registry, factory = make_rig(profile={**PROFILE, "exclusive_write": False})
    await registry.connect_all()
    factory.created[0].fail_next_write = True

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.VERIFY_MISMATCH
    assert receipt.verified is False
    assert "非独占" in receipt.warning
    assert "设备故障" in receipt.warning
    assert gateway.audit.recent()[-1].warning == receipt.warning, "告警必须进审计"


async def test_interlock_denies_when_condition_met() -> None:
    gateway, registry, _ = make_rig(interlock_config())
    await registry.connect_all()
    await gateway.read("board", "gate")  # gate = true

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.REJECTED
    assert receipt.decision is not None
    assert receipt.decision.rule_id == "IL-gate"


async def test_interlock_fails_closed_when_state_unknown() -> None:
    gateway, registry, _ = make_rig(interlock_config())
    await registry.connect_all()
    # 刻意不读 gate：影子状态里没有它
    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.REJECTED
    assert receipt.decision is not None
    assert receipt.decision.rule_id == "IL-gate"


async def test_emergency_stop_ignores_min_interval() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    await gateway.write(command("r1", True))

    receipts = await gateway.emergency_stop(actor="estop")
    r1 = [r for r in receipts if r.point == "r1"]

    assert r1 and r1[0].status is ReceiptStatus.APPLIED
    assert r1[0].final is False


async def test_emergency_stop_skips_readonly_points() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    receipts = await gateway.emergency_stop(actor="estop")

    assert {r.point for r in receipts} == {"r1", "r2"}


async def test_confirm_token_roundtrip() -> None:
    config = PolicyConfig.model_validate({"confirm_threshold": "low"})
    gateway, registry, _ = make_rig(config)
    await registry.connect_all()

    pending = await gateway.write(command("r1", True))
    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision and pending.decision.confirm_token

    token = pending.decision.confirm_token
    applied = await gateway.confirm(command("r1", True), token)
    assert applied.status is ReceiptStatus.APPLIED

    # token 绑定的是 device|point|value，换一个值就失效
    forged = await gateway.confirm(command("r1", False), token)
    assert forged.status is ReceiptStatus.REJECTED


async def test_skill_goes_through_gateway() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = SkillContext(
        gateway, gateway.shadow, registry, make_resolver(registry), session_id="test"
    )

    result = await SetSwitchSkill().run(SetSwitchArgs(target="light", on=True), ctx)

    assert result.ok
    assert result.receipts[0].verified is True
    assert "测试灯" in result.summary, "摘要应当用信号别名而不是点位名"


async def test_skill_rejects_unknown_signal() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = SkillContext(
        gateway, gateway.shadow, registry, make_resolver(registry), session_id="test"
    )

    result = await SetSwitchSkill().run(SetSwitchArgs(target="garage", on=True), ctx)

    assert not result.ok
    assert "garage" in result.summary
    assert "light" in result.summary, "错误信息要列出可用信号名"


def test_emergency_skill_not_exposed() -> None:
    assert EmergencyStopSkill().exposed is False


def test_audit_records_every_attempt() -> None:
    gateway, registry, _ = make_rig()

    import asyncio

    asyncio.run(registry.connect_all())
    asyncio.run(gateway.write(command("dim", 150)))
    asyncio.run(gateway.write(command("r1", True)))

    assert len(gateway.audit) == 2
    rejected = gateway.audit.recent()[0]
    assert rejected.status is ReceiptStatus.REJECTED
    assert rejected.rule_id == "range"


async def test_emergency_stop_skips_interlock() -> None:
    """急停是打破正常序列的确定性路径：互锁条件成立也必须照常断开。"""
    gateway, registry, _ = make_rig(interlock_config())
    await registry.connect_all()
    await gateway.read("board", "gate")  # gate = true，条件成立

    blocked = await gateway.write(command("r1", True))
    assert blocked.status is ReceiptStatus.REJECTED
    assert blocked.decision is not None and blocked.decision.rule_id == "IL-gate"

    receipts = await gateway.emergency_stop(actor="estop")

    assert receipts, "急停必须产生回执"
    assert all(r.status is ReceiptStatus.APPLIED for r in receipts)
    r1 = next(r for r in receipts if r.point == "r1")
    assert r1.final is False, "互锁条件成立时急停仍要真的断开回路"
