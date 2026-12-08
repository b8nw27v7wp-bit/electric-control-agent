"""P0.4 故障演练（mock）。

覆盖现场最常遇到的五类故障：设备离线、从站异常码、写成功但值不变、
审计目录不可写、二次确认重放。每个场景同时断言回执与审计字段——
现场看到的告警语义必须有测试兜底，不能只写在文档里。
"""

from __future__ import annotations

from support import command, make_rig

from switchboard.models import Quality, ReceiptStatus
from switchboard.policy.audit import AuditLog, JsonlSink
from switchboard.policy.engine import PolicyConfig


async def test_offline_device_reads_error_and_write_fails() -> None:
    gateway, registry, factory = make_rig()
    factory.created[0].offline = True

    connect = await registry.connect_all()
    assert connect["board"] is not None, "离线必须在连接结果里如实报告"

    reading = await gateway.read("board", "r1")
    assert reading.quality is Quality.ERROR
    assert reading.value is False, "读不到时保留安全默认值，不抛错"

    receipt = await gateway.write(command("r1", True))
    assert receipt.status is ReceiptStatus.REJECTED, "设备不在线时策略直接拒绝，不碰总线"
    assert receipt.decision is not None and receipt.decision.rule_id == "device_state"
    assert "未连接" in receipt.detail
    record = gateway.audit.recent()[-1]
    assert record.status is ReceiptStatus.REJECTED
    assert record.rule_id == "device_state"


async def test_slave_exception_code_blocks_writes_fail_closed() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    factory.created[0].exception_code = 2  # Modbus 非法数据地址

    reading = await gateway.read("board", "r1")
    assert reading.quality is Quality.ERROR

    receipt = await gateway.write(command("r1", True))
    assert receipt.status is ReceiptStatus.REJECTED, "读到异常码后不能继续写"
    assert receipt.decision is not None and receipt.decision.rule_id == "device_state"
    assert "异常" in receipt.detail
    record = gateway.audit.recent()[-1]
    assert record.status is ReceiptStatus.REJECTED
    assert record.rule_id == "device_state"


async def test_write_transport_failure_returns_failed_receipt() -> None:
    """没有先读、影子状态为空时，写会直达传输层；异常码转成 FAILED 回执。"""
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    factory.created[0].exception_code = 2

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.FAILED
    assert "异常码 2" in receipt.detail
    record = gateway.audit.recent()[-1]
    assert record.status is ReceiptStatus.FAILED
    assert record.final is None


async def test_write_succeeds_but_value_unchanged_is_verify_mismatch() -> None:
    gateway, registry, factory = make_rig()
    await registry.connect_all()
    factory.created[0].fail_next_write = True

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.VERIFY_MISMATCH
    assert receipt.verified is False
    assert receipt.final is False
    assert "回读不一致" in receipt.detail
    assert receipt.warning == "", "独占设备上的不一致是故障，不是告警"
    record = gateway.audit.recent()[-1]
    assert record.status is ReceiptStatus.VERIFY_MISMATCH
    assert record.verified is False


async def test_audit_unwritable_marks_receipt_but_hardware_still_applies(tmp_path) -> None:
    bad_path = tmp_path / "audit.jsonl"
    bad_path.mkdir()  # 目录不能当文件打开

    sink = JsonlSink(bad_path)
    gateway, registry, _ = make_rig(audit=AuditLog(sink=sink))
    await registry.connect_all()
    await sink.start()
    assert sink.degraded

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.APPLIED, "审计失败不能让已发生的写回滚"
    assert receipt.verified is True
    assert receipt.audit_ok is False
    assert "审计降级" in receipt.detail
    record = gateway.audit.recent()[-1]
    assert record.status is ReceiptStatus.APPLIED, "内存记录仍然要留"


async def test_confirm_token_replay_is_rejected() -> None:
    config = PolicyConfig.model_validate({"confirm_threshold": "low"})
    gateway, registry, _ = make_rig(config)
    await registry.connect_all()

    pending = await gateway.write(command("r1", True))
    assert pending.status is ReceiptStatus.CONFIRM_PENDING
    assert pending.decision is not None and pending.decision.confirm_token

    token = pending.decision.confirm_token
    applied = await gateway.confirm(command("r1", True), token)
    assert applied.status is ReceiptStatus.APPLIED

    replay = await gateway.confirm(command("r1", True), token)

    assert replay.status is ReceiptStatus.REJECTED
    assert replay.decision is not None and replay.decision.rule_id == "confirm_token"
    record = gateway.audit.recent()[-1]
    assert record.status is ReceiptStatus.REJECTED
    assert record.rule_id == "confirm_token"
