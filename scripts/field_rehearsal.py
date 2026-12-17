"""现场流程离线演练：真实 Modbus TCP 模拟器 + 现有验收工具。

一次跑完：

1. 起 `scripts/sim_device.py`（真实 pymodbus TCP 从站，点表来自 `config/devices`）；
2. 写一份指向模拟器的临时配置；
3. `word_order_probe` 核对 32 位字序与原始字；
4. `hardware_check --expect-raw/--expect --write --estop` 走只读、写入、回读、急停；
5. `soak` 跑短时轮询 + 周期写入，检查 Task/内存/审计。

产物写到 `docs/field/evidence/tcp-rehearsal.json` 与同名 `.md`。这是**离线演练**，
不能替代 M6.3–M6.6 的真机、8h 与物理急停验收；报告里会明确标注。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from switchboard.config import DEVICES_DIRNAME, load_devices

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable


def _env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONIOENCODING": "utf-8",
    }


async def _run(cmd: list[str], *, timeout: float) -> dict[str, Any]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(ROOT),
        env=_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {
            "returncode": -1,
            "timeout": True,
            "stdout": "",
            "stderr": f"命令超时（{timeout}s）",
            "json": None,
        }
    stdout = out.decode("utf-8", errors="replace")
    stderr = err.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(stdout)
    except ValueError:
        parsed = None
    return {
        "returncode": proc.returncode,
        "timeout": False,
        "stdout": stdout,
        "stderr": stderr,
        "json": parsed,
    }


def _initial(profile: Any, point: str) -> Any:
    return profile.transport.initial.get(point, False if profile.points[point].kind.is_bit else 0)


def _expected_words(profile: Any, point: str) -> str:
    spec = profile.points[point]
    value = _initial(profile, point)
    words = spec.encode(value, word_order=profile.word_order)
    return ",".join(f"0x{word:04X}" for word in words)


async def _wait_ready(
    path: Path, proc: asyncio.subprocess.Process, timeout: float
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                pass
        if proc.returncode is not None:
            err = b""
            if proc.stderr is not None:
                err = await proc.stderr.read()
            raise RuntimeError(
                f"模拟器提前退出（code={proc.returncode}）：{err.decode('utf-8', 'replace')}"
            )
        await asyncio.sleep(0.05)
    raise TimeoutError(f"等待模拟器就绪超时（{timeout}s）")


def _command_ok(name: str, result: dict[str, Any]) -> bool:
    if result["returncode"] != 0 or result["json"] is None:
        return False
    if name == "word_order":
        return result["json"].get("recommended") == result["json"].get("profile_word_order")
    if name == "hardware_check":
        return bool(result["json"].get("ok"))
    if name == "soak":
        return bool(result["json"].get("summary", {}).get("ok"))
    return True


def _markdown(report: dict[str, Any]) -> str:
    lines = [
        "# TCP 现场流程离线演练",
        "",
        f"- 时间：{report['started_at']} → {report['finished_at']}",
        f"- 源配置：`{report['config']}`",
        f"- 模拟器：`{report['simulator']['host']}:{report['simulator']['port']}`，"
        f"units={report['simulator']['units']}",
        "- 性质：**离线演练**，不替代真机、RTU、8h 与物理急停验收。",
        "",
        "| 步骤 | 结果 | 说明 |",
        "|---|---|---|",
    ]
    for step in report["steps"]:
        detail = ""
        if step["name"] == "word_order" and step["json"]:
            detail = (
                f"raw={step['json'].get('raw_hex')} "
                f"建议={step['json'].get('recommended')}"
            )
        elif step["name"] == "hardware_check" and step["json"]:
            detail = f"检查 {len(step['json'].get('checks', []))} 项"
        elif step["name"] == "soak" and step["json"]:
            summary = step["json"].get("summary", {})
            detail = (
                f"{summary.get('applied')} 次 applied，"
                f"Task 泄漏={summary.get('leaked_tasks') or '无'}，"
                f"审计 {summary.get('audit_records')} 条"
            )
        lines.append(
            f"| {step['name']} | {'PASS' if step['ok'] else 'FAIL'} | {detail} |"
        )
    lines.extend(["", f"**总结果：{'通过' if report['ok'] else '失败'}**", ""])
    return "\n".join(lines)


async def _stop_simulator(
    proc: asyncio.subprocess.Process, *, timeout: float = 5.0
) -> str | None:
    """终止模拟器并等待退出；超时则强杀。返回非 None 表示清理异常。"""
    if proc.returncode is not None:
        return None
    with suppress_errors():
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except TimeoutError:
        with suppress_errors():
            proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except TimeoutError:
            return f"模拟器进程未能终止（PID {proc.pid}）"
        return f"模拟器未在 {timeout:g}s 内正常退出，已强制终止"
    except Exception as exc:  # noqa: BLE001 - 清理失败要写进报告而非覆盖原异常
        return f"停止模拟器失败：{type(exc).__name__}: {exc}"
    return None


def _soak_command(
    args: argparse.Namespace, sim_config: Path, audit_path: Path
) -> list[str]:
    """构造 soak 子进程命令。

    `--write-every 0` 是只读浸泡：不能再传 `--write-target`（soak 会因
    参数组合非法直接退出），只传 `--write-every 0`。
    """
    command = [
        PYTHON,
        str(ROOT / "scripts" / "soak.py"),
        "--config",
        str(sim_config),
        "--duration",
        str(args.soak_duration),
        "--poll-interval",
        str(args.poll_interval),
        "--write-every",
        str(args.write_every),
        "--audit-path",
        str(audit_path),
    ]
    if args.write_every > 0:
        command.extend(["--write-target", args.soak_target])
    command.append("--json")
    return command


async def _run_rehearsal(args: argparse.Namespace) -> dict[str, Any]:
    # 绝对路径：子进程 cwd 固定为 ROOT，相对 --config 若按调用者目录解析，
    # 主进程与模拟器会读到两份不同的配置。
    source = Path(args.config).resolve()
    profiles = load_devices(source / DEVICES_DIRNAME)
    word_point = args.word_point or _find_word_point(profiles)
    device_id = point = None
    profile = None
    if word_point is not None:
        device_id, point = _split_point(word_point)
        if device_id not in profiles:
            raise SystemExit(f"--word-point 引用了不存在的设备 {device_id!r}")
        profile = profiles[device_id]
        if point not in profile.points:
            raise SystemExit(f"--word-point 引用了不存在的点 {point!r}")

    started = datetime.now(UTC)
    with tempfile.TemporaryDirectory(prefix="switchboard-rehearsal-") as temp:
        temp_path = Path(temp).resolve()
        ready_path = temp_path / "ready.json"
        sim_config = temp_path / "field-sim"
        sim_cmd = [
            PYTHON,
            str(ROOT / "scripts" / "sim_device.py"),
            "--config",
            str(source),
            "--port",
            "0",
            "--emit-config",
            str(sim_config),
            "--ready-file",
            str(ready_path),
        ]
        sim = await asyncio.create_subprocess_exec(
            *sim_cmd,
            cwd=str(ROOT),
            env=_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        cleanup_warning: str | None = None
        try:
            try:
                ready = await _wait_ready(ready_path, sim, args.start_timeout)
            except (TimeoutError, RuntimeError) as exc:
                raise SystemExit(str(exc)) from exc

            hardware_cmd = [
                PYTHON,
                str(ROOT / "scripts" / "hardware_check.py"),
                "--config",
                str(sim_config),
                "--write",
                args.write,
                "--estop",
                "--json",
            ]
            if profile is not None and point is not None and device_id is not None:
                raw_words = _expected_words(profile, point)
                expected_value = _initial(profile, point)
                hardware_cmd[2:2] = [
                    "--expect-raw",
                    f"{device_id}.{point}={raw_words}",
                    "--expect",
                    f"{device_id}.{point}={expected_value}",
                ]
            # 额外工程值核对（默认主电压）。
            if args.expect:
                for item in args.expect:
                    hardware_cmd.extend(["--expect", item])

            steps: list[dict[str, Any]] = []
            commands: list[tuple[str, list[str], float]] = []
            if word_point is not None and profile is not None and point is not None:
                commands.append(
                    (
                        "word_order",
                        [
                            PYTHON,
                            str(ROOT / "scripts" / "word_order_probe.py"),
                            "--config",
                            str(sim_config),
                            "--point",
                            word_point,
                            "--expect",
                            str(_initial(profile, point)),
                            "--json",
                        ],
                        min(args.start_timeout, 30.0),
                    )
                )
            commands.append(("hardware_check", hardware_cmd, max(args.start_timeout, 60.0)))
            if not args.skip_soak:
                commands.append(
                    (
                        "soak",
                        _soak_command(
                            args, sim_config, temp_path / "audit-soak.jsonl"
                        ),
                        args.soak_duration + 30.0,
                    )
                )

            for name, command, timeout in commands:
                result = await _run(command, timeout=timeout)
                result["name"] = name
                result["ok"] = _command_ok(name, result)
                result["command"] = command
                steps.append(result)
        finally:
            cleanup_warning = await _stop_simulator(sim)

    finished = datetime.now(UTC)
    report = {
        "kind": "offline_tcp_rehearsal",
        "disclaimer": "离线 TCP 演练，不替代真机/RTU/8h/物理急停验收",
        "config": str(source),
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "simulator": ready,
        "cleanup_warning": cleanup_warning,
        "steps": steps,
        "ok": bool(steps) and all(step["ok"] for step in steps) and cleanup_warning is None,
    }
    return report


class suppress_errors:
    """极小上下文管理器：清理阶段不能因为 terminate 失败覆盖原异常。"""

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return True


def _find_word_point(profiles: dict[str, Any]) -> str | None:
    """没有显式指定时找第一个 32 位点；纯开关量/16 位配置返回 None（跳过字序核对）。"""
    for device_id in sorted(profiles):
        for name, spec in profiles[device_id].points.items():
            if spec.dtype.value in {"int32", "uint32", "float32"}:
                return f"{device_id}.{name}"
    return None


def _split_point(text: str) -> tuple[str, str]:
    if "." not in text:
        raise SystemExit(f"--word-point 需要 DEVICE.POINT 形式，收到 {text!r}")
    device_id, point = text.split(".", 1)
    return device_id, point


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="field_rehearsal",
        description="真实 Modbus TCP 模拟器 + 验收工具的离线现场演练",
    )
    parser.add_argument("--config", default="config", help="源配置目录（默认 ./config）")
    parser.add_argument(
        "--out-dir",
        default="docs/field/evidence",
        help="证据输出目录（默认 docs/field/evidence）",
    )
    parser.add_argument(
        "--word-point",
        default=None,
        metavar="DEVICE.POINT",
        help="用于字序/原始字核对的 32 位点；缺省自动找第一个 32 位点，找不到则跳过字序核对",
    )
    parser.add_argument(
        "--write",
        default="fresh_air_plant.air_valve_1_setpoint=50",
        metavar="DEVICE.POINT=VALUE",
        help="hardware_check 的安全点写入",
    )
    parser.add_argument(
        "--expect",
        action="append",
        default=["fresh_air_plant.fresh_air_unit_1_temp_setpoint=24.0"],
        metavar="DEVICE.POINT=VALUE",
        help="额外的工程值核对（可重复）",
    )
    parser.add_argument("--start-timeout", type=float, default=20.0)
    parser.add_argument("--skip-soak", action="store_true", help="跳过 soak 步骤")
    parser.add_argument("--soak-duration", type=float, default=20.0)
    parser.add_argument("--poll-interval", type=float, default=0.2)
    parser.add_argument("--write-every", type=float, default=2.0)
    parser.add_argument("--soak-target", default="fresh_air_plant.fresh_air_unit_1_enable")
    parser.add_argument(
        "--output", default=None, help="JSON 报告路径（默认 <out-dir>/tcp-rehearsal.json）"
    )
    parser.add_argument("--json", action="store_true", help="把 JSON 报告打到 stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not math.isfinite(args.write_every) or args.write_every < 0:
        print("--write-every 必须是非负的有限数值", file=sys.stderr)
        return 2
    try:
        report = asyncio.run(_run_rehearsal(args))
    except (KeyboardInterrupt, SystemExit):
        raise
    out_dir = Path(args.out_dir)
    output = Path(args.output) if args.output else out_dir / "tcp-rehearsal.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    markdown = output.with_suffix(".md")
    markdown.write_text(_markdown(report), encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("\nswitchboard field_rehearsal（离线 TCP）\n" + "=" * 60)
        for step in report["steps"]:
            print(f"  [{'PASS' if step['ok'] else 'FAIL'}] {step['name']}")
            if step["stderr"]:
                print(f"        {step['stderr'].splitlines()[-1]}")
        print("=" * 60)
        print(f"结果：{'通过' if report['ok'] else '失败'}（{output}）")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
