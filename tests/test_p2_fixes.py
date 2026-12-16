"""P2 收尾项（docs/completion-plan.md §4）的回归。

覆盖：确认密钥跨进程、CLI 风险等级、模拟量急停、审计降级恢复、
会话关闭、Skill run 路径、poller 退避、回读质量保持。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from support import (
    PROFILE,
    command,
    make_context,
    make_resolver,
    make_rig,
    scene_config,
)

from switchboard import cli
from switchboard.agent.llm import LLMTurn
from switchboard.agent.session import AgentSession
from switchboard.config import CONFIRM_SECRET_ENV, build_runtime
from switchboard.devices.profile import DeviceProfile
from switchboard.errors import TransportUnavailable
from switchboard.models import (
    DeviceCommand,
    PointReading,
    Quality,
    ReceiptStatus,
)
from switchboard.policy.audit import AuditLog, JsonlSink
from switchboard.settings import AuditSettings, RuntimeSettings, StateRefreshSettings
from switchboard.skills.builtin.emergency import EmergencyStopArgs, EmergencyStopSkill
from switchboard.skills.builtin.meter import (
    ListDevicesArgs,
    ListDevicesSkill,
    ReadMeterArgs,
    ReadMeterSkill,
)
from switchboard.skills.registry import SkillRegistry
from switchboard.state.poller import StatePoller
from switchboard.transport.mock import MockTransportFactory


def _runtime():
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
    )
    return build_runtime("config", factory=MockTransportFactory(), settings=settings)


def _cmd() -> DeviceCommand:
    return DeviceCommand(
        device_id="relay_board_1", point="relay_3", value=True, actor="test"
    )


# --------------------------------------------------------------------------- #
# P2.1 CLI 风险等级与确认密钥
# --------------------------------------------------------------------------- #


def test_confirm_secret_is_shared_across_processes(monkeypatch) -> None:
    """设置同一密钥后，一个进程签发的 token 另一个进程能校验。"""
    monkeypatch.setenv(CONFIRM_SECRET_ENV, "shared-secret-0123456789abcdefghij")
    first, second = _runtime(), _runtime()
    cmd = _cmd()

    token = first.policy.make_token(cmd, "risk_threshold")

    assert second.policy.verify_token(token, cmd) == "risk_threshold"


def test_confirm_tokens_do_not_cross_processes_without_secret(monkeypatch) -> None:
    monkeypatch.delenv(CONFIRM_SECRET_ENV, raising=False)
    first, second = _runtime(), _runtime()
    cmd = _cmd()

    token = first.policy.make_token(cmd, "risk_threshold")

    assert second.policy.verify_token(token, cmd) is None, "随机密钥下 token 不应跨进程有效"


def test_cli_set_exposes_risk_level() -> None:
    args = cli._build_parser().parse_args(["set", "d", "p", "on", "--risk", "high"])

    assert args.risk == "high"


# --------------------------------------------------------------------------- #
# P2.2 模拟量急停语义
# --------------------------------------------------------------------------- #


async def test_emergency_stop_zeroes_writable_analog_outputs() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    assert (await gateway.write(command("dim", 60))).ok

    receipts = await gateway.emergency_stop(actor="estop")

    dim = next(receipt for receipt in receipts if receipt.point == "dim")
    assert dim.status is ReceiptStatus.APPLIED
    assert dim.final == 0, "模拟量输出在急停时应当归零（或回到下限）"
    assert (await gateway.read("board", "dim")).value == 0


async def test_emergency_value_override_and_opt_out() -> None:
    profile = {
        **PROFILE,
        "points": {
            **PROFILE["points"],
            "dim": {**PROFILE["points"]["dim"], "emergency_value": 5},
            "fan": {
                "kind": "holding_register",
                "address": 11,
                "dtype": "uint16",
                "min_value": 0,
                "max_value": 100,
                "emergency_stop": False,
            },
        },
    }
    gateway, registry, _ = make_rig(profile=profile)
    await registry.connect_all()

    receipts = await gateway.emergency_stop(actor="estop")
    by_point = {receipt.point: receipt for receipt in receipts}

    assert by_point["dim"].final == 5, "显式 emergency_value 优先于默认安全值"
    assert "fan" not in by_point, "emergency_stop=false 的点不纳入急停"


def test_emergency_value_must_stay_in_range() -> None:
    profile = {
        **PROFILE,
        "points": {
            **PROFILE["points"],
            "dim": {**PROFILE["points"]["dim"], "emergency_value": 150},
        },
    }

    with pytest.raises(ValueError, match="emergency_value"):
        DeviceProfile.model_validate(profile)


# --------------------------------------------------------------------------- #
# P2.3 审计降级恢复
# --------------------------------------------------------------------------- #


async def test_jsonl_sink_recovers_after_disk_becomes_writable(tmp_path) -> None:
    path = tmp_path / "audit.jsonl"
    path.mkdir()  # 目录不能被当作文件打开

    sink = JsonlSink(path, retry_delay_s=0.01)
    gateway, registry, _ = make_rig(audit=AuditLog(sink=sink))
    await registry.connect_all()
    await sink.start()

    assert sink.degraded
    first = await gateway.write(command("r1", True))
    assert first.audit_ok is False, "降级时回执必须标出来"

    path.rmdir()  # 磁盘/权限恢复
    for _ in range(300):
        if not sink.degraded:
            break
        await asyncio.sleep(0.01)

    assert not sink.degraded, "写入恢复后降级标记要自动清除"
    second = await gateway.write(command("r2", True))
    assert second.audit_ok is True

    await sink.stop()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 2, "降级期间入队的记录要在恢复后补写"


# --------------------------------------------------------------------------- #
# P2.4 会话生命周期
# --------------------------------------------------------------------------- #


class _FakeLLM:
    def __init__(self) -> None:
        self.closed = False

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMTurn:
        raise AssertionError("测试不应真的调用模型")

    async def aclose(self) -> None:
        self.closed = True


async def test_agent_session_aclose_closes_llm() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    llm = _FakeLLM()
    session = AgentSession(
        llm=llm,
        skills=SkillRegistry([]),
        registry=registry,
        resolver=make_resolver(registry),
        gateway=gateway,
        shadow=gateway.shadow,
    )

    await session.aclose()

    assert llm.closed


# --------------------------------------------------------------------------- #
# P2.6 Skill run 路径
# --------------------------------------------------------------------------- #


async def test_read_meter_reads_named_signals() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    result = await ReadMeterSkill().run(ReadMeterArgs(targets=["dimmer"]), ctx)

    assert result.ok
    assert "dimmer = 0" in result.summary
    assert result.data["degraded"] is False
    assert result.data["readings"][0]["quality"] == "good"


async def test_read_meter_rejects_unknown_signal() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    result = await ReadMeterSkill().run(ReadMeterArgs(targets=["garage"]), ctx)

    assert not result.ok
    assert "garage" in result.summary
    assert "dimmer" in result.summary, "错误信息要列出可用信号名"


async def test_read_meter_marks_degraded_quality() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)
    factory.created[0].offline = True

    result = await ReadMeterSkill().run(ReadMeterArgs(targets=["dimmer"]), ctx)

    assert result.ok, "读失败也要如实返回读数与 quality，而不是抛给模型"
    assert result.data["degraded"] is True
    assert result.data["readings"][0]["quality"] == "error"


async def test_list_devices_includes_signals_and_scenes() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry, scenes=scene_config())

    result = await ListDevicesSkill().run(ListDevicesArgs(), ctx)

    assert "board" in result.summary
    assert "测试灯" in result.summary
    assert "离家" in result.summary
    assert set(result.data["scenes"]) == {"away", "night"}


async def test_emergency_skill_runs_through_gateway() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    result = await EmergencyStopSkill().run(EmergencyStopArgs(), ctx)

    assert result.ok
    assert result.receipts
    assert all(receipt.status is ReceiptStatus.APPLIED for receipt in result.receipts)


# --------------------------------------------------------------------------- #
# P2.7 poller 退避
# --------------------------------------------------------------------------- #


class _FlakyGateway:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def read(self, device_id: str, point: str) -> PointReading:
        self.calls.append(device_id)
        if device_id == "bad":
            raise TransportUnavailable("总线掉线")
        return PointReading(device_id=device_id, point=point, value=0)


async def test_poller_backs_off_failing_device() -> None:
    gateway = _FlakyGateway()
    poller = StatePoller(
        gateway,  # type: ignore[arg-type]
        [("bad", "p"), ("good", "p")],
        interval_s=0.01,
        max_consecutive_errors=2,
    )

    await poller._tick()
    await poller._tick()
    await poller._tick()

    assert gateway.calls.count("bad") == 2, "连续失败达到阈值后要跳过，不能每个 tick 都等超时"
    assert gateway.calls.count("good") == 3, "健康设备不受退避影响"


# --------------------------------------------------------------------------- #
# P2.9 回读质量保持
# --------------------------------------------------------------------------- #


async def test_write_keeps_readback_quality(monkeypatch) -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    device = registry.get("board")
    await gateway.read("board", "r1")  # 预热，避免写前再读一次

    async def degraded(point: str) -> PointReading:
        return PointReading(
            device_id="board", point=point, value=True, quality=Quality.ERROR
        )

    monkeypatch.setattr(device, "read_point", degraded)

    receipt = await gateway.write(command("r1", True))

    # P3-13：ERROR 质量的回读不是"写成功"的证据。
    assert receipt.status is ReceiptStatus.UNVERIFIED
    assert receipt.ok is False
    assert receipt.verified is None
    reading = gateway.shadow.get("board", "r1")
    assert reading is not None
    assert reading.quality is Quality.ERROR, "回读带回的 error 质量不能被无条件改回 good"
