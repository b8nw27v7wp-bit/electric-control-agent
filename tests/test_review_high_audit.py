"""高优先级审查项 #9：JsonlSink 停机时不得丢弃退避中的在途记录。

回归场景：
1. 写盘失败进入退避 sleep 期间调用 stop()，在途记录必须被补写且只写一次；
2. stop() 取消 writer 时 `to_thread(_append)` 可能仍在跑，停机兜底必须
   串行等待它完成，不能重复写或把文件写坏。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

from switchboard.models import ReceiptStatus
from switchboard.policy import audit as audit_module
from switchboard.policy.audit import AuditRecord, JsonlSink


def _record(index: int) -> AuditRecord:
    return AuditRecord(
        command_id=f"cmd-{index}",
        actor="test",
        device="board",
        point="r1",
        status=ReceiptStatus.APPLIED,
    )


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_stop_during_retry_backoff_flushes_inflight_record(tmp_path) -> None:
    path = tmp_path / "audit.jsonl"
    path.mkdir()  # 目录不能被当作文件打开：强制进入写失败退避

    sink = JsonlSink(path, retry_delay_s=30.0)
    await sink.start()
    assert sink.write(_record(1)) is False

    # 等 writer 确实把记录取走并进入退避（_inflight 已置位、降级已标记）
    for _ in range(200):
        if sink._inflight is not None and sink.degraded:
            break
        await asyncio.sleep(0.01)
    assert sink._inflight is not None, "writer 应已取走在途记录并处于退避"
    assert sink.degraded

    path.rmdir()  # 磁盘恢复；stop 时必须补写这条在途记录
    await asyncio.wait_for(sink.stop(), timeout=3.0)

    lines = _lines(path)
    assert [line["command_id"] for line in lines] == ["cmd-1"], "在途记录不能丢"
    assert sink._inflight is None


async def test_stop_while_multiple_records_backing_off_keeps_all_in_order(
    tmp_path,
) -> None:
    path = tmp_path / "audit.jsonl"
    path.mkdir()

    sink = JsonlSink(path, retry_delay_s=30.0)
    await sink.start()
    for index in range(1, 5):
        sink.write(_record(index))

    for _ in range(200):
        if sink._inflight is not None and sink.degraded:
            break
        await asyncio.sleep(0.01)
    assert sink._inflight is not None

    path.rmdir()
    await asyncio.wait_for(sink.stop(), timeout=3.0)

    lines = _lines(path)
    assert [line["command_id"] for line in lines] == [
        "cmd-1",
        "cmd-2",
        "cmd-3",
        "cmd-4",
    ]


async def test_cancel_mid_append_does_not_duplicate_or_corrupt(tmp_path) -> None:
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path, retry_delay_s=0.01)
    started = threading.Event()
    original_append = sink._append

    def slow_append(record: AuditRecord) -> None:
        # 模拟真实 _append：持 IO 锁进行慢写；stop 取消 writer 后线程仍在锁内
        with sink._io_lock:
            started.set()
            time.sleep(0.2)
            original_append(record)

    sink._append = slow_append  # type: ignore[method-assign]
    await sink.start()
    sink.write(_record(1))
    assert await asyncio.to_thread(started.wait, 2.0), "writer 应已进入 _append"

    # 缩短停机超时，强制走「取消 writer 后同步补写」路径
    original_timeout = audit_module._STOP_TIMEOUT_S
    audit_module._STOP_TIMEOUT_S = 0.05
    try:
        await asyncio.wait_for(sink.stop(), timeout=3.0)
    finally:
        audit_module._STOP_TIMEOUT_S = original_timeout

    lines = _lines(path)
    assert [line["command_id"] for line in lines] == ["cmd-1"], "同一条不能写两遍"
    assert sink._inflight is None
