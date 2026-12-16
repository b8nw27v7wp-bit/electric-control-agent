"""稳定性浸泡：按指定周期跑 poller，周期性读写，采样 Task / 内存 / 审计文件。

对应 `docs/advance-plan.md` P2.1。默认**不写**任何点；只有显式给出
`--write-every` 与 `--write-target` 才会通过 `CommandGateway` 写入。

用法::

    # 60 秒加速浸泡：poll 100ms，每 2 秒翻转一个 mock 回路
    python scripts/soak.py --config config --duration 60 `
        --poll-interval 0.1 --write-every 2 `
        --write-target fresh_air_plant.fresh_air_unit_1_enable `
        --audit-path docs/field/evidence/soak-mock-audit.jsonl `
        --json --output docs/field/evidence/soak-mock.json

真机 8h 稳定性仍需现场执行；这个脚本用于提前发现 Task 泄漏、审计轮转与
长时间轮询下的明显问题，不能替代现场记录。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import tracemalloc
from collections import Counter
from pathlib import Path
from time import monotonic
from typing import Any

from switchboard.config import build_runtime
from switchboard.errors import ProfileError, SwitchboardError
from switchboard.models import DeviceCommand, ReceiptStatus, RiskLevel, utcnow
from switchboard.policy.audit import read_jsonl
from switchboard.settings import RuntimeSettings, load_runtime_settings


def _resolve_audit_path(config_dir: str, raw: str | None, settings: RuntimeSettings) -> Path:
    path = Path(raw or settings.audit.path)
    if not path.is_absolute():
        path = Path(config_dir).resolve().parent / path
    return path


def _split_target(text: str) -> tuple[str, str]:
    if "." not in text:
        raise SystemExit(f"--write-target 需要 DEVICE.POINT 形式，收到 {text!r}")
    device_id, point = text.split(".", 1)
    if not device_id or not point:
        raise SystemExit(f"--write-target 需要 DEVICE.POINT 形式，收到 {text!r}")
    return device_id, point


def _audit_stats(path: Path) -> tuple[int, list[str]]:
    """统计当前文件与轮转文件的记录数；坏行单独返回。"""
    candidates = [path]
    candidates.extend(sorted(path.parent.glob(f"{path.stem}-*{path.suffix}")))
    records = 0
    problems: list[str] = []
    for candidate in candidates:
        if not candidate.exists():
            continue
        found, bad = read_jsonl(candidate)
        records += len(found)
        problems.extend(f"{candidate.name}: {item}" for item in bad)
    return records, problems


async def _run(args: argparse.Namespace) -> int:
    settings = load_runtime_settings(args.config)
    audit_path = _resolve_audit_path(args.config, args.audit_path, settings)

    refresh = settings.state_refresh.model_copy(
        update={"mode": "poll", "interval_s": args.poll_interval}
    )
    audit = settings.audit.model_copy(
        update={
            "enabled": True,
            "path": str(audit_path),
            "keep": args.keep,
        }
    )
    if args.rotate_kb is not None:
        audit = audit.model_copy(update={"rotate_mb": args.rotate_kb / 1024.0})
    settings = settings.model_copy(update={"state_refresh": refresh, "audit": audit})

    write_target: tuple[str, str] | None = None
    if args.write_every > 0:
        if not args.write_target:
            raise SystemExit("--write-every 需要同时给 --write-target DEVICE.POINT")
        write_target = _split_target(args.write_target)
    elif args.write_target:
        raise SystemExit("--write-target 需要配合大于 0 的 --write-every")

    runtime = build_runtime(args.config, settings=settings)
    before = set(asyncio.all_tasks())
    tracemalloc.start()
    started_at = utcnow()
    samples: list[dict[str, Any]] = []
    writes = 0
    receipts: Counter[str] = Counter()
    write_value = False

    try:
        await runtime.start()
        if write_target is not None:
            device = runtime.registry.get(write_target[0])
            spec = device.spec(write_target[1])
            if not spec.kind.is_bit:
                raise SystemExit(
                    f"--write-target 必须是位点，"
                    f"{args.write_target} 是 {spec.kind.value}"
                )

        start = monotonic()
        end = start + args.duration
        next_write = start + args.write_every if write_target is not None else float("inf")
        sample_every = max(min(args.sample_every, args.duration), 0.01)
        next_sample = start + sample_every

        while True:
            now = monotonic()
            if now >= end:
                break
            # 写入与采样各自按自己的周期唤醒，避免写入被采样间隔拖慢
            await asyncio.sleep(max(min(next_sample, next_write, end) - now, 0.001))
            now = monotonic()

            if write_target is not None and now >= next_write:
                device_id, point = write_target
                write_value = not write_value
                receipt = await runtime.gateway.write(
                    DeviceCommand(
                        device_id=device_id,
                        point=point,
                        value=write_value,
                        actor="soak",
                        reason="soak 稳定性读写",
                    ),
                    risk=RiskLevel.LOW,
                )
                writes += 1
                receipts[receipt.status.value] += 1
                # 基于当前时刻重新排下一次写入：写入耗时超过周期时
                # 不再用 `next_write += write_every` 追赶造成突发写入。
                next_write = monotonic() + args.write_every

            if now >= next_sample:
                current, peak = tracemalloc.get_traced_memory()
                samples.append(
                    {
                        "elapsed_s": round(now - start, 2),
                        "tasks": len(asyncio.all_tasks()),
                        "memory_current_kib": round(current / 1024, 1),
                        "memory_peak_kib": round(peak / 1024, 1),
                        "audit_bytes": audit_path.stat().st_size
                        if audit_path.exists()
                        else 0,
                    }
                )
                next_sample += sample_every

        await runtime.stop()
        await asyncio.sleep(0.2)  # 让取消的 poller/writer 真正结束
    finally:
        await runtime.stop()  # 幂等：start 失败或中途异常时兜底清理

    after = set(asyncio.all_tasks())
    leaked = sorted(task.get_name() for task in after - before)
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    records, problems = _audit_stats(audit_path)
    audit_files = 1 + len(list(audit_path.parent.glob(f"{audit_path.stem}-*{audit_path.suffix}")))
    # 任何非 APPLIED 回执都算失败：REJECTED（被频率限制/互锁拦下）与
    # CONFIRM_PENDING（策略要求确认）不是"稳定通过"，而是脚本根本没写进去。
    not_applied = sum(
        count for status, count in receipts.items() if status != ReceiptStatus.APPLIED.value
    )
    applied = receipts.get(ReceiptStatus.APPLIED.value, 0)
    ok = (
        not leaked
        and not problems
        and not runtime.audit.degraded
        and not_applied == 0
        and (writes == 0 or applied > 0)
    )

    report = {
        "config": str(args.config),
        "started_at": started_at.isoformat(),
        "finished_at": utcnow().isoformat(),
        "duration_s": args.duration,
        "poll_interval_s": args.poll_interval,
        "write_target": args.write_target,
        "write_every_s": args.write_every,
        "writes": writes,
        "receipts": dict(receipts),
        "samples": samples,
        "summary": {
            "tasks_before": len(before),
            "tasks_after": len(after),
            "leaked_tasks": leaked,
            "memory_start_kib": samples[0]["memory_current_kib"] if samples else None,
            "memory_end_kib": round(current / 1024, 1),
            "memory_peak_kib": round(peak / 1024, 1),
            "audit_path": str(audit_path),
            "audit_files": audit_files,
            "audit_records": records,
            "audit_problems": problems,
            "audit_degraded": runtime.audit.degraded,
            "applied": applied,
            "not_applied": not_applied,
            "ok": ok,
        },
    }

    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary = report["summary"]
        print("\nswitchboard soak\n" + "=" * 60)
        print(
            f"时长={args.duration}s  poll={args.poll_interval}s  "
            f"写入={writes} 次  目标={args.write_target or '-'}"
        )
        print(
            f"Task：开始 {summary['tasks_before']}，结束 {summary['tasks_after']}，"
            f"泄漏 {summary['leaked_tasks'] or '无'}"
        )
        print(
            f"内存：开始 {summary['memory_start_kib']} KiB，结束 {summary['memory_end_kib']} KiB，"
            f"峰值 {summary['memory_peak_kib']} KiB"
        )
        print(
            f"审计：{summary['audit_files']} 个文件，{summary['audit_records']} 条记录，"
            f"降级={summary['audit_degraded']}"
        )
        if summary["audit_problems"]:
            for problem in summary["audit_problems"][:5]:
                print(f"  [warn] {problem}")
        print("=" * 60)
        print("结果：通过" if ok else "结果：失败")

    return 0 if ok else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="soak",
        description="稳定性浸泡：poll + 可选周期写入，采样 Task/内存/审计",
    )
    parser.add_argument("--config", default="config", help="配置目录（默认 ./config）")
    parser.add_argument(
        "--duration", type=float, default=60.0, help="浸泡时长（秒，默认 60）"
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="后台 poll 间隔（秒，默认 1.0；模拟可降到 0.1）",
    )
    parser.add_argument(
        "--sample-every", type=float, default=1.0, help="采样间隔（秒，默认 1）"
    )
    parser.add_argument(
        "--write-every",
        type=float,
        default=0.0,
        help="每多少秒翻转一次目标位点（0 表示只读）",
    )
    parser.add_argument(
        "--write-target",
        default=None,
        metavar="DEVICE.POINT",
        help="浸泡写入的位点（必须同时给 --write-every）",
    )
    parser.add_argument(
        "--audit-path", default=None, help="覆盖审计文件路径（默认取 runtime.yaml）"
    )
    parser.add_argument(
        "--rotate-kb",
        type=float,
        default=None,
        help="覆盖审计轮转阈值（KiB，用于演练轮转）",
    )
    parser.add_argument("--keep", type=int, default=10, help="轮转保留文件数（默认 10）")
    parser.add_argument("--output", default=None, metavar="PATH", help="把 JSON 报告写入文件")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    # `nan <= 0` 是 False，会让 `end = start + nan` 永远等不到——必须显式检查有限性。
    if not math.isfinite(args.duration) or args.duration <= 0:
        print("--duration 必须是正的有限数值", file=sys.stderr)
        return 2
    if not math.isfinite(args.poll_interval) or args.poll_interval <= 0.05:
        print("--poll-interval 必须大于 0.05", file=sys.stderr)
        return 2
    if not math.isfinite(args.sample_every) or args.sample_every <= 0:
        print("--sample-every 必须是正的有限数值", file=sys.stderr)
        return 2
    if not math.isfinite(args.write_every) or args.write_every < 0:
        print("--write-every 必须是非负的有限数值", file=sys.stderr)
        return 2
    if args.rotate_kb is not None and (
        not math.isfinite(args.rotate_kb) or args.rotate_kb <= 0
    ):
        print("--rotate-kb 必须是正的有限数值", file=sys.stderr)
        return 2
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
