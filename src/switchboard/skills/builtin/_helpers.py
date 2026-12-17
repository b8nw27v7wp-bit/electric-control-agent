"""内置 Skill 共用的小工具。"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BeforeValidator

from switchboard.devices.profile import PointSpec
from switchboard.models import CommandReceipt, PointValue, ReceiptStatus


def describe_value(value: PointValue | None) -> str:
    if value is None:
        return "未知"
    if isinstance(value, bool):
        return "开" if value else "关"
    return str(value)


def _number(value: Any) -> Any:
    """数值参数的严格前置校验：拒绝 bool/str 被静默强转成 1.0 / 50.0。"""
    if isinstance(value, (bool, str)):
        raise ValueError("必须是数值（不接受布尔值或字符串）")
    if not isinstance(value, (int, float)):
        raise ValueError("必须是数值")
    return value


def _optional_number(value: Any) -> Any:
    return None if value is None else _number(value)


def _integer(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("必须是整数（不接受布尔值或字符串）")
    return value


#: 接受 int/float 但拒绝 bool/str 的数值类型（JSON Schema 仍导出 number）。
StrictNumber = Annotated[float, BeforeValidator(_number)]
OptionalStrictNumber = Annotated[float | None, BeforeValidator(_optional_number)]
StrictInteger = Annotated[int, BeforeValidator(_integer)]


def percent_to_engineering(spec: PointSpec, percent: float, *, name: str) -> float:
    """把百分比换算成工程值；不满足百分比调节点的前提时抛 `ValueError`。

    共用契约（`set_level`、场景 `percent` 步骤、`create_schedule` 创建期校验）：
    目标必须是非位点、单位 `%`、且 min/max 量程都配置完整。缺任何一项都
    fail-closed，不静默按 0..100 猜测，也不把百分比写到 °C 设定点。
    """
    if spec.kind.is_bit:
        raise ValueError(f"{name} 是开关量而不是数值量，请改用 set_switch。")
    if spec.unit != "%":
        raise ValueError(
            f"{name} 的单位是 {spec.unit!r} 而不是 '%'，不能用百分比设定；"
            "温度设定点请用 set_temperature。"
        )
    if spec.min_value is None or spec.max_value is None:
        raise ValueError(f"{name} 没有配置 min/max 量程，无法把百分比换算成工程值。")
    low = spec.min_value
    high = spec.max_value
    return round(low + (high - low) * (percent / 100.0), 3)


def summarize_receipts(
    receipts: list[CommandReceipt],
    names: dict[str, str | None] | None = None,
) -> tuple[bool, str]:
    """把回执列表压成一句给模型看的话。

    原则：**如实**。部分成功就说部分成功，回读不一致就说不一致。
    模型据此决定是重试、换方案，还是向用户报告失败。
    """
    if not receipts:
        return False, "没有产生任何命令。"

    ok = all(receipt.ok for receipt in receipts)
    parts: list[str] = []
    for receipt in receipts:
        # 优先用信号别名（「客厅主灯」），退回设备点位（「relay_board_1.relay_1」）
        label = (names or {}).get(receipt.point) or f"{receipt.device_id}.{receipt.point}"
        head = f"{label} → {describe_value(receipt.requested)}"
        if receipt.status is ReceiptStatus.APPLIED:
            parts.append(f"{head}：成功，回读 {describe_value(receipt.final)}")
        elif receipt.status is ReceiptStatus.CONFIRM_PENDING:
            parts.append(f"{head}：需要二次确认（请在操作界面确认）")
        elif receipt.status is ReceiptStatus.VERIFY_MISMATCH:
            note = receipt.warning or receipt.detail
            parts.append(f"{head}：执行后回读不一致 —— {note}")
        elif receipt.status is ReceiptStatus.UNVERIFIED:
            parts.append(f"{head}：写入已发出但回读未校验 —— {receipt.detail}")
        elif receipt.status is ReceiptStatus.REJECTED:
            parts.append(f"{head}：被拒绝 —— {receipt.detail}")
        else:
            parts.append(f"{head}：执行失败 —— {receipt.detail}")

    return ok, "；".join(parts) + "。"
