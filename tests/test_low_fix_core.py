"""写路径异常回执与影子状态保护点回归（2026-12-17 评估存疑项）。

覆盖：
1. `CommandGateway._execute` 对解析/预读/写入/回读抛出的非 ProfileError 业务异常
   一律转成回执并记审计，不穿出 `write()`；`CancelledError` 等 BaseException 继续传播。
   TransportTimeout 的 UNVERIFIED 语义与急停尽力下发语义保持不变。
2. `ShadowState` 的受保护点（互锁条件点、档案登记点）不被普通 LRU 淘汰，
   未知/动态点仍受容量上限约束；策略热更新后新增条件点动态受保护。
"""

from __future__ import annotations

import asyncio

import pytest
from support import PROFILE, command, interlock_config, make_rig

from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import TransportTimeout
from switchboard.gateway import CommandGateway
from switchboard.models import PointReading, Quality, ReceiptStatus
from switchboard.policy.audit import AuditLog
from switchboard.policy.engine import PolicyConfig, PolicyEngine
from switchboard.state.shadow import ShadowState
from switchboard.transport.base import TransportConfig
from switchboard.transport.mock import MockTransportFactory


def _reading(device_id: str, point: str, value: object = True) -> PointReading:
    return PointReading(device_id=device_id, point=point, value=value)


# --------------------------------------------------------------------------- #
# 1. 写路径异常不穿出 write()，必须留下回执与审计
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "exc_type", [ValueError, OverflowError, TypeError, RuntimeError]
)
async def test_write_point_unexpected_exception_returns_failed_receipt(
    monkeypatch: pytest.MonkeyPatch, exc_type: type[Exception]
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")

    async def boom(_point: str, _value: object) -> None:
        raise exc_type("encoder exploded")

    monkeypatch.setattr(device, "_write_point", boom)

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.FAILED
    assert "写入失败" in receipt.detail
    assert len(gateway.audit) == 1, "失败也必须留下审计回执"


async def test_resolution_unexpected_exception_returns_rejected_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    def boom(_self: object) -> str:
        raise ValueError("transport config corrupted")

    # 策略判定不调用 transport.describe；只有 _execute 的解析阶段和 _failed 会调。
    monkeypatch.setattr(TransportConfig, "describe", boom)

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.REJECTED
    assert len(gateway.audit) == 1


async def test_preread_unexpected_exception_does_not_block_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")
    real_read_point = device.read_point
    calls = 0

    async def flaky_read(point: str) -> PointReading:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TypeError("decode exploded")
        return await real_read_point(point)

    monkeypatch.setattr(device, "read_point", flaky_read)

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.APPLIED
    assert receipt.prev is None, "预读失败只影响审计上下文，不阻断写入"
    assert len(gateway.audit) == 1


async def test_readback_unexpected_exception_becomes_unverified_with_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")

    async def boom(_point: str) -> PointReading:
        raise TypeError("decoder exploded")

    monkeypatch.setattr(device, "read_point", boom)

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.UNVERIFIED
    assert receipt.verified is None
    assert "回读失败" in receipt.detail
    assert len(gateway.audit) == 1
    cached = gateway.shadow.get("board", "r1")
    assert cached is not None and cached.quality is Quality.STALE


async def test_gateway_read_decode_exception_returns_error_quality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")

    async def boom(_point: str) -> PointReading:
        raise ValueError("decode exploded")

    monkeypatch.setattr(device, "read_point", boom)

    reading = await gateway.read("board", "r1")

    assert reading.quality is Quality.ERROR
    assert reading.error == "ValueError"


async def test_write_timeout_still_unverified_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")

    async def timeout(_point: str, _value: object) -> None:
        raise TransportTimeout("no response")

    monkeypatch.setattr(device, "_write_point", timeout)

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.UNVERIFIED
    assert receipt.verified is None
    assert "写入超时" in receipt.detail
    assert len(gateway.audit) == 1


async def test_write_cancelled_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")

    async def cancel(_point: str, _value: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(device, "_write_point", cancel)

    with pytest.raises(asyncio.CancelledError):
        await gateway.write(command("r1", True))
    assert len(gateway.audit) == 0, "被取消的动作不能伪造已完成回执"


async def test_emergency_stop_unexpected_write_exception_is_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")

    async def boom(_point: str, _value: object) -> None:
        raise TypeError("encoder exploded")

    monkeypatch.setattr(device, "_write_point", boom)

    receipts = await gateway.emergency_stop(actor="test")

    assert receipts, "急停必须逐点返回回执"
    assert all(r.status is ReceiptStatus.FAILED for r in receipts)
    assert all(r.emergency is True for r in receipts)
    assert len(gateway.audit) == len(receipts)


# --------------------------------------------------------------------------- #
# 2. 影子状态保护点不被普通 LRU 淘汰
# --------------------------------------------------------------------------- #


def test_protected_points_survive_lru_eviction() -> None:
    shadow = ShadowState(capacity=2)
    shadow.protect([("board", "gate")])
    shadow.update(_reading("board", "gate", False))
    for index in range(10):
        shadow.update(_reading("dyn", f"p{index}", index))

    assert shadow.get("board", "gate") is not None
    assert len(shadow) <= 2
    assert shadow.get("dyn", "p9") is not None, "动态点仍按 LRU 保留最新"


def test_protected_provider_dynamically_extends_protection() -> None:
    shadow = ShadowState(capacity=2)
    protected = {("board", "gate")}
    shadow.set_protected_provider(lambda: protected)
    shadow.update(_reading("board", "gate", False))
    shadow.update(_reading("board", "aux", False))
    for index in range(5):
        shadow.update(_reading("dyn", f"p{index}", index))

    assert shadow.get("board", "gate") is not None
    assert shadow.get("board", "aux") is None

    protected.add(("board", "aux"))
    shadow.update(_reading("board", "aux", False))
    for index in range(5, 10):
        shadow.update(_reading("dyn", f"p{index}", index))

    assert shadow.get("board", "gate") is not None
    assert shadow.get("board", "aux") is not None
    assert len(shadow) <= 2


def test_protected_provider_failure_keeps_last_known_protection() -> None:
    shadow = ShadowState(capacity=2)
    shadow.protect([("board", "gate")])
    shadow.update(_reading("board", "gate", False))

    def boom() -> frozenset[tuple[str, str]]:
        raise RuntimeError("policy unavailable")

    shadow.set_protected_provider(boom)
    shadow.update(_reading("dyn", "p0", 0))
    shadow.update(_reading("dyn", "p1", 1))
    shadow.update(_reading("dyn", "p2", 2))

    assert shadow.get("board", "gate") is not None
    assert shadow.get("dyn", "p0") is None
    assert len(shadow) <= 2


async def test_gateway_keeps_interlock_point_under_shadow_capacity_pressure() -> None:
    profile = DeviceProfile.model_validate(
        {
            **PROFILE,
            "transport": {
                "kind": "mock",
                "initial": {"r1": False, "r2": False, "gate": False},
            },
        }
    )
    factory = MockTransportFactory()
    registry = DeviceRegistry.build({"board": profile}, factory)
    policy = PolicyEngine(interlock_config(), registry)
    shadow = ShadowState(capacity=2)
    gateway = CommandGateway(registry, policy, shadow, AuditLog())
    await registry.connect_all()
    await gateway.read("board", "gate")  # gate=False GOOD：互锁条件不成立

    # 大量未知/动态点冲击容量，若 gate 被 LRU 淘汰，互锁会因读不到条件点
    # fail-closed 而永久拒绝 r1。
    for index in range(50):
        shadow.update(_reading("dyn", f"p{index}", index))

    assert shadow.get("board", "gate") is not None
    receipt = await gateway.write(command("r1", True))
    assert receipt.status is ReceiptStatus.APPLIED
    assert receipt.decision is not None and receipt.decision.allowed


async def test_gateway_protects_new_interlock_point_after_policy_reload() -> None:
    profile = DeviceProfile.model_validate(PROFILE)
    factory = MockTransportFactory()
    registry = DeviceRegistry.build({"board": profile}, factory)
    policy = PolicyEngine(PolicyConfig(), registry)
    shadow = ShadowState(capacity=2)
    gateway = CommandGateway(registry, policy, shadow, AuditLog())
    await registry.connect_all()

    policy.reload(interlock_config())
    assert ("board", "gate") in gateway._protected_points()
    shadow.update(_reading("board", "gate", False))
    for index in range(20):
        shadow.update(_reading("dyn", f"p{index}", index))

    assert shadow.get("board", "gate") is not None
