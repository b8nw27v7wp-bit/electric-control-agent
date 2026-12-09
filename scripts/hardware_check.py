"""现场验收脚本：连设备 → 读点核对 → 可选写一个安全点 → 回读 → 可选急停。

对应 `docs/harness-plan.md` 的 M6.2（地址基准核对）与 M6.7（验收脚本）。
默认**只读**：不传 `--write` 不会产生任何写入，不传 `--estop` 不会断开输出。

用法::

    # 只读：打印每个点的地址、原始字、解码值与质量
    .venv/Scripts/python scripts/hardware_check.py --config config

    # 地址基准核对：确认某个点读到的原始字与设备手册一致
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --expect-raw energy_meter.power_total=0x0000,0x404C

    # 量程/缩放核对：确认解码后的工程值
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --expect energy_meter.voltage_l_n=220.0

    # 写一个安全点并回读，然后急停
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --write relay_board_1.relay_8=on --estop

    # 只演练一台设备：--estop 只断这台设备的输出，不碰其他设备
    .venv/Scripts/python scripts/hardware_check.py --config config \
        --device relay_board_1 --estop

    # 机器可读报告
    .venv/Scripts/python scripts/hardware_check.py --config config --json

所有写入都经过 `CommandGateway`：策略判定、写后回读、审计一条不少。
本脚本不提供跳过回读校验的开关——那正是现场验收要验证的东西。
`--estop` 默认跟随 `--device`；不传 `--device` 才是全局急停。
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
    DeviceCommand,
    PointReading,
    PointValue,
    Quality,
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
        return int(text) if text.lstrip("-").isdigit() else float(text)
    except ValueError:
        raise SystemExit(f"{spec.name}: 无法把 {raw!r} 解析为数值") from None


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
            words.append(int(token, 0) & 0xFFFF)
        except ValueError:
            raise SystemExit(f"--expect-raw 的 {token!r} 不是合法整数（支持 0x1234）") from None
    if not words:
        raise SystemExit("--expect-raw 至少需要一个字")
    return words


def _values_equal(expected: PointValue, actual: PointValue) -> bool:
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
    started_at = utcnow()
    checks: list[dict[str, Any]] = []
    reads: list[dict[str, Any]] = []
    writes: list[dict[str, Any]] = []
    estop: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    device_ids = args.device or runtime.registry.ids()
    connect = await runtime.start()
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
    for assignment in args.write:
        device_id, point, value_text = _parse_assignment(assignment, "--write")
        spec = runtime.registry.get(device_id).spec(point)
        value = _parse_scalar(value_text, spec)
        receipt = await runtime.gateway.write(
            DeviceCommand(
                device_id=device_id,
                point=point,
                value=value,
                actor="hardware_check",
                reason="hardware_check 现场验收写入",
            ),
            risk=RiskLevel[args.risk.upper()],
        )
        writes.append(receipt.model_dump(mode="json"))
        check(
            f"写入 {device_id}.{point}",
            receipt.ok and receipt.verified is True,
            f"status={receipt.status.value} verified={receipt.verified} "
            f"detail={receipt.detail or '-'} warning={receipt.warning or '-'}",
        )

    # --- 急停（可选）：确定性路径，不经过策略确认 ----------------------- #
    # `--estop` 跟随 `--device`：演练某台设备时不能顺手断开别的设备。
    # 不传 `--device` 才是全局急停。
    if args.estop:
        runtime.pause_refresh()
        estop_scope = list(args.device) if args.device else None
        receipts = []
        if estop_scope is None:
            receipts = await runtime.gateway.emergency_stop(actor="hardware_check-estop")
        else:
            for device_id in estop_scope:
                receipts.extend(
                    await runtime.gateway.emergency_stop(
                        device_id=device_id, actor="hardware_check-estop"
                    )
                )
        estop = [receipt.model_dump(mode="json") for receipt in receipts]
        scope_text = "、".join(estop_scope) if estop_scope else "全部设备"
        check(
            f"急停（{scope_text}）",
            bool(receipts) and all(receipt.ok for receipt in receipts),
            f"{len(receipts)} 个回路，成功 {sum(receipt.ok for receipt in receipts)} 个",
        )

    check("审计未降级", not runtime.audit.degraded, runtime.audit.last_error or "ok")
    await runtime.stop()

    failures = [item for item in checks if not item["ok"]]
    warnings = [receipt for receipt in writes if receipt.get("warning")]
    # 只有确实执行了急停才填范围：只读验收的报告不该看起来像断过输出。
    estop_scope = ""
    if args.estop:
        estop_scope = "、".join(args.device) if args.device else "全部设备"
    report = {
        "config": str(args.config),
        "started_at": started_at.isoformat(),
        "finished_at": utcnow().isoformat(),
        "devices": device_ids,
        "checks": checks,
        "reads": reads,
        "writes": writes,
        "estop": estop,
        "estop_scope": estop_scope,
        "ok": not failures,
        "failures": len(failures),
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        _print_text(report, warnings)
    return 0 if not failures else 1


def _print_text(report: dict[str, Any], warnings: list[dict[str, Any]]) -> None:
    """人类可读报告。警告来自回执的 warning 字段，不计入失败。"""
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
        print(f"\n急停（{report['estop_scope']}）：{len(report['estop'])} 个回路")
    print("\n检查：")
    for item in report["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"  [{mark}] {item['name']}  {item['detail']}")
    if warnings:
        print(f"\n告警 {len(warnings)} 条（不判失败）：")
        for receipt in warnings:
            print(f"  - {receipt['device_id']}.{receipt['point']}: {receipt['warning']}")
    print("=" * 60)
    print("结果：通过" if report["ok"] else f"结果：失败 {report['failures']} 项")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hardware_check",
        description="现场验收：读点核对、可选写入与急停（默认只读）",
    )
    parser.add_argument("--config", default="config", help="配置目录（默认 ./config）")
    parser.add_argument("--device", action="append", default=None, help="只检查这台设备（可重复）")
    parser.add_argument(
        "--expect",
        action="append",
        default=[],
        metavar="DEVICE.POINT=VALUE",
        help="期望的工程值，如 energy_meter.voltage_l_n=220.0",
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
        "--estop",
        action="store_true",
        help="写完后执行急停（显式给出才会断输出；范围跟随 --device）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except (ProfileError, SwitchboardError) as exc:
        print(f"配置/运行错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
