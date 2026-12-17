"""现场字序核对：读一个 32 位点，按 big / little 分别解码，与已知工程值比对。

对应 `docs/advance-plan.md` P1.5。只读，不写任何点；读数仍走 `CommandGateway`，
因此 `read_at` 与 `quality` 与正常链路一致。

用法::

    # 已知配电房总功率应该是 1267.25 kW
    python scripts/word_order_probe.py --config config \
        --point power_distribution_room.power_total --expect 1267.25

    # 只看两种字序各自解出什么
    python scripts/word_order_probe.py --config config \
        --point power_distribution_room.power_total --json

判定规则：

- 只有一种字序与 `--expect` 一致 → 建议采用该字序；退出码 0。
- 两种都不一致 → 说明地址/缩放/类型也可能有问题；退出码 1。
- 两种都一致（例如值为 0）→ 无法判定，换一个非对称的已知值；退出码 0 但给出警告。

不要用「改到读数看起来对」的方式猜字序；必须用已知寄存器/已知工程值核对。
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
from switchboard.models import PointValue, Quality, WordOrder


def _split_target(text: str) -> tuple[str, str]:
    if "." not in text:
        raise SystemExit(f"--point 需要 DEVICE.POINT 形式，收到 {text!r}")
    device_id, point = text.split(".", 1)
    if not device_id or not point:
        raise SystemExit(f"--point 需要 DEVICE.POINT 形式，收到 {text!r}")
    return device_id, point


def _parse_expected(raw: str, spec: PointSpec) -> PointValue:
    text = raw.strip()
    if spec.kind.is_bit:
        lowered = text.lower()
        if lowered in {"on", "true", "1", "yes", "开", "打开"}:
            return True
        if lowered in {"off", "false", "0", "no", "关", "关闭"}:
            return False
        raise SystemExit(f"{spec.name}: 无法把 {raw!r} 解析为开关值（on / off）")
    try:
        return int(text) if text.lstrip("-").isdigit() else float(text)
    except ValueError:
        raise SystemExit(f"{spec.name}: 无法把 {raw!r} 解析为数值") from None


def _values_equal(expected: PointValue | None, actual: PointValue | None) -> bool:
    if expected is None or actual is None:
        return False
    if isinstance(expected, bool) or isinstance(actual, bool):
        return bool(expected) == bool(actual)
    return math.isclose(float(expected), float(actual), rel_tol=1e-6, abs_tol=1e-9)


def _raw_hex(raw: list[int] | None) -> str:
    return " ".join(f"0x{word:04X}" for word in raw or [])


async def _run(args: argparse.Namespace) -> int:
    device_id, point = _split_target(args.point)
    runtime: Runtime = build_runtime(args.config)
    try:
        await runtime.start()
        device = runtime.registry.get(device_id)
        spec = device.spec(point)
        if spec.register_count < 2:
            print(
                f"{device_id}.{point} 只占 {spec.register_count} 个寄存器，"
                "word_order 不适用（只影响 int32/uint32/float32）",
                file=sys.stderr,
            )
            return 2

        reading = await runtime.gateway.read(device_id, point)
        raw = list(reading.raw or [])
        if len(raw) < 2:
            print(
                f"读取失败：{device_id}.{point} quality={reading.quality.value}，"
                "未取得原始字；先解决连接/地址问题再核对字序",
                file=sys.stderr,
            )
            return 1
        # quality!=GOOD 不中止：档案字序写错时按当前字序解码可能越界/NaN，
        # 但原始字仍可按 big/little 各自解码供诊断；quality 会如实写进报告。
        if reading.quality is not Quality.GOOD:
            print(
                f"注意：{device_id}.{point} 按档案字序解码 quality={reading.quality.value}；"
                "继续按两种字序解读原始字供诊断",
                file=sys.stderr,
            )
        big = spec.decode(raw, word_order=WordOrder.BIG)
        little = spec.decode(raw, word_order=WordOrder.LITTLE)
        current = device.profile.word_order

        expected: PointValue | None = None
        big_match: bool | None = None
        little_match: bool | None = None
        if args.expect is not None:
            expected = _parse_expected(args.expect, spec)
            big_match = _values_equal(expected, big)
            little_match = _values_equal(expected, little)

        report: dict[str, Any] = {
            "device": device_id,
            "point": point,
            "address": spec.address,
            "kind": spec.kind.value,
            "dtype": spec.dtype.value,
            "unit": spec.unit,
            "raw": raw,
            "raw_hex": _raw_hex(raw),
            "read_at": reading.read_at.isoformat(),
            "quality": reading.quality.value,
            "profile_word_order": current.value,
            "decoded": {
                WordOrder.BIG.value: big,
                WordOrder.LITTLE.value: little,
            },
            "expected": expected,
            "matches": (
                None
                if expected is None
                else {WordOrder.BIG.value: big_match, WordOrder.LITTLE.value: little_match}
            ),
            "recommended": None,
        }

        if big_match is not None and little_match is not None:
            if big_match and not little_match:
                report["recommended"] = WordOrder.BIG.value
            elif little_match and not big_match:
                report["recommended"] = WordOrder.LITTLE.value
            elif big_match and little_match:
                report["recommended"] = "ambiguous"
            else:
                report["recommended"] = "none"

        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        else:
            unit = f" {spec.unit}" if spec.unit else ""
            print(f"\nswitchboard word_order_probe  {device_id}.{point}")
            print("=" * 60)
            print(
                f"地址={spec.address}  kind={spec.kind.value}  dtype={spec.dtype.value}  "
                f"档案字序={current.value}"
            )
            print(f"原始字=[{_raw_hex(raw)}]  quality={reading.quality.value}  "
                  f"read_at={reading.read_at.isoformat()}")
            print(f"big    → {big}{unit}")
            print(f"little → {little}{unit}")
            if expected is not None:
                print(f"期望   → {expected}{unit}")
                print(
                    f"匹配   → big={big_match}  little={little_match}  "
                    f"建议={report['recommended']}"
                )
            print("=" * 60)

        if expected is None:
            return 0
        if report["recommended"] == "none":
            print(
                "两种字序都不匹配：地址、dtype、scale/offset 也可能不对，"
                "先按手册核对原始字",
                file=sys.stderr,
            )
            return 1
        if report["recommended"] == "ambiguous":
            print(
                "两种字序解出相同值（常见于 0），无法判定；换一个非对称的已知值再测",
                file=sys.stderr,
            )
        elif report["recommended"] != current.value:
            print(
                f"档案当前 word_order={current.value}，与建议的 "
                f"{report['recommended']} 不一致；改档案后重新只读核对",
                file=sys.stderr,
            )
        return 0
    finally:
        await runtime.stop()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="word_order_probe",
        description="只读核对 32 位点的 big/little 字序",
    )
    parser.add_argument("--config", default="config", help="配置目录（默认 ./config）")
    parser.add_argument(
        "--point",
        required=True,
        metavar="DEVICE.POINT",
        help="要核对的 32 位点，如 power_distribution_room.power_total",
    )
    parser.add_argument(
        "--expect",
        default=None,
        metavar="VALUE",
        help="已知工程值；给出后判定哪种字序匹配",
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
