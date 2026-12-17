"""现场验收脚本：连设备 → 读点核对 → 可选写一个安全点 → 回读 → 可选急停。

对应 `docs/harness-plan.md` 的 M6.2（地址基准核对）与 M6.7（验收脚本）。
默认**只读**：不传 `--write` 不会产生任何写入，不传 `--estop` 不会断开输出。

用法::

    # 只读：打印每个点的地址、原始字、解码值与质量
    .venv/Scripts/python scripts/hardware_check.py --config config

    # 地址基准核对：确认某个点读到的原始字与设备手册一致
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --expect-raw power_distribution_room.power_total=0x449E,0x6800

    # 量程/缩放核对：确认解码后的工程值
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --expect power_distribution_room.voltage_l_n=220.0

    # 写一个安全点并回读，然后急停
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --write fresh_air_plant.air_valve_1_setpoint=50 --estop

    # 命中确认规则的写入：首次返回 confirm_pending，核对后用 --confirm-token 重放
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --write fresh_air_plant.air_valve_1_setpoint=50 --risk high
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --write fresh_air_plant.air_valve_1_setpoint=50 --risk high \
        --confirm-token <token>

    # 机器可读报告
    .venv/Scripts/python scripts/hardware_check.py --config config --json

所有写入都经过 `CommandGateway`：策略判定、写后回读、审计一条不少。
本脚本不提供跳过回读校验的开关——那正是现场验收要验证的东西。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from typing import Any

from switchboard.config import Runtime, build_runtime
from switchboard.devices.profile import PointSpec
from switchboard.errors import ProfileError, SwitchboardError
from switchboard.models import (
    CommandReceipt,
    DeviceCommand,
    PointReading,
    PointValue,
    Quality,
    ReceiptStatus,
    RiskLevel,
    utcnow,
)


def _split_target(text: str, flag: str) -> tuple[str, str]:
    if "." not in text:
        raise SystemExit(f"{flag} 需要 DEVICE.POINT 形式，收到 {text!r}")
    device_id, point = text.split(".", 1)
    if not device_id or not point:
        raise SystemExit(f"{flag} 需要 DEVICE.POINT 形式，收到 {text!r}")
    return device_id, point


def _parse_scalar(raw: str, spec: PointSpec) -> PointValue:
    if spec.kind.is_bit:
        lowered = raw.strip().lower()
        if lowered in {"on", "true", "1", "yes", "开", "打开"}:
            return True
        if lowered in {"off", "false", "0", "no", "关", "关闭"}:
            return False
        raise SystemExit(f"{spec.name}: 无法把 {raw!r} 解析为开关值（on / off）")
    text = raw.strip()
    try:
        value: PointValue = int(text) if text.lstrip("-").isdigit() else float(text)
    except ValueError:
        raise SystemExit(f"{spec.name}: 无法把 {raw!r} 解析为数值") from None
    if isinstance(value, float) and not math.isfinite(value):
        raise SystemExit(f"{spec.name}: 拒绝非有限数值 {raw!r}（NaN/Inf）")
    return value


def _parse_assignment(text: str, flag: str) -> tuple[str, str, str]:
    if "=" not in text:
        raise SystemExit(f"{flag} 需要 DEVICE.POINT=VALUE 形式，收到 {text!r}")
    target, value = text.split("=", 1)
    device_id, point = _split_target(target, flag)
    return device_id, point, value


def _parse_raw_words(text: str) -> list[int]:
    words: list[int] = []
    for token in text.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            word = int(token, 0)
        except ValueError:
            raise SystemExit(f"--expect-raw 的 {token!r} 不是合法整数（支持 0x1234）") from None
        if not 0 <= word <= 0xFFFF:
            raise SystemExit(
                f"--expect-raw 的 {token!r} 超出 16 位无符号原始字范围（0..0xFFFF）"
            )
        words.append(word)
    if not words:
        raise SystemExit("--expect-raw 至少需要一个字")
    return words


def _values_equal(expected: PointValue | None, actual: PointValue | None) -> bool:
    if expected is None or actual is None:
        return False
    if isinstance(expected, bool) or isinstance(actual, bool):
        return bool(expected) == bool(actual)
    return math.isclose(float(expected), float(actual), rel_tol=1e-6, abs_tol=1e-9)


def _read_row(
    runtime: Runtime, device_id: str, point: str, reading: PointReading
) -> dict[str, Any]:
    device = runtime.registry.get(device_id)
    spec = device.spec(point)
    return {
        "device": device_id,
        "point": point,
        "address": spec.address,
        "kind": spec.kind.value,
        "dtype": spec.dtype.value,
        "unit": spec.unit,
        "word_order": device.profile.word_order.value,
        "exclusive_write": device.profile.exclusive_write,
        "raw": reading.raw,
        "value": reading.value,
        "quality": reading.quality.value,
        "read_at": reading.read_at.isoformat(),
        "transport": device.profile.transport.describe(),
    }


async def _run(args: argparse.Namespace) -> int:
    runtime = build_runtime(args.config)
    # 任何一步抛错（读点、写入、量程）都要关闭 transport、排空审计。
    try:
        return await _run_checks(runtime, args)
    finally:
        await runtime.stop()


async def _run_checks(runtime: Runtime, args: argparse.Namespace) -> int:
    started_at = utcnow()
    checks: list[dict[str, Any]] = []
    reads: list[dict[str, Any]] = []
    writes: list[dict[str, Any]] = []
    estop: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    device_ids = args.device or runtime.registry.ids()
    # 本脚本会自己逐点读，不需要先做全量预热（P1-5）。
    connect = await runtime.start(prewarm=False)
    for device_id in device_ids:
        error = connect.get(device_id)
        check(f"连接 {device_id}", error is None, error or "ok")

    # --- 读点：地址、原始字、解码值、质量 ------------------------------- #
    readings: dict[tuple[str, str], PointReading] = {}
    for device_id in device_ids:
        device = runtime.registry.get(device_id)
        for spec in device.profile.points.values():
            reading = await runtime.gateway.read(device_id, spec.name)
            readings[(device_id, spec.name)] = reading
            reads.append(_read_row(runtime, device_id, spec.name, reading))
            check(
                f"读数 {device_id}.{spec.name}",
                reading.quality is Quality.GOOD,
                f"quality={reading.quality.value} value={reading.value!r}",
            )

    # --- 地址基准核对：原始字必须与设备手册一致 ------------------------- #
    for assignment in args.expect_raw:
        device_id, point, raw_text = _parse_assignment(assignment, "--expect-raw")
        expected = _parse_raw_words(raw_text)
        reading = readings.get((device_id, point))
        actual = list(reading.raw) if reading is not None and reading.raw is not None else None
        expected_hex = [hex(word) for word in expected]
        actual_hex = [hex(word) for word in actual] if actual else None
        check(
            f"原始字 {device_id}.{point}",
            actual == expected,
            f"期望 {expected_hex}，实际 {actual_hex}",
        )

    # --- 工程值核对：缩放、量程、字序一起验 ----------------------------- #
    for assignment in args.expect:
        device_id, point, value_text = _parse_assignment(assignment, "--expect")
        spec = runtime.registry.get(device_id).spec(point)
        expected = _parse_scalar(value_text, spec)
        reading = readings.get((device_id, point))
        actual = reading.value if reading is not None else None
        check(
            f"工程值 {device_id}.{point}",
            actual is not None and _values_equal(expected, actual),
            f"期望 {expected!r}，实际 {actual!r}",
        )

    # --- 写入（可选）：一律走 gateway，写后回读 ------------------------- #
    # `--device` 是整份验收的范围：写入目标也必须落在范围内，否则它的连接、
    # 全点读与期望值核对都不会进入前置检查，等于绕过「检查不过就不写」。
    parsed_writes: list[tuple[str, str, PointValue]] = []
    for assignment in args.write:
        device_id, point, value_text = _parse_assignment(assignment, "--write")
        spec = runtime.registry.get(device_id).spec(point)
        parsed_writes.append((device_id, point, _parse_scalar(value_text, spec)))
    out_of_scope = sorted(
        {device_id for device_id, _point, _value in parsed_writes}
        - set(device_ids)
    )
    if out_of_scope:
        check(
            "写入范围",
            False,
            f"--write 目标设备 {', '.join(out_of_scope)} 不在 --device 范围"
            f"（{', '.join(device_ids)}）内，已跳过全部 --write",
        )
    # 前置检查（连接/读点/原始字/工程值）任一失败即停止写入：现场验收不能
    # 在读数不可信时继续对设备动手。急停仍可按显式参数执行。
    if parsed_writes and any(not item["ok"] for item in checks):
        check(
            "写入前置检查",
            False,
            "连接/读点/期望值核对存在失败，已跳过全部 --write",
        )
    else:
        for device_id, point, value in parsed_writes:
            command = DeviceCommand(
                device_id=device_id,
                point=point,
                value=value,
                actor="hardware_check",
                reason="hardware_check 现场验收写入",
            )
            if args.confirm_token:
                receipt = await runtime.gateway.confirm(command, args.confirm_token)
            else:
                receipt = await runtime.gateway.write(
                    command, risk=RiskLevel[args.risk.upper()]
                )
            writes.append(_receipt_payload(receipt))
            detail = (
                f"status={receipt.status.value} verified={receipt.verified} "
                f"detail={receipt.detail or '-'} warning={receipt.warning or '-'}"
            )
            if receipt.status is ReceiptStatus.CONFIRM_PENDING:
                detail += "；写入未执行：需人工确认后带 --confirm-token 重跑"
            check(
                f"写入 {device_id}.{point}",
                receipt.ok and receipt.verified is True,
                detail,
            )

    # --- 急停（可选）：确定性路径，不经过策略确认 ----------------------- #
    if args.estop:
        runtime.pause_refresh()
        # 给了 --device 就只停这些设备：不要因为演练某一台而误停真实负载。
        receipts = await runtime.gateway.emergency_stop(
            devices=device_ids if args.device else None,
            actor="hardware_check-estop",
        )
        estop = [_receipt_payload(receipt) for receipt in receipts]
        check(
            "急停",
            bool(receipts) and all(receipt.ok for receipt in receipts),
            f"范围 {', '.join(device_ids)}；{len(receipts)} 个回路，"
            f"成功 {sum(receipt.ok for receipt in receipts)} 个",
        )

    check("审计未降级", not runtime.audit.degraded, runtime.audit.last_error or "ok")

    failures = [item for item in checks if not item["ok"]]
    warnings = [receipt for receipt in writes if receipt.get("warning")]
    report = {
        "config": str(args.config),
        "started_at": started_at.isoformat(),
        "finished_at": utcnow().isoformat(),
        "devices": device_ids,
        "checks": checks,
        "reads": reads,
        "writes": writes,
        "estop": estop,
        "ok": not failures,
        "failures": len(failures),
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        _print_text(report, warnings)
    return 0 if not failures else 1


def _receipt_payload(receipt: CommandReceipt) -> dict[str, Any]:
    """回执转可输出字典；只有待确认回执保留 `confirm_token`，其余一律剥离。"""
    payload = receipt.model_dump(mode="json")
    if receipt.status is not ReceiptStatus.CONFIRM_PENDING:
        payload.pop("confirm_token", None)
    return payload


def _print_text(report: dict[str, Any], warnings: list[dict[str, Any]]) -> None:
    """人类可读报告。

    警告来自回执的 warning 字段，仅用于说明原因，不改变验收结论：现场验收
    要求写后回读一致，`verify_mismatch + warning` 仍按写入检查项判失败。
    """
    print("\nswitchboard hardware_check\n" + "=" * 60)
    print(f"配置：{report['config']}  设备：{', '.join(report['devices'])}")
    print(f"时间：{report['started_at']} → {report['finished_at']}")
    print("\n读数：")
    for row in report["reads"]:
        raw = " ".join(f"0x{word:04X}" for word in row["raw"] or [])
        unit = f" {row['unit']}" if row["unit"] else ""
        print(
            f"  {row['device']}.{row['point']:<16} addr={row['address']:<4} "
            f"{row['kind']:<16} {row['dtype']:<8} raw=[{raw}] "
            f"value={row['value']}{unit} [{row['quality']}]"
        )
    if report["writes"]:
        print("\n写入：")
        for receipt in report["writes"]:
            print(
                f"  {receipt['device_id']}.{receipt['point']}: {receipt['status']} "
                f"verified={receipt['verified']} prev={receipt['prev']} final={receipt['final']}"
            )
            if receipt["detail"]:
                print(f"    {receipt['detail']}")
            if receipt["warning"]:
                print(f"    [告警] {receipt['warning']}")
    if report["estop"]:
        print(f"\n急停：{len(report['estop'])} 个回路")
    print("\n检查：")
    for item in report["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"  [{mark}] {item['name']}  {item['detail']}")
    if warnings:
        print(f"\n告警 {len(warnings)} 条（仅说明原因，写入验收仍判失败）：")
        for receipt in warnings:
            print(
                f"  - {receipt['device_id']}.{receipt['point']}: {receipt['warning']}"
            )
    print("=" * 60)
    print("结果：通过" if report["ok"] else f"结果：失败 {report['failures']} 项")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hardware_check",
        description="现场验收：读点核对、可选写入与急停（默认只读）",
    )
    parser.add_argument("--config", default="config", help="配置目录（默认 ./config）")
    parser.add_argument(
        "--device",
        action="append",
        default=None,
        help="只检查这台设备（可重复）；同时限制 --write 与 --estop 的范围",
    )
    parser.add_argument(
        "--expect",
        action="append",
        default=[],
        metavar="DEVICE.POINT=VALUE",
        help="期望的工程值，如 power_distribution_room.voltage_l_n=220.0",
    )
    parser.add_argument(
        "--expect-raw",
        action="append",
        default=[],
        metavar="DEVICE.POINT=0x1234,0x5678",
        help="期望的原始字（地址基准核对）",
    )
    parser.add_argument(
        "--write",
        action="append",
        default=[],
        metavar="DEVICE.POINT=VALUE",
        help="验收写入一个点（显式给出才会写）",
    )
    parser.add_argument(
        "--risk",
        choices=["low", "medium", "high"],
        default="low",
        help="--write 的风险等级，影响确认规则（默认 low）",
    )
    parser.add_argument(
        "--confirm-token",
        default=None,
        metavar="TOKEN",
        help="重放上一次 confirm_pending 写入的确认 token（跨进程需共享确认密钥）",
    )
    parser.add_argument(
        "--estop", action="store_true", help="写完后执行急停（显式给出才会断输出）"
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except (ProfileError, SwitchboardError, ValueError) as exc:
        print(f"配置/运行错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
