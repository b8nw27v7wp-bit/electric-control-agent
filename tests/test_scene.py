"""场景 Skill（harness-plan M3.2–M3.5）。

要证明的是「一次意图 → 多条命令 → 整批判定 → 部分失败如实报告」这条路径，
特别是**部分成功不许被说成全部成功**。
"""

from __future__ import annotations

from support import interlock_config, make_context, make_rig, scene_config

from switchboard.models import PointKind, ReceiptStatus, Scene, SceneStep
from switchboard.policy.engine import PolicyConfig
from switchboard.skills.builtin.scene import SetSceneArgs, SetSceneSkill
from switchboard.skills.builtin.switch import SetLevelArgs, SetLevelSkill


async def run_scene(rig, name: str, *, scenes=None):
    gateway, registry, _ = rig
    ctx = make_context(gateway, registry, scenes=scenes or scene_config())
    return await SetSceneSkill().run(SetSceneArgs(scene=name), ctx)


# --------------------------------------------------------------------------- #
# 命令组装
# --------------------------------------------------------------------------- #


async def test_scene_expands_to_ordered_commands() -> None:
    rig = make_rig()
    await rig[1].connect_all()

    result = await run_scene(rig, "night")

    assert result.ok
    assert [r.point for r in result.receipts] == ["r1", "r2", "dim"], "顺序必须保持"
    assert [r.requested for r in result.receipts] == [False, True, 30.0]
    assert all(r.verified for r in result.receipts)
    assert result.data["applied"] == 3


async def test_set_level_success_path() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = make_context(gateway, registry)

    result = await SetLevelSkill().run(SetLevelArgs(target="dimmer", percent=40), ctx)

    assert result.ok
    assert result.receipts[0].status is ReceiptStatus.APPLIED
    assert result.receipts[0].final == 40
    assert "40" in result.summary


async def test_scene_unknown_name_lists_alternatives() -> None:
    rig = make_rig()
    await rig[1].connect_all()

    result = await run_scene(rig, "party")

    assert not result.ok
    assert "away" in result.summary and "night" in result.summary
    assert "party" in result.summary


async def test_scene_rejects_wrong_step_kind() -> None:
    """场景配置把 percent 用在开关点上：整批不执行，并说清是哪一步。"""
    rig = make_rig()
    await rig[1].connect_all()
    broken = scene_config().model_copy(
        update={
            "scenes": {
                "broken": Scene(steps=[SceneStep(signal="light", percent=50.0)]),
            }
        }
    )

    result = await run_scene(rig, "broken", scenes=broken)

    assert not result.ok
    assert "开关量" in result.summary
    assert rig[2].created[0].write_log == [], "配置错误不该产生任何总线写入"


# --------------------------------------------------------------------------- #
# 部分失败：尽力而为 + 如实报告
# --------------------------------------------------------------------------- #


async def test_partial_failure_is_reported_not_hidden() -> None:
    """总闸互锁只拦 r1：其余两步照做，摘要必须写清 2/3 和失败原因。"""
    rig = make_rig(interlock_config())
    gateway, registry, _ = rig
    await registry.connect_all()
    await gateway.read("board", "gate")  # gate 闭合 → 只拦 r1

    result = await run_scene(rig, "night")

    statuses = {r.point: r.status for r in result.receipts}
    assert statuses["r1"] is ReceiptStatus.REJECTED
    assert statuses["r2"] is ReceiptStatus.APPLIED
    assert statuses["dim"] is ReceiptStatus.APPLIED

    assert not result.ok, "部分成功不能被当成成功"
    assert "2/3" in result.summary
    assert "被拒绝" in result.summary
    assert "总闸闭合" in result.summary, "摘要要带策略给的原因"


async def test_verify_mismatch_makes_scene_not_ok() -> None:
    rig = make_rig()
    gateway, registry, factory = rig
    await registry.connect_all()
    # 上电时继电器本来吸合（绕过写路径直接摆状态，模拟现场）
    factory.created[0].seed_register(PointKind.COIL, 0, 1)
    factory.created[0].fail_next_write = True  # 第一次写：命令发了，设备没动

    result = await run_scene(rig, "away")  # 关灯 + 调光到 0

    statuses = {r.point: r.status for r in result.receipts}
    assert statuses["r1"] is ReceiptStatus.VERIFY_MISMATCH
    assert statuses["dim"] is ReceiptStatus.APPLIED
    assert not result.ok
    assert "回读不一致" in result.summary
    assert "1/2" in result.summary


# --------------------------------------------------------------------------- #
# 整批边界
# --------------------------------------------------------------------------- #


async def test_batch_over_limit_executes_nothing() -> None:
    config = PolicyConfig.model_validate({"max_points_per_command": 2})
    rig = make_rig(config)
    gateway, registry, factory = rig
    await registry.connect_all()

    result = await run_scene(rig, "night")  # 3 步 > 上限 2

    assert not result.ok
    assert all(r.status is ReceiptStatus.REJECTED for r in result.receipts)
    assert all(r.decision and r.decision.rule_id == "batch_size" for r in result.receipts)
    assert factory.created[0].write_log == [], "整批被拦时一条都不该下发"
    assert len(gateway.audit) == 3, "被拦下的每一条都要进审计"
