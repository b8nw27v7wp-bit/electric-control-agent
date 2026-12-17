"""全量 code review 高优先级修复回归（核心安全路径）。

覆盖确认 token 风险等级/签发时刻、confirm 急停竞态、跨进程共享急停状态、
CLI 批准任务的急停检查、任务授权代次核对、急停目标值校验与急停不排队。
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError
from support import command, make_rig

from switchboard import cli
from switchboard.config import build_runtime, validate_policy
from switchboard.devices.profile import PointSpec
from switchboard.errors import PolicyConfigError
from switchboard.estop_state import SqliteEstopState
from switchboard.models import (
    DataType,
    PointKind,
    ReceiptStatus,
    RiskLevel,
    WriteGrant,
    utcnow,
)
from switchboard.policy.engine import PolicyConfig
from switchboard.scheduling.store import ScheduleStore
from switchboard.transport.mock import MockTransportFactory

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _high_confirm_policy() -> PolicyConfig:
    return PolicyConfig.model_validate(
        {
            "confirm_threshold": "high",
            "rules": [
                {
                    "id": "CF-all",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1", "r2", "dim"],
                    "risk_at_least": "low",
                    "reason": "测试确认",
                }
            ],
        }
    )


# --------------------------------------------------------------------------- #
# H1：confirm 复核必须使用 token 绑定的原始风险等级
# --------------------------------------------------------------------------- #


async def test_confirm_recheck_uses_original_high_risk_for_new_rule() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    await gateway.refresh()

    pending = await gateway.write(command("r1", True), risk=RiskLevel.HIGH)
    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision is not None and pending.decision.confirm_token
    token = pending.decision.confirm_token

    # 热更新新增一条 high 确认规则：旧 token 以 LOW 复核会跳过它（旧 bug）。
    gateway.policy.reload(
        PolicyConfig.model_validate(
            {
                "confirm_threshold": "high",
                "rules": [
                    {
                        "id": "CF-new-high",
                        "type": "require_confirm",
                        "device": "board",
                        "points": ["r1"],
                        "risk_at_least": "high",
                        "reason": "新增高风险确认",
                    }
                ],
            }
        )
    )

    receipt = await gateway.confirm(command("r1", True), token)
    assert receipt.status is ReceiptStatus.REJECTED
    assert receipt.decision is not None
    assert receipt.decision.rule_id == "CF-new-high"


async def test_confirm_low_risk_token_still_allows_original_low_rule() -> None:
    gateway, registry, _ = make_rig(_high_confirm_policy())
    await registry.connect_all()
    pending = await gateway.write(command("r1", True), risk=RiskLevel.LOW)
    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision is not None
    receipt = await gateway.confirm(command("r1", True), pending.decision.confirm_token or "")
    assert receipt.status is ReceiptStatus.APPLIED


# --------------------------------------------------------------------------- #
# H6：token 显式签发时刻；急停→复位竞态
# --------------------------------------------------------------------------- #


async def test_token_issued_before_estop_stays_invalid_after_ttl_reload() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    pending = await gateway.write(command("r1", True), risk=RiskLevel.HIGH)
    assert pending.decision is not None and pending.decision.confirm_token
    token = pending.decision.confirm_token

    # 热更新把 TTL 改小：旧逻辑用 expires - 当前TTL 反推签发时刻，会误判为急停后签发。
    gateway.policy.reload(PolicyConfig.model_validate({"confirm_ttl_s": 1}))

    await gateway.emergency_stop(actor="test")
    gateway.reset_estop()

    stale = await gateway.confirm(command("r1", True), token)
    assert stale.status is ReceiptStatus.REJECTED
    assert stale.decision is not None and stale.decision.rule_id == "confirm_token"


async def test_confirm_aborts_when_estop_and_reset_happen_during_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig(_high_confirm_policy())
    await registry.connect_all()
    pending = await gateway.write(command("r1", True), risk=RiskLevel.LOW)
    assert pending.decision is not None and pending.decision.confirm_token
    token = pending.decision.confirm_token

    original_refresh = gateway._refresh_interlock_points

    async def estop_then_reset() -> None:
        await original_refresh()
        await gateway.emergency_stop(actor="test")
        gateway.reset_estop()

    monkeypatch.setattr(gateway, "_refresh_interlock_points", estop_then_reset)

    receipt = await gateway.confirm(command("r1", True), token)
    assert receipt.status is ReceiptStatus.REJECTED
    assert receipt.decision is not None
    assert receipt.decision.rule_id in {"confirm_token", "estop_abort"}


# --------------------------------------------------------------------------- #
# H2：跨进程共享急停闩锁/代次
# --------------------------------------------------------------------------- #


async def test_shared_estop_latch_blocks_other_gateway_process(tmp_path: Path) -> None:
    state_path = tmp_path / "estop_state.db"
    gateway_a, registry_a, _ = make_rig()
    gateway_b, registry_b, _ = make_rig()
    await registry_a.connect_all()
    await registry_b.connect_all()
    gateway_a.set_estop_state(SqliteEstopState(state_path))
    gateway_b.set_estop_state(SqliteEstopState(state_path))

    receipts = await gateway_a.emergency_stop(actor="proc-a")
    assert receipts
    assert gateway_b.halted, "另一个进程必须看到共享闸锁"

    blocked = await gateway_b.write(command("r1", True))
    assert blocked.status is ReceiptStatus.REJECTED
    assert blocked.decision is not None and blocked.decision.rule_id == "estop_latch"

    gateway_b.reset_estop()
    assert not gateway_a.halted
    assert gateway_a.estop_generation >= 1


def test_shared_estop_state_survives_new_instance(tmp_path: Path) -> None:
    path = tmp_path / "estop_state.db"
    first = SqliteEstopState(path)
    snap = first.latch(utcnow())
    assert snap.halted and snap.generation == 1 and snap.estop_at is not None

    second = SqliteEstopState(path)
    reloaded = second.snapshot()
    assert reloaded.halted and reloaded.generation == 1 and reloaded.estop_at is not None
    second.reset()
    assert not first.snapshot().halted
    assert first.snapshot().generation == 1


def _make_temp_config(tmp_path: Path) -> tuple[Path, Path]:
    target = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", target)
    db_path = tmp_path / "schedules.db"
    (target / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\n"
        "audit:\n  enabled: false\n"
        "history:\n  enabled: false\n"
        "scheduler:\n  enabled: true\n"
        f"  path: {json.dumps(db_path.as_posix())}\n"
        "  timezone: Asia/Shanghai\n  poll_interval_s: 60\n  approval_ttl_days: 30\n"
        "server:\n  bind: 127.0.0.1\n  port: 8080\n  token_env: SWITCHBOARD_TOKEN\n",
        encoding="utf-8",
    )
    return target, db_path


def _create_pending_task(store: ScheduleStore, now) -> str:
    task = store.create_task(
        name="高风险测试任务",
        action_skill="set_switch",
        action_args={"target": "light", "on": True},
        when="0 8 * * *",
        timezone="Asia/Shanghai",
        created_by="agent:test",
        now=now,
    )
    return task.id


def test_cli_schedule_approve_honors_shared_estop_latch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_dir, db_path = _make_temp_config(tmp_path)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    assert runtime.scheduler_store is not None
    task_id = _create_pending_task(runtime.scheduler_store, utcnow())

    # 模拟另一个进程（如 CLI stop）置位共享急停闩锁。
    shared = SqliteEstopState(db_path.parent / "estop_state.db")
    shared.latch(utcnow())

    code = cli.main(["schedule", "approve", task_id, "--config", str(config_dir)])
    assert code == 1
    assert "急停" in capsys.readouterr().err

    shared.reset()
    code2 = cli.main(
        [
            "schedule",
            "approve",
            task_id,
            "--by",
            "tester",
            "--config",
            str(config_dir),
        ]
    )
    assert code2 == 0


# --------------------------------------------------------------------------- #
# H13：授权急停代次核对；任意入口急停都会作废任务授权
# --------------------------------------------------------------------------- #


async def test_valid_grant_rejects_generation_mismatch() -> None:
    gateway, registry, _ = make_rig(_high_confirm_policy())
    await registry.connect_all()
    gate = {"generation": 1}

    def verifier(_grant_id: str) -> WriteGrant:
        return WriteGrant(
            grant_id="g1",
            task_id="t1",
            confirm_policy_hash=gateway.policy.confirm_policy_fingerprint(),
            estop_generation=0,
        )

    gateway.set_grant_verifier(verifier)
    gateway.set_grant_generation_provider(lambda: gate["generation"])

    mismatched = await gateway.write(command("r1", True), grant_id="g1")
    assert mismatched.status is ReceiptStatus.CONFIRM_PENDING

    gate["generation"] = 0
    applied = await gateway.write(command("r1", True), grant_id="g1")
    assert applied.status is ReceiptStatus.APPLIED


async def test_direct_gateway_emergency_stop_revokes_scheduled_grants(
    tmp_path: Path,
) -> None:
    config_dir, _ = _make_temp_config(tmp_path)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    store = runtime.scheduler_store
    assert store is not None
    now = utcnow()
    task_id = _create_pending_task(store, now)
    store.approve_task(
        task_id,
        approved_by="tester",
        policy_confirm_hash=runtime.policy.confirm_policy_fingerprint(),
        approval_expires_at=utcnow().replace(year=2099),
        now=now,
    )
    assert store.get_write_grant(task_id) is not None

    # 不经 server/CLI，直接调用 gateway.emergency_stop 也必须推进共享代次并作废授权。
    await runtime.gateway.emergency_stop(actor="skill-or-direct")
    assert store.get_write_grant(task_id) is None
    task = store.get_task(task_id)
    assert task is not None and task.approval_status.value == "needs_reapproval"


# --------------------------------------------------------------------------- #
# H7：emergency_value 校验与急停点级防御；策略非有限值/保留 id
# --------------------------------------------------------------------------- #


def test_profile_rejects_nan_and_unrepresentable_emergency_value() -> None:
    spec = PointSpec(
        name="p", kind=PointKind.HOLDING_REGISTER, address=0, dtype=DataType.UINT16
    )
    assert spec.emergency_safe_value == 0
    with pytest.raises(ValidationError):
        PointSpec(
            name="bad_nan",
            kind=PointKind.HOLDING_REGISTER,
            address=0,
            dtype=DataType.UINT16,
            emergency_value=float("nan"),
        )
    with pytest.raises(ValidationError):
        PointSpec(
            name="bad_width",
            kind=PointKind.HOLDING_REGISTER,
            address=0,
            dtype=DataType.UINT16,
            emergency_value=100000,
        )


async def test_emergency_stop_isolates_bad_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    original = PointSpec.emergency_safe_value

    def poison(self: PointSpec) -> object:
        if self.name == "r1":
            return float("nan")
        return original.fget(self)  # type: ignore[attr-defined]

    monkeypatch.setattr(PointSpec, "emergency_safe_value", property(poison))
    receipts = await gateway.emergency_stop(actor="test")

    points = {receipt.point for receipt in receipts}
    assert "r2" in points and "dim" in points, "坏点不能阻止其余点位急停"
    assert {receipt.point for receipt in receipts} == {"r1", "r2", "dim"}
    bad = next(receipt for receipt in receipts if receipt.point == "r1")
    assert bad.status is not ReceiptStatus.APPLIED, "无法构造安全值的点必须留下非 ok 回执"
    assert bad.emergency is True
    assert all(
        receipt.status is ReceiptStatus.APPLIED
        for receipt in receipts
        if receipt.point != "r1"
    )
    assert any(record.emergency and record.point == "r1" for record in gateway.audit)
    assert (await gateway.read("board", "r2")).value is False


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        (
            {
                "rules": [
                    {
                        "id": "R-nan",
                        "type": "range",
                        "device": "board",
                        "points": ["dim"],
                        "min": 0,
                        "max": float("nan"),
                    }
                ]
            },
            "有限",
        ),
        (
            {
                "rules": [
                    {
                        "id": "R-order",
                        "type": "range",
                        "device": "board",
                        "points": ["dim"],
                        "min": 5,
                        "max": 1,
                    }
                ]
            },
            "不能大于",
        ),
        (
            {
                "rules": [
                    {
                        "id": "IL-nan",
                        "type": "interlock",
                        "when": {"device": "board", "point": "gate", "above": float("nan")},
                        "deny": {"device": "board", "points": ["r1"]},
                    }
                ]
            },
            "有限",
        ),
        (
            {
                "rules": [
                    {
                        "id": "MI-inf",
                        "type": "min_interval",
                        "device": "board",
                        "points": ["r1"],
                        "seconds": float("inf"),
                    }
                ]
            },
            "有限",
        ),
        ({"confirm_ttl_s": float("inf")}, "有限"),
        (
            {"rules": [{"id": "", "type": "require_confirm", "device": "board"}]},
            "不能为空",
        ),
        (
            {
                "rules": [
                    {
                        "id": "static",
                        "type": "require_confirm",
                        "device": "board",
                    }
                ]
            },
            "保留名",
        ),
    ],
)
def test_policy_rejects_nonfinite_and_reserved_values(
    raw: dict, match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        PolicyConfig.model_validate(raw)


def test_policy_rejects_range_rule_on_bit_point() -> None:
    _gateway, registry, _ = make_rig()
    config = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "R-bit",
                    "type": "range",
                    "device": "board",
                    "points": ["r1"],
                    "min": 0,
                    "max": 1,
                }
            ]
        }
    )
    with pytest.raises(PolicyConfigError, match="位点"):
        validate_policy(config, registry)


# --------------------------------------------------------------------------- #
# H8：急停不排队等待普通批次写锁
# --------------------------------------------------------------------------- #


async def test_emergency_stop_does_not_wait_for_normal_write_lock() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    async with gateway._write_lock:
        receipts = await asyncio.wait_for(
            gateway.emergency_stop(actor="test"), timeout=1.0
        )
    assert receipts and all(r.status is ReceiptStatus.APPLIED for r in receipts)
    assert gateway.halted
