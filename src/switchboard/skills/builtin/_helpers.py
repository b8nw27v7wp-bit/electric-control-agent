"""内置 Skill 共用的小工具。"""

from __future__ import annotations

from switchboard.models import CommandReceipt, PointValue, ReceiptStatus


def describe_value(value: PointValue | None) -> str:
    if value is None:
        return "未知"
    if isinstance(value, bool):
        return "开" if value else "关"
    return str(value)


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
