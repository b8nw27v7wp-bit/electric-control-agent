"""审计日志。

每一条命令——放行还是拒绝——都留一条记录。
「谁在什么时候试图做什么、被哪条规则拦下来了、回读是什么」必须可查。

两段式设计：
- `MemorySink` 保留最近 N 条，供 CLI/Web 即时查询，进程退出即消失。
- `JsonlSink` append-only 落盘，后台协程写，避免在事件循环里做阻塞 IO。

落盘失败不阻塞硬件路径：`record()` 返回 False 时回执标 `audit_ok=False`，
`AuditLog.degraded` 供 Web 告警条读取。已经发生的写入不会因为审计失败而回滚。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import deque
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

from switchboard.models import (
    CommandReceipt,
    DeviceCommand,
    PointValue,
    ReceiptStatus,
    utcnow,
)

logger = logging.getLogger(__name__)

#: 队列满了就标记降级，而不是无限占内存。
_QUEUE_MAX = 10_000
#: stop() 等待写盘排空的上限（秒）。
_STOP_TIMEOUT_S = 5.0
#: 写盘失败后的重试退避上限（秒）。磁盘/权限恢复后自动补写。
_RETRY_MAX_S = 10.0


class AuditRecord(BaseModel):
    """一条审计记录。字段与服务端事件溯源对齐，便于后续入库。"""

    ts: datetime = Field(default_factory=utcnow)
    command_id: str
    actor: str
    device: str
    point: str
    requested: PointValue
    prev: PointValue | None = None
    final: PointValue | None = None
    verified: bool | None = None
    status: ReceiptStatus
    verdict: str | None = None
    rule_id: str | None = None
    reason: str = Field(default="", description="command.reason：谁为什么发起这次操作")
    decision_reason: str = Field(
        default="",
        description=(
            "decision.reason：命中的规则当时给出的解释（拒绝/要求确认的原因）。"
            "旧 JSONL 没有这个字段时按空串读"
        ),
    )
    emergency: bool = False
    transport: str = ""
    warning: str = Field(default="", description="非致命告警，如非独占设备上的回读不一致")

    def to_jsonl(self) -> str:
        return json.dumps(self.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_jsonl(cls, line: str) -> AuditRecord:
        """解析一行 JSONL。坏行抛 `ValueError`（含 pydantic 的 `ValidationError`）。"""
        return cls.model_validate_json(line)


def read_jsonl(path: str | Path) -> tuple[list[AuditRecord], list[str]]:
    """读取审计 JSONL 文件，返回 `(records, problems)`。

    契约：
    - 文件不存在或不可读时抛 `OSError`（`FileNotFoundError` 是子类）。
    - 空行跳过；坏行不中断读取，只把「第 N 行: 原因」放进 `problems`，
      这样现场拿到被截断的文件也能读出现有记录。
    - 没有时区的时间戳按 UTC 解释，避免与 `--since` 比较时抛 `TypeError`。
    """
    records: list[AuditRecord] = []
    problems: list[str] = []
    text = Path(path).read_text(encoding="utf-8-sig")
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = AuditRecord.from_jsonl(stripped)
        except ValueError as exc:
            problems.append(f"第 {lineno} 行: {exc}")
            continue
        if record.ts.tzinfo is None:
            record = record.model_copy(update={"ts": record.ts.replace(tzinfo=UTC)})
        records.append(record)
    return records, problems


# --------------------------------------------------------------------------- #
# Sink
# --------------------------------------------------------------------------- #


class AuditSink(Protocol):
    """审计落地端。`write` 返回 False 表示降级（记录没被接受）。"""

    @property
    def degraded(self) -> bool: ...

    @property
    def last_error(self) -> str: ...

    def write(self, record: AuditRecord) -> bool: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...


class MemorySink:
    """内存环形缓冲。CLI/Web 的即时查询走这里。"""

    def __init__(self, capacity: int = 2000) -> None:
        self._records: deque[AuditRecord] = deque(maxlen=capacity)

    @property
    def degraded(self) -> bool:
        return False

    @property
    def last_error(self) -> str:
        return ""

    def write(self, record: AuditRecord) -> bool:
        self._records.append(record)
        return True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def recent(self, limit: int = 20) -> list[AuditRecord]:
        return list(self._records)[-limit:]

    def since(self, moment: datetime) -> list[AuditRecord]:
        return [record for record in self._records if record.ts >= moment]

    def to_jsonl(self, limit: int | None = None) -> str:
        records = list(self._records) if limit is None else self.recent(limit)
        return "\n".join(record.to_jsonl() for record in records)

    def __len__(self) -> int:
        return len(self._records)

    def __iter__(self) -> Iterator[AuditRecord]:
        return iter(self._records)


class JsonlSink:
    """append-only JSONL 文件，按大小轮转。

    写盘在后台协程里通过 `asyncio.to_thread` 完成；`write()` 只入队，
    所以返回值表示「已接受」而不是「已落盘」。写盘失败通过 `degraded` 暴露，
    不会反过来阻塞或回滚已经发生的硬件操作。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        rotate_bytes: int = 32 * 1024 * 1024,
        keep: int = 10,
        retry_delay_s: float = 0.5,
    ) -> None:
        self.path = Path(path)
        self._rotate_bytes = max(rotate_bytes, 1024)
        self._keep = max(keep, 1)
        self._retry_delay_s = max(retry_delay_s, 0.01)
        self._delay = self._retry_delay_s
        self._queue: asyncio.Queue[AuditRecord | None] = asyncio.Queue(maxsize=_QUEUE_MAX)
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._handle: Any | None = None
        self._size = 0
        self._degraded = False
        self._last_error = ""

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def last_error(self) -> str:
        return self._last_error

    def _mark_degraded(self, message: str) -> None:
        if not self._degraded:
            logger.warning("审计降级：%s", message)
        self._degraded = True
        self._last_error = message

    def _clear_degraded(self) -> None:
        if self._degraded:
            logger.info("审计写入已恢复：%s", self.path)
        self._degraded = False
        self._last_error = ""

    # -- 生命周期 ---------------------------------------------------------- #

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping.clear()
        try:
            await asyncio.to_thread(self._open)
        except OSError as exc:
            # 不直接放弃：仍启动 writer，第一条记录到来时按退避重试打开。
            self._mark_degraded(f"无法打开 {self.path}: {exc}")
        self._task = asyncio.create_task(self._run(), name="switchboard-audit-writer")

    async def stop(self) -> None:
        self._stopping.set()
        await self._drain()
        await asyncio.to_thread(self._close)

    async def _drain(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        with suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(task, timeout=_STOP_TIMEOUT_S)
        except TimeoutError:
            self._mark_degraded("stop() 等待写盘超时，可能丢失最后几条记录")
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    # -- 写入 -------------------------------------------------------------- #

    def write(self, record: AuditRecord) -> bool:
        """入队一条记录。

        降级时仍然入队（受队列上限约束），让 writer 在磁盘恢复后补写；
        返回值表示**当前是否健康**——False 会让回执标 `audit_ok=False`。
        """
        try:
            self._queue.put_nowait(record)
        except asyncio.QueueFull:
            self._mark_degraded("审计队列已满，记录被丢弃")
            return False
        return not self._degraded

    async def _run(self) -> None:
        while True:
            record = await self._queue.get()
            if record is None:
                return
            await self._write_with_retry(record)

    async def _write_with_retry(self, record: AuditRecord) -> None:
        """写一条；失败时按退避重开文件并补写，恢复后清除降级标记。

        只在 writer 协程里执行，因此阻塞写仍然留在 `asyncio.to_thread` 里。
        """
        while True:
            try:
                await asyncio.to_thread(self._append, record)
            except OSError as exc:
                self._mark_degraded(f"写审计文件失败: {exc}")
                await asyncio.sleep(self._delay)
                if self._stopping.is_set():
                    return
                self._delay = min(self._delay * 2, _RETRY_MAX_S)
                try:
                    await asyncio.to_thread(self._open)
                except OSError as reopen_exc:
                    self._mark_degraded(f"重新打开审计文件失败: {reopen_exc}")
                    continue
                self._clear_degraded()
                continue
            self._delay = self._retry_delay_s
            return

    # -- 文件操作（在线程里执行） ------------------------------------------ #

    def _open(self) -> None:
        if self._handle is not None:
            with suppress(OSError):
                self._handle.close()
            self._handle = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a", encoding="utf-8")
        self._size = self._handle.tell()

    def _append(self, record: AuditRecord) -> None:
        if self._handle is None:
            raise OSError("审计文件未打开")
        line = record.to_jsonl() + "\n"
        encoded = line.encode("utf-8")
        if self._size + len(encoded) > self._rotate_bytes:
            self._rotate()
            if self._handle is None:
                raise OSError("轮转后无法重新打开审计文件")
        self._handle.write(line)
        self._handle.flush()
        self._size += len(encoded)

    def _rotate(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        rotated = self.path.with_name(f"{self.path.stem}-{stamp}{self.path.suffix}")
        index = 1
        while rotated.exists():
            rotated = self.path.with_name(f"{self.path.stem}-{stamp}-{index}{self.path.suffix}")
            index += 1
        self.path.rename(rotated)
        self._prune()
        self._open()

    def _prune(self) -> None:
        pattern = f"{self.path.stem}-*{self.path.suffix}"
        files = sorted(self.path.parent.glob(pattern), key=lambda item: item.stat().st_mtime)
        for old in files[: max(len(files) - self._keep, 0)]:
            with suppress(OSError):
                os.remove(old)

    def _close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


# --------------------------------------------------------------------------- #
# 门面
# --------------------------------------------------------------------------- #


class AuditLog:
    """审计门面：内存 + 可选落盘。CLI/Web 与 gateway 都只认这个接口。"""

    def __init__(self, capacity: int = 2000, sink: AuditSink | None = None) -> None:
        self._memory = MemorySink(capacity)
        self._sink = sink

    @property
    def degraded(self) -> bool:
        return self._sink.degraded if self._sink is not None else False

    @property
    def last_error(self) -> str:
        return self._sink.last_error if self._sink is not None else ""

    @property
    def sink(self) -> AuditSink | None:
        return self._sink

    async def start(self) -> None:
        if self._sink is not None:
            await self._sink.start()

    async def stop(self) -> None:
        if self._sink is not None:
            await self._sink.stop()

    def record(self, command: DeviceCommand, receipt: CommandReceipt) -> bool:
        """记一条。返回 False 表示落盘端已降级（内存记录仍然保留）。"""
        entry = AuditRecord(
            ts=utcnow(),
            command_id=receipt.command_id,
            actor=command.actor,
            device=receipt.device_id,
            point=receipt.point,
            requested=receipt.requested,
            prev=receipt.prev,
            final=receipt.final,
            verified=receipt.verified,
            status=receipt.status,
            verdict=receipt.decision.verdict.value if receipt.decision else None,
            rule_id=receipt.decision.rule_id if receipt.decision else None,
            reason=command.reason,
            decision_reason=receipt.decision.reason if receipt.decision else "",
            emergency=command.emergency,
            transport=receipt.transport,
            warning=receipt.warning,
        )
        self._memory.write(entry)
        if self._sink is None:
            return True
        return self._sink.write(entry)

    # -- 查询 -------------------------------------------------------------- #

    def recent(self, limit: int = 20) -> list[AuditRecord]:
        return self._memory.recent(limit)

    def since(self, moment: datetime) -> list[AuditRecord]:
        return self._memory.since(moment)

    def to_jsonl(self, limit: int | None = None) -> str:
        return self._memory.to_jsonl(limit)

    def __len__(self) -> int:
        return len(self._memory)

    def __iter__(self) -> Iterator[AuditRecord]:
        return iter(self._memory)
