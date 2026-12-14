"""`CommandGateway.preview()` 的写前语义，以及确认 token 的复核（C4）。

`preview()` 是"只看不动"的入口：刷新互锁条件点（读），但**不写硬件、不写审计**。
确认复核则相反：token 只解除签发它的那条规则；签发之后新增的任何规则
（尤其是新的 require_confirm）都必须按最新策略重新判定，不能拿旧 token 绕过。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from support import command, make_rig

from switchboard.devices.registry import DeviceRegistry
from switchboard.gateway import CommandGateway
from switchboard.models import PolicyVerdict, ReceiptStatus, RiskLevel
from switchboard.policy.engine import PolicyConfig
from switchboard.transport.mock import MockTransport, MockTransportFactory


def confirm_config(rule_id: str = "CF-r1") -> PolicyConfig:
    """对 `board.r1` 的 LOW 风险操作要求二次确认。"""
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": rule_id,
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1"],
                    "risk_at_least": "low",
                    "reason": "该回路需要人工确认",
                }
            ]
        }
    )


def range_config(max_value: int = 50) -> PolicyConfig:
    """档案量程 0..100 内再收紧一道策略量程，命中时 rule_id 应为策略规则。"""
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "R-dim",
                    "type": "range",
                    "device": "board",
                    "points": ["dim"],
                    "min": 0,
                    "max": max_value,
                }
            ]
        }
    )


@asynccontextmanager
async def connected_rig(
    config: PolicyConfig | None = None,
) -> AsyncIterator[tuple[CommandGateway, DeviceRegistry, MockTransportFactory]]:
    """连接设备并预热影子状态；退出时断开，避免测试之间共享总线状态。"""
    gateway, registry, factory = make_rig(config)
    await registry.connect_all()
    await gateway.refresh()
    try:
        yield gateway, registry, factory
    finally:
        await registry.close_all()


def mock_transport(registry: DeviceRegistry) -> MockTransport:
    transport = registry.get("board").transport
    assert isinstance(transport, MockTransport)
    return transport


# --------------------------------------------------------------------------- #
# preview：只判定，不落任何副作用
# --------------------------------------------------------------------------- #


async def test_preview_allow_writes_no_hardware_and_no_audit() -> None:
    async with connected_rig() as (gateway, registry, _):
        decision = await gateway.preview(command("r1", True))

        assert decision.verdict is PolicyVerdict.ALLOW
        assert mock_transport(registry).write_log == []
        assert len(gateway.audit) == 0


async def test_preview_denies_by_range_rule_without_side_effects() -> None:
    async with connected_rig(range_config(max_value=50)) as (gateway, registry, _):
        # 60 在档案量程 0..100 之内，但超过策略上限 50：应命中策略规则本身。
        decision = await gateway.preview(command("dim", 60))

        assert decision.verdict is PolicyVerdict.DENY
        assert decision.rule_id == "R-dim"
        assert mock_transport(registry).write_log == []
        assert len(gateway.audit) == 0


async def test_preview_may_issue_confirm_token_but_persists_nothing() -> None:
    async with connected_rig(confirm_config()) as (gateway, registry, _):
        decision = await gateway.preview(command("r1", True))

        assert decision.verdict is PolicyVerdict.CONFIRM
        assert decision.rule_id == "CF-r1"
        assert decision.confirm_token, "预演也应让调用方看到确认 token"
        assert mock_transport(registry).write_log == []
        assert len(gateway.audit) == 0, "预演的 token 不得写入审计"


async def test_preview_denied_while_estop_latch_is_set() -> None:
    async with connected_rig() as (gateway, _registry, _):
        await gateway.emergency_stop()
        assert gateway.halted

        decision = await gateway.preview(command("r1", True))

        assert decision.verdict is PolicyVerdict.DENY
        assert decision.rule_id == "estop_latch"


# --------------------------------------------------------------------------- #
# confirm 复核：只跳过签发 token 的那条规则
# --------------------------------------------------------------------------- #


async def test_confirm_succeeds_while_its_issuing_rule_still_exists() -> None:
    async with connected_rig(confirm_config()) as (gateway, registry, _):
        pending = await gateway.write(command("r1", True), risk=RiskLevel.LOW)
        assert pending.status is ReceiptStatus.CONFIRM_PENDING
        token = pending.decision.confirm_token
        assert token

        confirmed = await gateway.confirm(command("r1", True), token)

        assert confirmed.status is ReceiptStatus.APPLIED
        assert confirmed.verified is True
        assert len(mock_transport(registry).write_log) == 1


async def test_confirm_cannot_bypass_a_newly_added_confirm_rule() -> None:
    async with connected_rig(confirm_config("CF-r1")) as (gateway, registry, _):
        pending = await gateway.write(command("r1", True), risk=RiskLevel.LOW)
        token = pending.decision.confirm_token
        assert token
        transport = mock_transport(registry)
        writes_before = len(transport.write_log)

        # 热更新新增一条更靠前的确认规则：旧 token 只解除 CF-r1。
        gateway.policy.reload(
            PolicyConfig.model_validate(
                {
                    "rules": [
                        {
                            "id": "CF-new",
                            "type": "require_confirm",
                            "device": "board",
                            "points": ["r1"],
                            "risk_at_least": "low",
                            "reason": "新增的确认规则",
                        },
                        {
                            "id": "CF-r1",
                            "type": "require_confirm",
                            "device": "board",
                            "points": ["r1"],
                            "risk_at_least": "low",
                            "reason": "该回路需要人工确认",
                        },
                    ]
                }
            )
        )

        receipt = await gateway.confirm(command("r1", True), token)

        assert receipt.status is ReceiptStatus.REJECTED
        assert receipt.decision is not None
        assert receipt.decision.rule_id == "CF-new"
        assert len(transport.write_log) == writes_before, "复核未通过不得下发"
