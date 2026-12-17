"""2026-12-16 审查修复回归：核心网关 / 策略引擎 / 设置校验 / 运行时装配。"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from support import PROFILE, command, make_rig

import switchboard.policy.engine as engine_mod
from switchboard import gateway as gateway_mod
from switchboard.config import build_runtime
from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import ProfileError, SettingsError
from switchboard.estop_state import EstopSnapshot, SqliteEstopState
from switchboard.gateway import CommandGateway
from switchboard.models import (
    DeviceCommand,
    PointReading,
    PolicyVerdict,
    Quality,
    ReceiptStatus,
    RiskLevel,
    WriteGrant,
    new_id,
    utcnow,
)
from switchboard.policy.audit import AuditLog
from switchboard.policy.engine import (
    InterlockCondition,
    PolicyConfig,
    PolicyContext,
    PolicyEngine,
)
from switchboard.settings import (
    AuditSettings,
    ProviderConfig,
    RuntimeSettings,
    StateRefreshSettings,
    format_validation_error,
    load_llm_config,
    load_runtime_settings,
    save_provider,
)
from switchboard.state.shadow import ShadowState
from switchboard.transport.mock import MockTransportFactory

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _confirm_policy(rule_ids: list[str] | None = None, *, threshold: str = "high") -> PolicyConfig:
    ids = rule_ids or ["CF-r1"]
    rules = [
        {
            "id": rule_id,
            "type": "require_confirm",
            "device": "board",
            "points": ["r1"],
            "risk_at_least": "low",
            "reason": f"确认规则 {rule_id}",
        }
        for rule_id in ids
    ]
    return PolicyConfig.model_validate({"confirm_threshold": threshold, "rules": rules})


def _minimal_config(tmp_path: Path, *, runtime_yaml: str) -> Path:
    config_dir = tmp_path / "config"
    devices = config_dir / "devices"
    devices.mkdir(parents=True)
    (devices / "board.yaml").write_text(
        yaml.safe_dump(PROFILE, allow_unicode=True), encoding="utf-8"
    )
    (config_dir / "runtime.yaml").write_text(runtime_yaml, encoding="utf-8")
    return config_dir


# --------------------------------------------------------------------------- #
# 急停：目标解析、空列表、坏点回执、连接失败隔离、合法回退值
# --------------------------------------------------------------------------- #


async def test_emergency_stop_unknown_device_still_stops_known_devices() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()

    receipts = await gateway.emergency_stop(devices=["board", "missing"], actor="test")

    board_points = {r.point for r in receipts if r.device_id == "board"}
    assert {"r1", "r2", "dim"} <= board_points
    assert all(r.status is ReceiptStatus.APPLIED for r in receipts if r.device_id == "board")
    missing = [r for r in receipts if r.device_id == "missing"]
    assert missing and missing[0].status is not ReceiptStatus.APPLIED
    assert missing[0].emergency is True
    assert any(record.device == "missing" for record in gateway.audit)


async def test_emergency_stop_empty_device_list_records_visible_event() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    before = len(gateway.audit)
    receipts = await gateway.emergency_stop(devices=[], actor="test")

    assert receipts == []
    assert gateway.halted is True
    events = list(gateway.audit)[before:]
    assert any(record.event == "estop_no_targets" for record in events)


async def test_emergency_stop_bad_point_returns_failed_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    original = DeviceProfile  # silence unused; poison via PointSpec

    from switchboard.devices.profile import PointSpec

    original_get = PointSpec.emergency_safe_value

    def poison(self: PointSpec) -> object:
        if self.name == "r1":
            return float("nan")
        return original_get.fget(self)  # type: ignore[attr-defined]

    monkeypatch.setattr(PointSpec, "emergency_safe_value", property(poison))
    receipts = await gateway.emergency_stop(actor="test")
    bad = next(r for r in receipts if r.point == "r1")
    assert bad.status is not ReceiptStatus.APPLIED
    assert bad.emergency is True
    assert any(record.emergency and record.point == "r1" for record in gateway.audit)
    assert original is DeviceProfile


async def test_emergency_stop_negative_only_analog_uses_valid_fallback() -> None:
    profile = {
        "id": "board",
        "transport": {"kind": "mock", "initial": {}},
        "points": {
            "neg": {
                "kind": "holding_register",
                "address": 0,
                "dtype": "int16",
                "max_value": -5,
            }
        },
    }
    gateway, registry, _ = make_rig(profile=profile)
    await registry.connect_all()

    receipts = await gateway.emergency_stop(actor="test")

    assert len(receipts) == 1
    assert receipts[0].status is ReceiptStatus.APPLIED
    assert receipts[0].final == -5
    assert (await gateway.read("board", "neg")).value == -5


async def test_emergency_stop_connect_failure_is_once_per_device_and_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profiles = {
        "board": DeviceProfile.model_validate(PROFILE),
        "board2": DeviceProfile.model_validate({**PROFILE, "id": "board2"}),
    }
    factory = MockTransportFactory()
    registry = DeviceRegistry.build(profiles, factory)
    gateway = CommandGateway(
        registry, PolicyEngine(PolicyConfig(), registry), ShadowState(), AuditLog()
    )
    await registry.connect_all()
    offline = registry.get("board")
    offline.transport._connected = False
    attempts = {"n": 0}

    async def broken_connect() -> None:
        attempts["n"] += 1
        raise ProfileError("池冲突（非 TransportError）")

    monkeypatch.setattr(offline, "connect", broken_connect)

    receipts = await gateway.emergency_stop(actor="test")

    assert attempts["n"] == 1, "同一设备一批急停最多尝试一次连接"
    board_receipts = [r for r in receipts if r.device_id == "board"]
    assert len(board_receipts) == 3
    assert all(r.status is ReceiptStatus.FAILED for r in board_receipts)
    healthy = [r for r in receipts if r.device_id == "board2"]
    assert healthy and all(r.status is ReceiptStatus.APPLIED for r in healthy)


# --------------------------------------------------------------------------- #
# 批量逐条复核：前一条写入改变互锁条件后，后一条必须拒绝
# --------------------------------------------------------------------------- #


async def test_batch_rechecks_interlock_between_commands() -> None:
    config = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "IL-r1",
                    "type": "interlock",
                    "when": {"device": "board", "point": "r1", "equals": True},
                    "deny": {"device": "board", "points": ["r2"]},
                    "reason": "r1 闭合时禁止 r2",
                }
            ]
        }
    )
    gateway, registry, _ = make_rig(config)
    await registry.connect_all()
    await gateway.refresh()

    receipts = await gateway.write_many([command("r1", True), command("r2", True)])

    assert receipts[0].status is ReceiptStatus.APPLIED
    assert receipts[1].status is ReceiptStatus.REJECTED
    assert receipts[1].decision is not None and receipts[1].decision.rule_id == "IL-r1"
    assert (await gateway.read("board", "r2")).value is False


# --------------------------------------------------------------------------- #
# 确认：token 绑定全部命中规则 / 拒绝回执不泄漏新 token / 并发与热更新
# --------------------------------------------------------------------------- #


async def test_confirm_rejection_strips_newly_minted_token() -> None:
    gateway, registry, _ = make_rig(_confirm_policy(["CF-r1"]))
    await registry.connect_all()
    await gateway.refresh()
    pending = await gateway.write(command("r1", True), risk=RiskLevel.LOW)
    old_token = pending.decision.confirm_token
    assert old_token

    gateway.policy.reload(_confirm_policy(["CF-new"]))
    rejected = await gateway.confirm(command("r1", True), old_token)
    assert rejected.status is ReceiptStatus.REJECTED
    assert rejected.decision is not None and rejected.decision.rule_id == "CF-new"
    assert rejected.decision.confirm_token is None
    # 用被剥掉前的任意 token 字段值都不能绕过新确认规则
    again = await gateway.confirm(command("r1", True), "")
    assert again.status is ReceiptStatus.REJECTED


async def test_overlapping_threshold_and_scoped_confirm_can_succeed() -> None:
    gateway, registry, _ = make_rig(_confirm_policy(["CF-all"]))
    await registry.connect_all()
    pending = await gateway.write(command("r1", True), risk=RiskLevel.HIGH)
    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision is not None
    assert pending.decision.rule_id == "risk_threshold"
    token = pending.decision.confirm_token
    assert token

    applied = await gateway.confirm(command("r1", True), token)

    assert applied.status is ReceiptStatus.APPLIED
    assert (await gateway.read("board", "r1")).value is True


async def test_two_overlapping_scoped_confirm_rules_can_succeed() -> None:
    gateway, registry, _ = make_rig(_confirm_policy(["CF-a", "CF-b"]))
    await registry.connect_all()
    pending = await gateway.write(command("r1", True), risk=RiskLevel.LOW)
    token = pending.decision.confirm_token
    assert token

    applied = await gateway.confirm(command("r1", True), token)

    assert applied.status is ReceiptStatus.APPLIED


async def test_hot_reload_added_confirm_rule_can_be_confirmed_with_fresh_token() -> None:
    gateway, registry, _ = make_rig(_confirm_policy(["CF-r1"]))
    await registry.connect_all()
    first = await gateway.write(command("r1", True), risk=RiskLevel.LOW)
    old = first.decision.confirm_token
    assert old

    gateway.policy.reload(_confirm_policy(["CF-r1", "CF-new"]))
    rejected = await gateway.confirm(command("r1", True), old)
    assert rejected.status is ReceiptStatus.REJECTED
    assert rejected.decision is not None and rejected.decision.rule_id == "CF-new"
    assert rejected.decision.confirm_token is None

    fresh = await gateway.write(command("r1", True), risk=RiskLevel.LOW)
    assert fresh.status is ReceiptStatus.CONFIRM_PENDING
    token = fresh.decision.confirm_token
    assert token
    assert (await gateway.confirm(command("r1", True), token)).status is ReceiptStatus.APPLIED


async def test_confirm_ttl_subsecond_precision(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway, registry, _ = make_rig()
    cmd = command("r1", True)
    policy = gateway.policy
    policy.reload(PolicyConfig.model_validate({"confirm_ttl_s": 0.05}))

    base = datetime.fromtimestamp(1_700_000_000.01, tz=UTC)
    clock = {"now": base}
    monkeypatch.setattr(engine_mod, "utcnow", lambda: clock["now"])
    token = policy.make_token(cmd, "risk_threshold")

    clock["now"] = base + timedelta(milliseconds=20)
    assert policy.verify_token_details(token, cmd) is not None
    clock["now"] = base + timedelta(milliseconds=60)
    assert policy.verify_token_details(token, cmd) is None
    assert registry is not None


# --------------------------------------------------------------------------- #
# 模型：非法值构造期拒绝、指纹无分隔符碰撞
# --------------------------------------------------------------------------- #


def test_device_command_rejects_string_and_unbounded_int_values() -> None:
    for bad in ("on", "50", 10**400, -(10**400), float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            DeviceCommand(device_id="board", point="r1", value=bad, actor="test")  # type: ignore[arg-type]

    for good in (True, False, 1, 50, 50.5):
        cmd = DeviceCommand(device_id="board", point="r1", value=good, actor="test")
        assert cmd.value == good


def test_fingerprint_distinguishes_delimiter_collisions() -> None:
    first = DeviceCommand(device_id="a|b", point="c", value=True, actor="t")
    second = DeviceCommand(device_id="a", point="b|c", value=True, actor="t")
    assert first.fingerprint() != second.fingerprint()


async def test_policy_handles_oversized_int_reading_and_command_fail_closed() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    huge = 10**400
    cmd = DeviceCommand.model_construct(
        command_id=new_id("cmd"),
        device_id="board",
        point="dim",
        value=huge,
        actor="test",
        reason="",
        requested_at=utcnow(),
    )
    decision = gateway.policy.evaluate(cmd, PolicyContext(snapshot={}))
    assert decision.verdict is PolicyVerdict.DENY
    assert decision.rule_id == "static"

    condition = InterlockCondition(
        device="board", point="gate", equals=0
    )
    reading = PointReading(
        device_id="board", point="gate", value=huge, quality=Quality.GOOD
    )
    assert condition.matches(reading) is True, "超大整数读数按不可信 fail-closed"


# --------------------------------------------------------------------------- #
# 影子状态：未验证写入必须降级 STALE；token 清理用单调时钟
# --------------------------------------------------------------------------- #


async def test_readback_failure_marks_shadow_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    await gateway.read("board", "r1")
    device = registry.get("board")

    async def boom(_point: str) -> PointReading:
        raise ProfileError("decode failed")

    monkeypatch.setattr(device, "read_point", boom)
    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.UNVERIFIED
    cached = gateway.shadow.get("board", "r1")
    assert cached is not None and cached.quality is Quality.STALE
    assert cached.value is False, "旧值保留供排查，但不能继续标 GOOD"


async def test_used_token_pruning_survives_wall_clock_jump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    cmd = command("r1", True)
    token = gateway.policy.make_token(cmd, "risk_threshold")
    gateway._mark_token_used(token)

    future = utcnow() + timedelta(
        seconds=gateway.policy.config.confirm_ttl_s + 10000
    )
    monkeypatch.setattr(gateway_mod, "utcnow", lambda: future)
    gateway._prune_used_tokens()

    assert token in gateway._used_tokens, "墙钟前跳+回拨不能清掉已用记录"
    assert registry is not None


# --------------------------------------------------------------------------- #
# 急停钩子失败 / 共享急停状态缺失 / 复位与在途急停 / 事件循环不阻塞
# --------------------------------------------------------------------------- #


async def test_estop_hook_failure_blocks_old_grant_until_successful_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig(_confirm_policy(["CF-r1"], threshold="high"))
    await registry.connect_all()
    await gateway.refresh()

    def broken_hook(_actor: str, _reason: str) -> None:
        raise RuntimeError("schedules.db locked")

    gateway.set_estop_hook(broken_hook)
    await gateway.emergency_stop(actor="test")
    gateway.reset_estop()
    await asyncio.sleep(0.25)

    grant = WriteGrant(
        grant_id="g1",
        task_id="t1",
        confirm_policy_hash=gateway.policy.confirm_policy_fingerprint(),
        estop_generation=gateway.estop_generation,
    )
    gateway.set_grant_verifier(lambda gid: grant if gid == "g1" else None)

    blocked = await gateway.write(command("r1", True), grant_id="g1")
    assert blocked.status is ReceiptStatus.CONFIRM_PENDING, "钩子失败后旧授权不能放行"

    gateway.set_estop_hook(lambda _actor, _reason: None)
    gateway.reset_estop()  # 重试钩子成功，清除"必须重新批准"标记
    applied = await gateway.write(command("r1", True), grant_id="g1")
    assert applied.status is ReceiptStatus.APPLIED


def test_sqlite_estop_missing_row_fails_closed(tmp_path: Path) -> None:
    state = SqliteEstopState(tmp_path / "estop_state.db")
    with sqlite3.connect(tmp_path / "estop_state.db") as conn:
        conn.execute("DELETE FROM shared_estop_state WHERE id = 1")
        conn.commit()

    with pytest.raises(sqlite3.DatabaseError):
        state.snapshot()
    with pytest.raises(sqlite3.DatabaseError):
        SqliteEstopState(tmp_path / "estop_state.db")

    gateway, registry, _ = make_rig()
    gateway.set_estop_state(state)
    assert gateway.halted is True


async def test_reset_estop_during_emergency_batch_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")
    original = device._write_point
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_write(point: str, value: object) -> None:
        started.set()
        await release.wait()
        await original(point, value)  # type: ignore[arg-type]

    monkeypatch.setattr(device, "_write_point", slow_write)
    task = asyncio.create_task(gateway.emergency_stop(actor="test"))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    gateway.reset_estop()
    assert gateway.halted is True, "急停批次在途时复位必须被拒绝"
    release.set()
    receipts = await task
    assert all(r.status is ReceiptStatus.APPLIED for r in receipts)
    assert gateway.halted is True
    gateway.reset_estop()
    assert gateway.halted is False


async def test_emergency_stop_hook_runs_without_blocking_hardware_dispatch() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    hook_started = threading.Event()
    hook_release = threading.Event()

    def slow_hook(_actor: str, _reason: str) -> None:
        hook_started.set()
        hook_release.wait(timeout=2.0)

    gateway.set_estop_hook(slow_hook)
    task = asyncio.create_task(gateway.emergency_stop(actor="test"))
    for _ in range(100):
        if factory.created[0].write_log:
            break
        await asyncio.sleep(0.005)
    assert factory.created[0].write_log, "硬件断开不能等待慢钩子"
    assert hook_started.is_set()
    hook_release.set()
    receipts = await task
    assert all(r.status is ReceiptStatus.APPLIED for r in receipts)


async def test_shared_estop_snapshot_is_read_off_event_loop() -> None:
    class SlowEstop:
        def snapshot(self) -> EstopSnapshot:
            time.sleep(0.05)
            return EstopSnapshot()

        def latch(self, moment: datetime) -> EstopSnapshot:
            return EstopSnapshot(halted=True, generation=1, estop_at=moment)

        def reset(self) -> EstopSnapshot:
            return EstopSnapshot()

    gateway, registry, _ = make_rig()
    await registry.connect_all()
    gateway.set_estop_state(SlowEstop())  # type: ignore[arg-type]
    ticks = 0

    async def probe() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.005)
            ticks += 1

    probe_task = asyncio.create_task(probe())
    try:
        receipt = await gateway.write(command("r1", True))
    finally:
        probe_task.cancel()
    assert receipt.status is ReceiptStatus.APPLIED
    assert ticks >= 10, "共享急停快照的阻塞读不能饿死事件循环"


# --------------------------------------------------------------------------- #
# 运行时装配：调度禁用也共享急停状态；ScheduleStore 失败不丢共享闩锁
# --------------------------------------------------------------------------- #


async def test_shared_estop_wired_when_scheduler_disabled(tmp_path: Path) -> None:
    config_dir = _minimal_config(
        tmp_path,
        runtime_yaml=(
            "state_refresh:\n  mode: pull\n"
            "audit:\n  enabled: false\n"
            "scheduler:\n  enabled: false\n"
        ),
    )
    runtime_a = build_runtime(config_dir, factory=MockTransportFactory())
    runtime_b = build_runtime(config_dir, factory=MockTransportFactory())
    assert runtime_a.gateway._shared_estop is not None
    assert runtime_b.gateway._shared_estop is not None
    assert runtime_a.gateway._shared_estop is not runtime_b.gateway._shared_estop

    await runtime_a.gateway.emergency_stop(actor="test")

    assert runtime_b.gateway.halted is True, "调度关闭时另一个进程也必须看到急停闩锁"


def test_schedule_store_failure_keeps_shared_estop_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import switchboard.config as config_mod

    config_dir = _minimal_config(
        tmp_path,
        runtime_yaml=(
            "state_refresh:\n  mode: pull\n"
            "audit:\n  enabled: false\n"
            "scheduler:\n  enabled: true\n"
        ),
    )

    def boom(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("schedules.db locked")

    monkeypatch.setattr(config_mod, "ScheduleStore", boom)
    runtime = build_runtime(config_dir, factory=MockTransportFactory())

    assert runtime.scheduler_store is None
    assert isinstance(runtime.gateway._shared_estop, SqliteEstopState)
    assert runtime.gateway._shared_estop.snapshot().halted is False


# --------------------------------------------------------------------------- #
# Runtime 生命周期与策略热更新并发
# --------------------------------------------------------------------------- #


async def test_runtime_start_cancellation_releases_resources(tmp_path: Path) -> None:
    config_dir = _minimal_config(
        tmp_path,
        runtime_yaml=(
            "state_refresh:\n  mode: pull\n"
            "audit:\n  enabled: false\n"
            "scheduler:\n  enabled: false\n"
        ),
    )
    runtime = build_runtime(config_dir, factory=MockTransportFactory())

    async def slow_prewarm(_results: dict) -> None:
        await asyncio.sleep(5)

    runtime._prewarm = slow_prewarm  # type: ignore[method-assign]
    task = asyncio.create_task(runtime.start())
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    transport = runtime.registry.get("board").transport
    assert transport.connected is False, "启动被取消也必须关闭已连接的传输层"


async def test_concurrent_policy_reload_does_not_apply_stale_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = _minimal_config(
        tmp_path,
        runtime_yaml=(
            "state_refresh:\n  mode: pull\n"
            "audit:\n  enabled: false\n"
            "scheduler:\n  enabled: false\n"
        ),
    )
    (config_dir / "policy.yaml").write_text(
        "rules:\n  - id: R-old\n    type: range\n    device: board\n"
        "    points: [dim]\n    min: 0\n    max: 50\n",
        encoding="utf-8",
    )
    runtime = build_runtime(config_dir, factory=MockTransportFactory())

    entered = threading.Event()
    allow_first = threading.Event()
    lock = threading.Lock()
    calls = {"n": 0}

    def fake_load():  # type: ignore[no-untyped-def]
        with lock:
            calls["n"] += 1
            index = calls["n"]
        if index == 1:
            entered.set()
            allow_first.wait(timeout=2.0)
            return PolicyConfig.model_validate(
                {
                    "rules": [
                        {
                            "id": "R-stale",
                            "type": "range",
                            "device": "board",
                            "points": ["dim"],
                            "min": 0,
                            "max": 60,
                        }
                    ]
                }
            )
        allow_first.set()
        return PolicyConfig.model_validate(
            {
                "rules": [
                    {
                        "id": "R-new",
                        "type": "range",
                        "device": "board",
                        "points": ["dim"],
                        "min": 0,
                        "max": 70,
                    }
                ]
            }
        )

    monkeypatch.setattr(runtime, "_load_policy_for_reload", fake_load)
    first = asyncio.create_task(runtime.reload_policy_async(actor="a"))
    assert await asyncio.to_thread(entered.wait, 1.0)
    second = asyncio.create_task(runtime.reload_policy_async(actor="b"))
    await second
    await first

    assert [rule.id for rule in runtime.policy.config.rules] == ["R-new"]
    assert any(
        record.event == "policy_reload_failed" for record in runtime.audit
    ), "被取代的旧快照重载要留下审计记录"


# --------------------------------------------------------------------------- #
# 设置：校验错误不回显密钥；额外字段/非有限数值装载期拒绝
# --------------------------------------------------------------------------- #


def test_settings_validation_error_does_not_echo_stored_secret(tmp_path: Path) -> None:
    (tmp_path / "llm.yaml").write_text(
        "default: fake\nproviders:\n  fake:\n    kind: openai_compat\n"
        "    base_url: https://example.invalid/v1\n    model: fake-model\n",
        encoding="utf-8",
    )
    secret = "sk-STORED-SECRET-ABC"
    save_provider(tmp_path, "fake", {"extra_headers": {"Authorization": secret}})

    with pytest.raises(SettingsError) as excinfo:
        save_provider(tmp_path, "fake", {"model": ""})

    assert secret not in str(excinfo.value)

    plaintext_key = "sk-PLAINTEXT-KEY-XYZ"
    (tmp_path / "llm.yaml").write_text(
        "default: fake\nproviders:\n  fake:\n    kind: openai_compat\n"
        "    base_url: https://example.invalid/v1\n    model: ''\n",
        encoding="utf-8",
    )
    (tmp_path / "llm.local.yaml").write_text(
        yaml.safe_dump(
            {"providers": {"fake": {"api_key": plaintext_key}}}, sort_keys=False
        ),
        encoding="utf-8",
    )
    with pytest.raises(SettingsError) as excinfo2:
        load_llm_config(tmp_path)
    assert plaintext_key not in str(excinfo2.value)


def test_format_validation_error_strips_input_payload() -> None:
    secret = "sk-SUPER-SECRET-123"
    with pytest.raises(ValidationError) as excinfo:
        ProviderConfig.model_validate(
            {
                "kind": "openai_compat",
                "model": "m",
                "base_url": None,
                "extra_headers": {"Authorization": secret},
            }
        )
    assert secret not in format_validation_error(excinfo.value)
    assert "base_url" in format_validation_error(excinfo.value)


def test_runtime_settings_reject_unknown_keys_and_nonfinite_numbers(
    tmp_path: Path,
) -> None:
    for raw in (
        {"scheduler": {"enabeld": True}},
        {"audit": {"enabeld": False}},
        {"audit": {"rotate_mb": float("inf")}},
        {"state_refresh": {"interval_s": float("nan")}},
        {"history": {"sample_interval_s": float("inf")}},
    ):
        with pytest.raises(ValidationError):
            RuntimeSettings.model_validate(raw)

    (tmp_path / "runtime.yaml").write_text(
        "audit:\n  rotate_mb: .inf\n", encoding="utf-8"
    )
    with pytest.raises(SettingsError):
        load_runtime_settings(tmp_path)
    (tmp_path / "runtime.yaml").write_text(
        "scheduler:\n  enabeld: true\n", encoding="utf-8"
    )
    with pytest.raises(SettingsError):
        load_runtime_settings(tmp_path)


def test_explicit_settings_without_estop_section_do_not_touch_shared_state(
    tmp_path: Path,
) -> None:
    config_dir = _minimal_config(
        tmp_path,
        runtime_yaml="state_refresh:\n  mode: pull\naudit:\n  enabled: false\n",
    )
    runtime = build_runtime(
        config_dir,
        factory=MockTransportFactory(),
        settings=RuntimeSettings(
            state_refresh=StateRefreshSettings(mode="pull"),
            audit=AuditSettings(enabled=False),
        ),
    )
    assert runtime.gateway._shared_estop is None
