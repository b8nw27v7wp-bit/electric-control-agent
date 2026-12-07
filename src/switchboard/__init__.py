"""switchboard —— 电控智能体 harness。

自然语言意图 → 可审计、可拦截、可回读校验的设备写入。

对外只暴露少数几个名字；其余模块按需 import，避免把装配细节塞进入口。
"""

from __future__ import annotations

from switchboard.config import Runtime, build_runtime
from switchboard.gateway import CommandGateway
from switchboard.models import (
    CommandReceipt,
    DeviceCommand,
    PointReading,
    PolicyDecision,
    Quality,
    ReceiptStatus,
    RiskLevel,
    SkillResult,
)

__version__ = "0.1.0"

__all__ = [
    "CommandGateway",
    "CommandReceipt",
    "DeviceCommand",
    "PointReading",
    "PolicyDecision",
    "Quality",
    "ReceiptStatus",
    "RiskLevel",
    "Runtime",
    "SkillResult",
    "__version__",
    "build_runtime",
]
