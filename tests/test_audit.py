"""审计持久化（harness-plan M2.1–M2.4）。

要证明的四件事：字段能回答「谁/何时/对哪个点/想做什么/被谁拦/回读是什么」、
append-only 重启可读、超阈值轮转、落盘失败只降级不阻断硬件路径。
"""

from __future__ import annotations

import json

from support import PROFILE, command, make_rig

from switchboard.models import ReceiptStatus
from switchboard.policy.audit import AuditLog, JsonlSink


def read_lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --------------------------------------------------------------------------- #
# 字段完整性
# --------------------------------------------------------------------------- #


async def test_record_answers_who_what_and_why() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()

    applied = await gateway.write(
        command("r1", True).model_copy(update={"reason": "用户要求开灯"})
    )
    rejected = await gateway.write(command("dim", 150))

    assert len(gateway.audit) == 2
    assert applied.audit_ok and rejected.audit_ok

    ok_record, denied_record = list(gateway.audit)
    assert ok_record.actor == "test"
    assert (ok_record.device, ok_record.point) == ("board", "r1")
    assert ok_record.requested is True
    assert ok_record.prev is False and ok_record.final is True
    assert ok_record.verified is True
    assert ok_record.status is ReceiptStatus.APPLIED
    assert ok_record.reason == "用户要求开灯"

    assert denied_record.status is ReceiptStatus.REJECTED
    assert denied_record.rule_id == "range"
    assert denied_record.verified is None


async def test_jsonl_record_is_single_line_and_parsable() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    await gateway.write(command("r1", True))

    line = next(iter(gateway.audit)).to_jsonl()

    assert "\n" not in line
    payload = json.loads(line)
    assert payload["device"] == "board"
    assert payload["status"] == "applied"
    assert payload["ts"].endswith(("Z", "+00:00")) or "T" in payload["ts"]


# --------------------------------------------------------------------------- #
# 落盘与重启可读
# --------------------------------------------------------------------------- #


async def test_jsonl_sink_appends_across_restarts(tmp_path) -> None:
    path = tmp_path / "audit" / "audit.jsonl"

    sink = JsonlSink(path)
    gateway, registry, _ = make_rig(audit=AuditLog(sink=sink))
    await registry.connect_all()
    await sink.start()
    await gateway.write(command("r1", True))
    await gateway.write(command("dim", 20))
    await sink.stop()

    assert len(read_lines(path)) == 2

    # 重启：新进程只认文件
    sink2 = JsonlSink(path)
    gateway2, registry2, _ = make_rig(audit=AuditLog(sink=sink2))
    await registry2.connect_all()
    await sink2.start()
    await gateway2.write(command("r1", False))
    await sink2.stop()

    lines = read_lines(path)
    assert len(lines) == 3
    assert lines[0]["point"] == "r1"
    assert lines[2]["requested"] is False


async def test_sink_flushes_queue_on_stop(tmp_path) -> None:
    sink = JsonlSink(tmp_path / "audit.jsonl")
    gateway, registry, _ = make_rig(audit=AuditLog(sink=sink))
    await registry.connect_all()
    await sink.start()

    for value in (10, 20, 30):
        await gateway.write(command("dim", value))

    await sink.stop()
    assert len(read_lines(tmp_path / "audit.jsonl")) == 3


# --------------------------------------------------------------------------- #
# 轮转
# --------------------------------------------------------------------------- #


async def test_rotation_keeps_old_file_and_starts_new_one(tmp_path) -> None:
    path = tmp_path / "audit.jsonl"
    # keep 足够大：本用例只验证"轮转不丢记录"，不验证按数量清理。
    sink = JsonlSink(path, rotate_bytes=1024, keep=100)
    gateway, registry, _ = make_rig(audit=AuditLog(sink=sink))
    await registry.connect_all()
    await sink.start()

    for value in range(30):  # 每条约 300B，必然跨过 1024B
        await gateway.write(command("dim", value))
    await sink.stop()

    rotated = [p for p in tmp_path.glob("audit-*.jsonl")]
    assert rotated, "超过阈值必须切出新文件"
    assert path.exists(), "当前文件在轮转后应当继续写"
    total = len(read_lines(path)) + sum(len(read_lines(p)) for p in rotated)
    assert total == 30, "轮转不能丢记录"


async def test_prune_keeps_at_most_n_files(tmp_path) -> None:
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path, rotate_bytes=1024, keep=2)
    gateway, registry, _ = make_rig(audit=AuditLog(sink=sink))
    await registry.connect_all()
    await sink.start()

    for value in range(60):
        await gateway.write(command("dim", value % 100))
    await sink.stop()

    rotated = list(tmp_path.glob("audit-*.jsonl"))
    assert len(rotated) <= 2


# --------------------------------------------------------------------------- #
# 降级：不阻断硬件路径
# --------------------------------------------------------------------------- #


async def test_unwritable_path_degrades_but_write_still_applies(tmp_path) -> None:
    """把审计路径指向一个目录：打开必然失败。写操作必须照常执行。"""
    bad_path = tmp_path / "audit.jsonl"
    bad_path.mkdir()  # 目录不能被当作文件打开

    sink = JsonlSink(bad_path)
    audit = AuditLog(sink=sink)
    gateway, registry, _ = make_rig(audit=audit)
    await registry.connect_all()
    await sink.start()

    assert sink.degraded and sink.last_error
    assert audit.degraded

    receipt = await gateway.write(command("r1", True))

    assert receipt.status is ReceiptStatus.APPLIED, "审计失败不能让已经发生的写回滚"
    assert receipt.audit_ok is False
    assert len(gateway.audit) == 1, "内存记录仍然要留"


# --------------------------------------------------------------------------- #
# 告警字段落盘
# --------------------------------------------------------------------------- #


async def test_non_exclusive_warning_reaches_jsonl(tmp_path) -> None:
    """非独占设备的回读不一致是告警：必须原样出现在审计 JSON 里，供事后分责。"""
    path = tmp_path / "audit" / "audit.jsonl"
    sink = JsonlSink(path)
    gateway, registry, factory = make_rig(
        audit=AuditLog(sink=sink),
        profile={**PROFILE, "exclusive_write": False},
    )
    await registry.connect_all()
    await sink.start()
    factory.created[0].fail_next_write = True  # 命令发了，设备没动

    receipt = await gateway.write(command("r1", True))
    await sink.stop()

    assert receipt.status is ReceiptStatus.VERIFY_MISMATCH
    assert "非独占" in receipt.warning

    lines = read_lines(path)
    assert len(lines) == 1
    payload = lines[0]
    assert payload["status"] == "verify_mismatch"
    assert payload["verified"] is False
    assert payload["warning"] == receipt.warning
    assert "非独占" in payload["warning"]
    assert "设备故障" in payload["warning"]
