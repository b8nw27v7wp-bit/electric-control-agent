"""代码审查（coderevieproblem.md）P0/P1/P2 修复的回归。

每个用例对应一条审查结论：急停写栅栏、NaN fail-open、整数位宽、
float32 回读容差、pull 刷新、未知点回执、--no-verify、审计恢复等。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from support import PROFILE, command, interlock_config, make_resolver, make_rig

from switchboard.config import build_runtime, validate_policy
from switchboard.devices.profile import DeviceProfile, PointSpec
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import LLMError, PolicyConfigError, ProfileError, ProtocolError
from switchboard.gateway import CommandGateway
from switchboard.models import (
    DataType,
    DeviceCommand,
    PointKind,
    PointReading,
    Quality,
    ReceiptStatus,
    utcnow,
)
from switchboard.policy.audit import (
    AuditLog,
    AuditRecord,
    JsonlSink,
    read_audit_log,
    read_jsonl,
)
from switchboard.policy.engine import InterlockCondition, PolicyConfig, PolicyEngine
from switchboard.state.poller import StatePoller
from switchboard.state.shadow import ShadowState
from switchboard.transport.mock import MockTransport, MockTransportFactory

# --------------------------------------------------------------------------- #
# P0-1 急停写栅栏与停机闩锁
# --------------------------------------------------------------------------- #


async def test_estop_aborts_inflight_batch_and_latches(monkeypatch) -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    device = registry.get("board")
    original = device._write_point

    async def slow_write(point: str, value: object) -> None:
        await asyncio.sleep(0.02)
        await original(point, value)  # type: ignore[arg-type]

    monkeypatch.setattr(device, "_write_point", slow_write)

    batch_task = asyncio.create_task(
        gateway.write_many([command("r1", True), command("r2", True), command("dim", 10)])
    )
    await asyncio.sleep(0.005)  # 让批次在第一个点上"在途"
    estop_task = asyncio.create_task(gateway.emergency_stop(actor="test"))

    batch = await batch_task
    receipts = await estop_task

    assert any(
        receipt.decision is not None and receipt.decision.rule_id == "estop_abort"
        for receipt in batch
    ), "急停后旧批次剩余命令必须中止"
    assert all(receipt.status is ReceiptStatus.APPLIED for receipt in receipts)

    # 急停排在旧批次之后执行，所有可写输出最终必须断开/归零。
    assert (await gateway.read("board", "r1")).value is False
    assert (await gateway.read("board", "r2")).value is False
    assert (await gateway.read("board", "dim")).value == 0

    blocked = await gateway.write(command("r1", True))
    assert blocked.status is ReceiptStatus.REJECTED
    assert blocked.decision is not None and blocked.decision.rule_id == "estop_latch"

    gateway.reset_estop()
    await asyncio.sleep(0.25)  # 让档案 min_interval(200ms) 过去
    assert (await gateway.write(command("r1", True))).status is ReceiptStatus.APPLIED


async def test_estop_invalidates_pending_confirmation() -> None:
    gateway, registry, _ = make_rig(PolicyConfig.model_validate({"confirm_threshold": "low"}))
    await registry.connect_all()

    pending = await gateway.write(command("r1", True))
    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision is not None and pending.decision.confirm_token
    token = pending.decision.confirm_token

    await gateway.emergency_stop(actor="test")
    latched = await gateway.confirm(command("r1", True), token)
    assert latched.status is ReceiptStatus.REJECTED
    assert latched.decision is not None and latched.decision.rule_id == "estop_latch"

    gateway.reset_estop()
    stale = await gateway.confirm(command("r1", True), token)
    assert stale.status is ReceiptStatus.REJECTED
    assert stale.decision is not None and stale.decision.rule_id == "confirm_token"


# --------------------------------------------------------------------------- #
# P1-1 NaN / Inf fail-open
# --------------------------------------------------------------------------- #


NAN_PROFILE = {
    "id": "board",
    "transport": {"kind": "mock", "initial": {}},
    "points": {
        "r1": {"kind": "coil", "address": 0, "dtype": "bool"},
        "cond": {
            "kind": "holding_register",
            "address": 20,
            "dtype": "float32",
            "writable": False,
        },
    },
}


def _nonfinite_config() -> PolicyConfig:
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "IL-nan",
                    "type": "interlock",
                    "when": {"device": "board", "point": "cond", "above": 1},
                    "deny": {"device": "board", "points": ["r1"]},
                }
            ]
        }
    )


async def test_nan_reading_is_error_and_interlock_fails_closed() -> None:
    gateway, registry, factory = make_rig(_nonfinite_config(), profile=NAN_PROFILE)
    await registry.connect_all()
    factory.created[0].seed_words(PointKind.HOLDING_REGISTER, 20, [0x7FC0, 0x0000])

    reading = await gateway.read("board", "cond")

    assert reading.quality is Quality.ERROR, "float32 NaN 必须是 error，不能是 good"
    receipt = await gateway.write(command("r1", True))
    assert receipt.status is ReceiptStatus.REJECTED
    assert receipt.decision is not None and receipt.decision.rule_id == "IL-nan"


def test_nonfinite_values_are_rejected_before_encoding() -> None:
    spec = PointSpec(
        name="p", kind=PointKind.HOLDING_REGISTER, address=0, dtype=DataType.FLOAT32
    )

    with pytest.raises(ProfileError):
        spec.encode(float("nan"))
    with pytest.raises(ProfileError):
        spec.check_range(float("inf"))
    with pytest.raises(ValidationError):
        DeviceCommand(device_id="board", point="p", value=float("nan"), actor="t")


# --------------------------------------------------------------------------- #
# P1-3 整数位宽
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("dtype", "value"),
    [
        (DataType.UINT16, 70000),
        (DataType.UINT16, -1),
        (DataType.INT16, 40000),
        (DataType.INT16, -40000),
    ],
)
def test_integer_encode_rejects_out_of_width_values(dtype: DataType, value: float) -> None:
    spec = PointSpec(name="p", kind=PointKind.HOLDING_REGISTER, address=0, dtype=dtype)

    with pytest.raises(ProfileError, match="可表示范围"):
        spec.encode(value)


def test_profile_load_rejects_unrepresentable_bounds() -> None:
    with pytest.raises(ProfileError):
        DeviceProfile.model_validate(
            {
                **NAN_PROFILE,
                "points": {
                    "r1": {
                        "kind": "holding_register",
                        "address": 0,
                        "dtype": "uint16",
                        "min_value": 0,
                        "max_value": 70000,
                    }
                },
            }
        )


# --------------------------------------------------------------------------- #
# P1-4 float32 回读容差
# --------------------------------------------------------------------------- #


FLOAT_PROFILE = {
    "id": "board",
    "transport": {"kind": "mock", "initial": {}},
    "points": {
        "level": {
            "kind": "holding_register",
            "address": 30,
            "dtype": "float32",
            "min_interval": "100ms",
        }
    },
}


async def test_float32_readback_uses_relative_tolerance(monkeypatch) -> None:
    gateway, registry, factory = make_rig(profile=FLOAT_PROFILE)
    await registry.connect_all()
    device = registry.get("board")
    spec = device.spec("level")

    async def drifted_write(point: str, value: object) -> None:
        # 设备实际停在 21.5，而不是请求的 21.0
        factory.created[0].seed_words(
            PointKind.HOLDING_REGISTER, spec.address, spec.encode(21.5)
        )

    monkeypatch.setattr(device, "_write_point", drifted_write)

    receipt = await gateway.write(command("level", 21.0))

    assert receipt.status is ReceiptStatus.VERIFY_MISMATCH, (
        "float32 没有量化步长，半个 scale 的容差会把 21.5 当成 21.0"
    )
    assert receipt.verified is False


# --------------------------------------------------------------------------- #
# P1-2 pull 模式下写前刷新互锁条件点
# --------------------------------------------------------------------------- #


STALE_PROFILE = {
    "id": "board",
    "transport": {"kind": "mock", "initial": {"r1": False, "gate": False}},
    "points": {
        "r1": {"kind": "coil", "address": 0, "dtype": "bool", "min_interval": "100ms"},
        "gate": {
            "kind": "coil",
            "address": 5,
            "dtype": "bool",
            "writable": False,
            "stale_after": "50ms",
        },
    },
}


async def test_pull_mode_refreshes_stale_interlock_points() -> None:
    gateway, registry, _ = make_rig(interlock_config(), profile=STALE_PROFILE)
    await registry.connect_all()
    await gateway.read("board", "gate")  # gate = False
    await asyncio.sleep(0.08)  # 超过 stale_after

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.APPLIED, (
        "pull 模式不刷新条件点会让互锁在 stale 后永久拒绝写入"
    )


# --------------------------------------------------------------------------- #
# P1-9 策略引用校验
# --------------------------------------------------------------------------- #


async def test_policy_references_are_validated_at_load() -> None:
    _, registry, _ = make_rig()
    config = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "RG-typo",
                    "type": "range",
                    "device": "boardd",
                    "points": ["dim"],
                    "min": 0,
                }
            ]
        }
    )

    with pytest.raises(PolicyConfigError, match="boardd"):
        validate_policy(config, registry)


async def test_interlock_when_point_typo_is_rejected() -> None:
    _, registry, _ = make_rig()
    config = PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "IL-typo",
                    "type": "interlock",
                    "when": {"device": "board", "point": "gat3", "equals": True},
                    "deny": {"device": "board", "points": ["r1"]},
                }
            ]
        }
    )

    with pytest.raises(PolicyConfigError, match="gat3"):
        validate_policy(config, registry)


# --------------------------------------------------------------------------- #
# P2-3 未知设备/点返回回执而不是异常
# --------------------------------------------------------------------------- #


async def test_unknown_device_and_point_return_rejected_receipts() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    ghost = await gateway.write(
        DeviceCommand(device_id="ghost", point="x", value=True, actor="test")
    )
    assert ghost.status is ReceiptStatus.REJECTED
    assert ghost.decision is not None and ghost.decision.rule_id == "static"
    assert ghost.transport == ""

    bad_point = await gateway.write(command("nope", True))
    assert bad_point.status is ReceiptStatus.REJECTED
    assert bad_point.decision is not None and bad_point.decision.rule_id == "static"
    assert len(gateway.audit) == 2


# --------------------------------------------------------------------------- #
# P2-6 --no-verify 语义
# --------------------------------------------------------------------------- #


async def test_no_verify_marks_unverified_and_keeps_shadow_clean() -> None:
    profile = DeviceProfile.model_validate(PROFILE)
    factory = MockTransportFactory()
    registry = DeviceRegistry.build({"board": profile}, factory)
    gateway = CommandGateway(
        registry, PolicyEngine(PolicyConfig(), registry), ShadowState(), verify_readback=False
    )
    await registry.connect_all()

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.UNVERIFIED
    assert receipt.ok is False
    assert receipt.verified is None
    cached = gateway.shadow.get("board", "r1")
    assert cached is not None
    assert cached.value is False, "没有回读证据时不得用请求值（True）伪造影子状态"
    assert cached.quality is Quality.STALE, "写前读数在跳过回读后不能再标 good"


# --------------------------------------------------------------------------- #
# P2-7 点级协议错误不拖累整台设备
# --------------------------------------------------------------------------- #


class _PointGateway:
    def __init__(self) -> None:
        self.calls: dict[str, int] = {}

    async def read(self, device_id: str, point: str) -> PointReading:
        self.calls[point] = self.calls.get(point, 0) + 1
        if point == "bad":
            return PointReading(
                device_id=device_id,
                point=point,
                value=0,
                quality=Quality.ERROR,
                error=ProtocolError.__name__,
            )
        return PointReading(device_id=device_id, point=point, value=0)


async def test_poller_backs_off_bad_point_not_whole_device() -> None:
    gateway = _PointGateway()
    now = [0.0]
    poller = StatePoller(
        gateway,  # type: ignore[arg-type]
        [("dev", "bad"), ("dev", "good")],
        interval_s=1.0,
        max_consecutive_errors=2,
        clock=lambda: now[0],
    )

    await poller._tick()
    now[0] = 2.0
    await poller._tick()
    now[0] = 3.0
    await poller._tick()

    assert gateway.calls["bad"] == 2, "确定性点级错误只退避该点"
    assert gateway.calls["good"] == 3, "同设备其它点不受退避影响"


# --------------------------------------------------------------------------- #
# P2-15 Mock 点表边界
# --------------------------------------------------------------------------- #


async def test_mock_rejects_addresses_outside_profile_layout() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")

    with pytest.raises(ProtocolError, match="非法数据地址"):
        await device.transport.read(PointKind.COIL, 50, 1)

    with pytest.raises(ProtocolError, match="非法数据地址"):
        await device.transport.write(PointKind.HOLDING_REGISTER, 90, [1])


# --------------------------------------------------------------------------- #
# P2-10 / P2-25 token 与字段严格性
# --------------------------------------------------------------------------- #


def test_verify_token_survives_non_ascii_signature() -> None:
    gateway, registry, _ = make_rig()
    cmd = command("r1", True)

    assert gateway.policy.verify_token("risk.9999999999.汉", cmd) is None
    token = gateway.policy.make_token(cmd, "risk_threshold")
    assert gateway.policy.verify_token(token, cmd) == "risk_threshold"


def test_security_fields_are_forbidden_when_misspelled() -> None:
    with pytest.raises(ValidationError):
        PointSpec(
            name="p",
            kind=PointKind.HOLDING_REGISTER,
            address=0,
            dtype=DataType.UINT16,
            max_vlaue=100,  # type: ignore[call-arg]
        )
    with pytest.raises(ValidationError):
        DeviceProfile.model_validate(
            {**PROFILE, "exclusive_wirte": False}
        )


# --------------------------------------------------------------------------- #
# P3-1 截断的审计文件
# --------------------------------------------------------------------------- #


def test_read_jsonl_survives_truncated_utf8(tmp_path: Path) -> None:
    record = AuditRecord(
        command_id="cmd-1",
        actor="test",
        device="board",
        point="r1",
        requested=True,
        status=ReceiptStatus.APPLIED,
    )
    path = tmp_path / "audit.jsonl"
    # 第二条记录截断在中文的 UTF-8 多字节序列中间
    path.write_bytes(record.to_jsonl().encode("utf-8") + b"\n" + b'{"ts":"2026-\xe4\xb8')

    records, problems = read_jsonl(path)

    assert len(records) == 1
    assert problems and "第 2 行" in problems[0]


# --------------------------------------------------------------------------- #
# P2-19 会话历史裁剪
# --------------------------------------------------------------------------- #


def test_trim_history_keeps_tool_pairing() -> None:
    from switchboard.agent.session import _trim_history

    messages = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1"}]},
        {"role": "user", "content": "新问题"},
        {"role": "assistant", "content": "回答"},
    ]

    _trim_history(messages, 3)

    assert [message["content"] for message in messages] == ["新问题", "回答"]


# --------------------------------------------------------------------------- #
# P1-1 状态接口对 NaN 的序列化
# --------------------------------------------------------------------------- #


async def test_state_endpoint_serializes_nan_without_500(tmp_path: Path) -> None:
    import shutil

    import httpx

    from switchboard.server import create_app
    from switchboard.settings import (
        AuditSettings,
        LLMConfig,
        RuntimeSettings,
        StateRefreshSettings,
    )

    # 默认机房档案只剩 16 位/位点；用临时配置里的一块 float32 测试表驱动 NaN 编码。
    config_dir = tmp_path / "config"
    shutil.copytree(Path(__file__).resolve().parent.parent / "config", config_dir)
    (config_dir / "devices" / "nan_probe.yaml").write_text(
        """
id: nan_probe
transport:
  kind: mock
points:
  power: {kind: holding_register, address: 100, dtype: float32, unit: kW}
""",
        encoding="utf-8",
    )
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
    )
    runtime = build_runtime(config_dir, factory=MockTransportFactory(), settings=settings)
    app = create_app(runtime, LLMConfig())

    async with app.router.lifespan_context(app):
        transport = runtime.registry.get("nan_probe").transport
        assert isinstance(transport, MockTransport)
        # float32 的 NaN 编码：0x7FC00000
        transport.seed_words(PointKind.HOLDING_REGISTER, 100, [0x7FC0, 0x0000])
        await runtime.gateway.read("nan_probe", "power")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.get("/api/state")

        assert response.status_code == 200
        devices = {device["id"]: device for device in response.json()["devices"]}
        power = next(
            point for point in devices["nan_probe"]["points"] if point["name"] == "power"
        )
        assert power["value"] is None
        assert power["quality"] == "error"


# --------------------------------------------------------------------------- #
# P2-19 上下文超限不自动重放已执行的工具
# --------------------------------------------------------------------------- #


class _OverflowAfterToolLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, *, system, messages, tools):
        from switchboard.agent.llm import LLMTurn, ToolCall

        self.calls += 1
        if self.calls == 1:
            return LLMTurn(
                tool_calls=[
                    ToolCall(
                        id="t1",
                        name="set_switch",
                        arguments={"target": "light", "on": True},
                    )
                ]
            )
        raise LLMError("maximum context length exceeded")


async def test_context_overflow_does_not_replay_executed_tools() -> None:
    from switchboard.agent.session import AgentSession
    from switchboard.config import default_skills
    from switchboard.skills.registry import SkillRegistry

    gateway, registry, _ = make_rig()
    await registry.connect_all()
    llm = _OverflowAfterToolLLM()
    session = AgentSession(
        llm=llm,  # type: ignore[arg-type]
        skills=SkillRegistry(default_skills()),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
        session_id="test",
    )

    with pytest.raises(LLMError, match="已清空历史"):
        await session.send("把灯打开")

    assert llm.calls == 2, "不能自动重跑已执行过工具的轮次"
    assert gateway.shadow.get("board", "r1").value is True, "工具只执行一次"
    assert session.history == [], "超限后清空历史，下一次输入可以继续"


# --------------------------------------------------------------------------- #
# 互锁操作符分支
# --------------------------------------------------------------------------- #


def test_interlock_operator_branches() -> None:
    def reading(value: object) -> PointReading:
        return PointReading(device_id="d", point="p", value=value)  # type: ignore[arg-type]

    assert InterlockCondition(device="d", point="p", above=10).matches(reading(11)) is True
    assert InterlockCondition(device="d", point="p", above=10).matches(reading(10)) is False
    assert InterlockCondition(device="d", point="p", below=10).matches(reading(9)) is True
    assert InterlockCondition(device="d", point="p", below=10).matches(reading(10)) is False
    assert (
        InterlockCondition(device="d", point="p", in_=(0, 2)).matches(reading(2)) is True
    )
    assert (
        InterlockCondition(device="d", point="p", in_=(0, 2)).matches(reading(1)) is False
    )
    # NaN 与阈值的比较恒为 False；不可信读数必须按"条件成立"处理。
    assert (
        InterlockCondition(device="d", point="p", above=1).matches(reading(float("nan")))
        is True
    )


# --------------------------------------------------------------------------- #
# P2-8 陈旧判定用单调时钟
# --------------------------------------------------------------------------- #


def test_staleness_uses_monotonic_clock_not_wall_clock() -> None:
    """墙钟被向前步进时，旧读数不能因为 read_at 变"久远"被误判；
    反过来，单调时钟真的过了阈值就必须 stale。"""
    mono = [100.0]
    shadow = ShadowState(clock=lambda: mono[0])
    shadow.update(
        PointReading(
            device_id="board",
            point="r1",
            value=True,
            # 读数是"刚刚"取的，但墙钟随后被向前拨了一小时。
            read_at=utcnow() - timedelta(hours=1),
            read_mono=100.0,
        )
    )

    mono[0] = 101.0
    assert shadow.aged("board", "r1", timedelta(seconds=2)).quality is Quality.GOOD

    mono[0] = 110.0
    assert shadow.aged("board", "r1", timedelta(seconds=2)).quality is Quality.STALE


def test_readings_without_monotonic_clock_fall_back_to_wall_clock() -> None:
    shadow = ShadowState()
    shadow.update(
        PointReading(
            device_id="board",
            point="r1",
            value=True,
            read_at=utcnow() - timedelta(seconds=10),
        )
    )

    assert shadow.aged("board", "r1", timedelta(seconds=2)).quality is Quality.STALE


async def test_read_failure_preserves_last_read_timestamp() -> None:
    """读失败时旧读数不能被伪装成"刚读到"：read_at 与单调时刻都保留。"""
    gateway, registry, factory = make_rig()
    await registry.connect_all()

    good = await gateway.read("board", "r1")
    assert good.read_mono is not None

    factory.created[0].exception_code = 5
    failed = await gateway.read("board", "r1")

    assert failed.quality is Quality.ERROR
    assert failed.read_at == good.read_at
    assert failed.read_mono == good.read_mono


# --------------------------------------------------------------------------- #
# P3-2 轮转在 Windows 跨进程占用下改走分片，读取端合并活动文件与分片
# --------------------------------------------------------------------------- #


async def test_rotation_fallback_keeps_records_readable(tmp_path, monkeypatch) -> None:
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path, rotate_bytes=1024, keep=100)
    gateway, registry, _ = make_rig(audit=AuditLog(sink=sink))
    await registry.connect_all()
    await sink.start()

    def deny_rename(self: Path, target: Path) -> None:
        raise PermissionError("另一个进程正打开活动文件")

    monkeypatch.setattr(Path, "rename", deny_rename)
    for value in range(30):
        await gateway.write(command("dim", value % 100))
    await sink.stop()
    monkeypatch.undo()

    assert path.exists(), "活动文件必须保留"
    assert list(tmp_path.glob("audit-*.jsonl")), "rename 失败时必须切到新分片"
    records, problems = read_audit_log(path)
    assert not problems
    assert len(records) == 30, "活动文件 + 分片必须能看到全部记录"
    assert [record.requested for record in records] == [value % 100 for value in range(30)]


def test_audit_files_expands_rotated_layout(tmp_path) -> None:
    from switchboard.policy.audit import audit_files

    base = tmp_path / "audit.jsonl"
    base.write_text("", encoding="utf-8")
    (tmp_path / "audit-20261210-120000.jsonl").write_text("", encoding="utf-8")
    unrelated = tmp_path / "other.jsonl"
    unrelated.write_text("", encoding="utf-8")

    assert {item.name for item in audit_files(base)} == {
        "audit.jsonl",
        "audit-20261210-120000.jsonl",
    }


# --------------------------------------------------------------------------- #
# P3-6 急停授权不经过 DeviceCommand
# --------------------------------------------------------------------------- #


def test_device_command_cannot_carry_emergency_authority() -> None:
    with pytest.raises(ValidationError):
        DeviceCommand(
            device_id="board",
            point="r1",
            value=True,
            actor="test",
            emergency=True,  # type: ignore[call-arg]
        )


async def test_emergency_receipts_and_audit_are_marked() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    # 普通写入的回执不能被标成急停。
    regular = await gateway.write(command("r1", True))
    assert regular.status is ReceiptStatus.APPLIED
    assert regular.emergency is False

    receipts = await gateway.emergency_stop(actor="test")

    assert receipts
    assert all(receipt.emergency for receipt in receipts)
    estop_records = [record for record in gateway.audit if record.emergency]
    assert len(estop_records) == len(receipts)


# --------------------------------------------------------------------------- #
# P2-23 默认配置下确认通道可达
# --------------------------------------------------------------------------- #


async def test_default_policy_requires_confirmation_for_pump() -> None:
    from switchboard.settings import (
        AuditSettings,
        RuntimeSettings,
        StateRefreshSettings,
    )

    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
    )
    runtime = build_runtime("config", factory=MockTransportFactory(), settings=settings)
    await runtime.start()
    try:
        pending = await runtime.gateway.write(
            DeviceCommand(
                device_id="dhw_plant",
                point="dhw_low_zone_pump_enable",
                value=False,
                actor="agent:test",
            )
        )
        assert pending.status is ReceiptStatus.CONFIRM_PENDING
        assert pending.decision is not None and pending.decision.rule_id == "CF-dhw"
        assert pending.decision.confirm_token

        # 默认场景/新风调节仍然直接执行：确认规则不能把整个系统变成"每步都点确认"。
        allowed = await runtime.gateway.write(
            DeviceCommand(
                device_id="fresh_air_plant",
                point="fresh_air_unit_1_enable",
                value=False,
                actor="agent:test",
            )
        )
        assert allowed.status is ReceiptStatus.APPLIED
    finally:
        await runtime.stop()
