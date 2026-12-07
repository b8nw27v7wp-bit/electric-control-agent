"""审计日志。

每一条命令——放行还是拒绝——都留一条记录。
"谁在什么时候试图做什么、被哪条规则拦下来了"必须可查。

当前是内存环形缓冲。骨架阶段够用；生产环境应替换为 append-only 的
JSONL 文件或时序库（见 `docs/policy-spec.md` §待决）。
"""

from __future__ import annotations

import json
from collections import deque
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from switchboard.models import (
    CommandReceipt,
    DeviceCommand,
    PointValue,
    ReceiptStatus,
    utcnow,
)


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
    reason: str = ""
    emergency: bool = False
    transport: str = ""

    def to_jsonl(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")
        )


class AuditLog:
    def __init__(self, capacity: int = 2000) -> None:
        self._records: deque[AuditRecord] = deque(maxlen=capacity)

    def record(self, command: DeviceCommand, receipt: CommandReceipt) -> AuditRecord:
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
            emergency=command.emergency,
            transport=receipt.transport,
        )
        self._records.append(entry)
        return entry

    def recent(self, limit: int = 20) -> list[AuditRecord]:
        return list(self._records)[-limit:]

    def since(self, moment: datetime) -> list[AuditRecord]:
        return [r for r in self._records if r.ts >= moment]

    def to_jsonl(self, limit: int | None = None) -> str:
        records = list(self._records) if limit is None else self.recent(limit)
        return "\n".join(r.to_jsonl() for r in records)

    def __len__(self) -> int:
        return len(self._records)

    def __iter__(self) -> Any:
        return iter(self._records)
