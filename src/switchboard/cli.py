"""命令行入口。

    switchboard devices             列出设备与点
    switchboard read DEVICE POINT   读一个点
    switchboard set DEVICE POINT V  写一个点（on/off 或数值）
    switchboard stop [--device X]   急停（确定性路径）
    switchboard audit               查看最近的操作审计（--file 读历史 JSONL）
    switchboard policy check        校验设备档案与策略引用（不连设备）
    switchboard selftest            用 mock 跑一遍完整链路
    switchboard chat                进入对话
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from switchboard.agent.factory import build_llm, describe_llm
from switchboard.agent.llm import LLMClient
from switchboard.agent.session import AgentSession
from switchboard.config import (
    CONFIRM_SECRET_ENV,
    DEVICES_DIRNAME,
    POLICY_FILENAME,
    SCENES_FILENAME,
    SIGNALS_FILENAME,
    Runtime,
    build_runtime,
    default_transport_factory,
    load_devices,
    load_policy,
    load_scenes,
    load_signals,
    validate_scenes,
)
from switchboard.devices.profile import PointSpec
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import (
    PolicyConfigError,
    ProfileError,
    SettingsError,
    SignalError,
    SwitchboardError,
)
from switchboard.models import (
    CommandReceipt,
    DataType,
    DeviceCommand,
    PointValue,
    PolicyVerdict,
    Quality,
    ReceiptStatus,
    RiskLevel,
)
from switchboard.policy.audit import (
    AuditRecord,
    audit_files,
    read_audit_log,
    read_jsonl,
)
from switchboard.scheduling.models import ScheduledTask
from switchboard.scheduling.planner import plan_weather_auto_task
from switchboard.settings import key_source, load_llm_config, load_runtime_settings
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.scene import SetSceneArgs, SetSceneSkill

# --------------------------------------------------------------------------- #
# 参数
# --------------------------------------------------------------------------- #


def _common() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--config", default="config", help="配置目录（默认 ./config）"
    )
    return parser


def _build_parser() -> argparse.ArgumentParser:
    common = _common()
    parser = argparse.ArgumentParser(
        prog="switchboard", description="电控智能体 harness"
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("devices", parents=[common], help="列出设备与点")

    p_read = sub.add_parser("read", parents=[common], help="读取一个点")
    p_read.add_argument("device")
    p_read.add_argument("point")
    p_read.add_argument(
        "--raw",
        action="store_true",
        help="同时打印原始字、地址与字序（现场核对地址基准用）",
    )

    p_set = sub.add_parser("set", parents=[common], help="写入一个点")
    p_set.add_argument("device")
    p_set.add_argument("point")
    p_set.add_argument("value", help="on/off，或数值")
    p_set.add_argument("--confirm", default=None, help="待确认操作的 token")
    p_set.add_argument("--reason", default="CLI 手动操作")
    p_set.add_argument(
        "--risk",
        choices=["low", "medium", "high"],
        default="low",
        help="操作风险等级，影响确认规则（默认 low）",
    )
    p_set.add_argument(
        "--dry-run",
        action="store_true",
        help="只预演策略判定，不写硬件、不写审计（ALLOW 退出码 0，DENY/CONFIRM 为 1）",
    )

    p_stop = sub.add_parser("stop", parents=[common], help="急停")
    p_stop.add_argument("--device", default=None, help="只停这台设备")

    p_audit = sub.add_parser(
        "audit", parents=[common], help="查看审计记录（内存或历史 JSONL 文件）"
    )
    p_audit.add_argument(
        "--file",
        default=None,
        metavar="PATH",
        help="读取历史 JSONL 文件；不给则查当前进程的内存记录",
    )
    p_audit.add_argument(
        "--tail",
        type=int,
        default=50,
        metavar="N",
        help="只输出最后 N 条（默认 50；0 表示不限制）",
    )
    p_audit.add_argument(
        "--since",
        default=None,
        metavar="ISO8601",
        help="只输出该时刻之后的记录；不带时区按 UTC 解释",
    )
    p_audit.add_argument(
        "--json", action="store_true", help="输出 JSON 数组而不是 JSONL"
    )
    p_audit.add_argument(
        "--export",
        default=None,
        metavar="PATH",
        help="把选中的记录另存为 JSONL",
    )

    # `--config` 挂在 `check` 这一层，保持 `switchboard policy check --config DIR`
    # 的自然语序；`policy` 本身只做子命令分组。
    p_policy = sub.add_parser("policy", help="策略相关工具（当前只有 check）")
    policy_sub = p_policy.add_subparsers(dest="policy_action")
    policy_sub.add_parser(
        "check",
        parents=[common],
        help="校验设备档案与策略规则引用，不连设备",
    )

    p_schedule = sub.add_parser(
        "schedule", help="定时任务：查看列表、人工批准、取消（不连接设备）"
    )
    schedule_sub = p_schedule.add_subparsers(dest="schedule_action")
    p_schedule_list = schedule_sub.add_parser(
        "list", parents=[common], help="列出定时任务与批准状态"
    )
    p_schedule_list.add_argument("--json", action="store_true", help="输出 JSON")
    schedule_actions = (
        ("approve", "人工批准任务并授予无人值守执行权限"),
        ("cancel", "取消任务"),
    )
    for action, help_text in schedule_actions:
        p_action = schedule_sub.add_parser(action, parents=[common], help=help_text)
        p_action.add_argument("task_id", help="任务 id，可用 schedule list 查看")
        if action == "approve":
            p_action.add_argument("--by", default="cli", help="批准人标识（进审计）")
    p_schedule_plan = schedule_sub.add_parser(
        "plan",
        parents=[common],
        help="按 weather.yaml 的 auto_plan 规划天气调温任务（默认创建待批准任务）",
    )
    p_schedule_plan.add_argument(
        "--preview", action="store_true", help="只预览计划，不写入任务库"
    )
    p_schedule_plan.add_argument("--json", action="store_true", help="输出 JSON")

    sub.add_parser("selftest", parents=[common], help="用 mock 跑一遍完整链路")

    p_chat = sub.add_parser("chat", parents=[common], help="进入对话")
    p_chat.add_argument("--provider", default=None, help="llm.yaml 里的 provider 名")
    p_chat.add_argument("--model", default=None, help="覆盖 provider 的 model")

    sub.add_parser("models", parents=[common], help="列出已配置的模型提供方")

    p_serve = sub.add_parser("serve", parents=[common], help="启动 Web 界面")
    p_serve.add_argument("--host", default=None, help="覆盖 runtime.yaml 的 bind")
    p_serve.add_argument("--port", type=int, default=None, help="覆盖 runtime.yaml 的 port")

    # `--no-verify` 只对真正会执行写入的 set/chat 生效；其它子命令不接受它，
    # 避免出现「传了却静默忽略」的参数与文档不一致（stop/serve 永远回读）。
    no_verify_help = "跳过写后回读校验（不推荐；回执为 unverified，退出码 1）"
    p_set.add_argument("--no-verify", action="store_true", help=no_verify_help)
    p_chat.add_argument("--no-verify", action="store_true", help=no_verify_help)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2

    try:
        return asyncio.run(_dispatch(args))
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    except (ProfileError, PolicyConfigError, SettingsError, ValidationError) as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    except SwitchboardError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


async def _dispatch(args: argparse.Namespace) -> int:
    match args.command:
        case "devices":
            return await _devices(args)
        case "read":
            return await _read(args)
        case "set":
            return await _set(args)
        case "stop":
            return await _stop(args)
        case "audit":
            return await _audit(args)
        case "policy":
            return await _policy(args)
        case "schedule":
            return await _schedule(args)
        case "selftest":
            return await _selftest(args)
        case "chat":
            return await _chat(args)
        case "models":
            return await _models(args)
        case "serve":
            return await _serve(args)
        case _:  # pragma: no cover
            print(f"未知命令 {args.command}", file=sys.stderr)
            return 2


# --------------------------------------------------------------------------- #
# 运行时
# --------------------------------------------------------------------------- #


def _build_runtime_for(args: argparse.Namespace) -> Runtime:
    return build_runtime(
        args.config,
        verify_readback=not getattr(args, "no_verify", False),
    )


async def _start_runtime(rt: Runtime, *, prewarm: bool = True) -> None:
    results = await rt.start(prewarm=prewarm)
    for device_id, error in results.items():
        if error:
            print(f"[warn] {device_id} 连接失败：{error}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# 命令实现
# --------------------------------------------------------------------------- #


async def _devices(args: argparse.Namespace) -> int:
    # 只读本地档案，不连接/预热设备：设备离线时这条命令也应立即返回。
    rt = _build_runtime_for(args)
    print(rt.registry.describe())
    return 0


async def _read(args: argparse.Namespace) -> int:
    rt = _build_runtime_for(args)
    # 先校验设备/点位（本地档案），再连接设备；避免为一条拼错的命令等总线超时。
    device = rt.registry.get(args.device)
    spec = device.spec(args.point)
    try:
        await _start_runtime(rt)
        reading = await rt.gateway.read(device.id, spec.name)
        unit = f" {reading.unit}" if reading.unit else ""
        print(
            f"{reading.device_id}.{reading.point} = {reading.value}{unit}"
            f"  [{reading.quality}]"
        )
        if reading.error:
            print(f"  读取失败：{reading.error}")
        if args.raw:
            raw = " ".join(f"0x{word:04X}" for word in reading.raw or [])
            print(
                f"  raw=[{raw}]  address={spec.address}  kind={spec.kind.value}  "
                f"dtype={spec.dtype.value}  word_order={device.profile.word_order.value}  "
                f"read_at={reading.read_at.isoformat()}"
            )
        # 设备离线/地址错/传感器越界都要非零退出：巡检脚本不能把失败当成功。
        return 0 if reading.quality is Quality.GOOD else 1
    finally:
        await rt.stop()


async def _set(args: argparse.Namespace) -> int:
    rt = _build_runtime_for(args)
    # 未知设备/点位/非法数值在连接设备之前就报错，不触发任何总线访问。
    device = rt.registry.get(args.device)
    spec = device.spec(args.point)
    value = _parse_value(args.value, spec)

    command = DeviceCommand(
        device_id=device.id,
        point=spec.name,
        value=value,
        actor="cli",
        reason=args.reason,
    )

    risk = RiskLevel[args.risk.upper()]
    try:
        # 预演只连设备、不预热全部点、不起后台轮询：preview() 会按需刷新
        # 互锁条件点，没必要为了"看一眼判定"把整条总线读一遍。
        await _start_runtime(rt, prewarm=not args.dry_run)
        if args.dry_run:
            # 真实写入前会预热全部点，目标点读失败时影子读数是 ERROR，
            # 策略的 device_state 检查会拒绝。预演必须看到同一份目标点质量，
            # 否则预演 allow 而真实写入 rejected。
            await rt.gateway.read(device.id, spec.name)
            decision = await rt.gateway.preview(command, risk=risk)
            print(f"预演（未写入）：{args.device}.{args.point} → {value!r}")
            print(f"  判定：{decision.verdict.value}  rule={decision.rule_id or '-'}")
            if decision.reason:
                print(f"  {decision.reason}")
            return 0 if decision.verdict is PolicyVerdict.ALLOW else 1

        if args.confirm:
            receipt = await rt.gateway.confirm(command, args.confirm)
        else:
            receipt = await rt.gateway.write(command, risk=risk)

        _print_receipt(receipt)
        return 0 if receipt.status is ReceiptStatus.APPLIED and receipt.audit_ok else 1
    finally:
        await rt.stop()


async def _stop(args: argparse.Namespace) -> int:
    # 急停不做全量预热、不起后台轮询，也**不允许**跳过回读：
    # 总线慢或设备离线时，预热能让第一条断开命令等几十秒。
    rt = build_runtime(
        args.config, verify_readback=True, include_scheduler=False
    )
    if args.device is not None:
        # 先校验目标设备与可断开的输出点：拼错的设备名/无输出点的设备
        # 不能在置位共享急停闩锁、作废定时任务授权之后才报错退出。
        device = rt.registry.get(args.device)
        if not any(
            spec.emergency_stop for spec in device.profile.writable_points()
        ):
            print(
                f"配置错误：设备 {args.device!r} 没有可急停断开的输出点。",
                file=sys.stderr,
            )
            return 2
    try:
        await _start_runtime(rt, prewarm=False)
        receipts = await rt.gateway.emergency_stop(
            device_id=args.device, actor="cli-estop"
        )
        # 共享任务库的急停代次推进与授权作废由 gateway 的运行时钩子在急停时完成，
        # 这里不再重复调用 register_estop（否则会双重递增代次）。
        if not receipts:
            print("没有可断开的开关点。")
            return 1
        for receipt in receipts:
            _print_receipt(receipt)
        # 审计降级时即使硬件动作成功，也要非零退出：让脚本/现场人员看见「这次操作没落账」。
        ok = all(r.ok and r.audit_ok for r in receipts)
        print(f"\n共 {len(receipts)} 个回路，成功 {sum(r.ok for r in receipts)} 个。")
        return 0 if ok else 1
    finally:
        await rt.stop()


async def _audit(args: argparse.Namespace) -> int:
    """查看审计记录：默认查内存；给了 `--file` 就读历史 JSONL，不装配运行时。"""
    if args.tail < 0:
        print("--tail 不能为负数（0 表示不限制）", file=sys.stderr)
        return 2

    since: datetime | None = None
    if args.since:
        try:
            since = _parse_since(args.since)
        except ValueError:
            print(
                f"--since 无法解析：{args.since!r}（示例：2026-12-08T12:00:00Z）",
                file=sys.stderr,
            )
            return 2

    problems: list[str] = []
    source = args.file
    #: 显式 --file 只读那一个文件；默认路径要把轮转分片一起读进来，
    #: 否则 Windows 上 rename 失败切分片之后，最新记录会"消失"。
    explicit_source = bool(source)
    if not source:
        # 不给 --file 时默认读 runtime.yaml 配置的审计文件；
        # 每个 CLI 进程都是新内存，只查内存永远是空的。
        configured = _default_audit_path(args.config)
        # 活动文件可能不存在（被清理/只留下轮转分片），分片同样算有历史。
        if audit_files(configured):
            source = str(configured)
    if source:
        try:
            if explicit_source:
                records, problems = read_jsonl(source)
            else:
                records, problems = read_audit_log(source)
        except OSError as exc:
            print(f"无法读取审计文件 {source}：{exc}", file=sys.stderr)
            return 1
    else:
        # CLI 每个进程都是全新内存，没有历史文件就没有可显示的记录；
        # 不为此装配运行时/连接设备（设备离线时也能立即返回空结果）。
        records = []
    args.file = source

    for problem in problems:
        print(f"[warn] {args.file} {problem}", file=sys.stderr)
    if since is not None:
        records = [record for record in records if record.ts >= since]
    if args.tail > 0:
        records = records[-args.tail :]

    if args.json:
        payload = [record.model_dump(mode="json") for record in records]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if not records:
            print("（暂无审计记录）")
        for record in records:
            print(record.to_jsonl())

    if args.export:
        try:
            _export_jsonl(args.export, records)
        except OSError as exc:
            print(f"无法导出到 {args.export}：{exc}", file=sys.stderr)
            return 1
        print(f"已导出 {len(records)} 条到 {args.export}", file=sys.stderr)

    return 0


# --------------------------------------------------------------------------- #
# policy
# --------------------------------------------------------------------------- #


async def _policy(args: argparse.Namespace) -> int:
    """`policy check`：装载档案与策略并校验引用，不连接设备、不装配运行时。

    契约：配置合法时返回 0 并打印规则摘要；档案/策略错误抛
    `ProfileError` / `PolicyConfigError`，由 `main()` 统一映射为退出码 2。
    与热更新前置自检语义一致：`policy.yaml` 缺失不算「0 条规则通过」，
    场景/信号引用也在这里一并校验。
    """
    if getattr(args, "policy_action", None) != "check":
        print("用法：switchboard policy check --config DIR", file=sys.stderr)
        return 2
    root = Path(args.config)
    policy_path = root / POLICY_FILENAME
    if not policy_path.exists():
        print(
            f"配置错误：{POLICY_FILENAME} 不存在（{policy_path}）；"
            "热更新会拒绝用空策略替换，拒绝校验通过",
            file=sys.stderr,
        )
        return 2
    profiles = load_devices(root / DEVICES_DIRNAME)
    registry = DeviceRegistry.build(profiles, default_transport_factory)
    config = load_policy(policy_path, registry)
    try:
        resolver = load_signals(root / SIGNALS_FILENAME, registry)
    except SignalError as exc:
        raise PolicyConfigError(str(exc)) from exc
    scenes = load_scenes(root / SCENES_FILENAME)
    validate_scenes(scenes, resolver)
    print(
        f"策略校验通过：{len(config.rules)} 条规则，"
        f"确认阈值 {config.confirm_threshold.name.lower()}"
    )
    for rule in config.rules:
        print(f"  {rule.id}  {type(rule).__name__}")
    return 0


# --------------------------------------------------------------------------- #
# schedule
# --------------------------------------------------------------------------- #


async def _schedule(args: argparse.Namespace) -> int:
    """`schedule list|approve|cancel|plan`：管理定时任务，不连接设备。"""
    action = getattr(args, "schedule_action", None)
    if action not in {"list", "approve", "cancel", "plan"}:
        print(
            "用法：switchboard schedule list|approve|cancel|plan --config DIR",
            file=sys.stderr,
        )
        return 2
    rt = build_runtime(args.config)
    try:
        return await _schedule_with_runtime(rt, args, action)
    finally:
        await rt.stop()


async def _schedule_with_runtime(
    rt: Runtime, args: argparse.Namespace, action: str
) -> int:
    store = rt.scheduler_store
    if store is None:
        print("定时任务未启用或存储不可用（检查 runtime.yaml 的 scheduler）。", file=sys.stderr)
        return 2
    if action == "list":
        try:
            tasks = await asyncio.to_thread(store.list_tasks)
            if getattr(args, "json", False):
                runs = await asyncio.to_thread(store.list_runs, limit=30)
                payload = {
                    "timezone": store.timezone,
                    "tasks": [item.model_dump(mode="json") for item in tasks],
                    "runs": [run.model_dump(mode="json") for run in runs],
                }
                print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
                return 0
        except (SwitchboardError, sqlite3.Error, OSError) as exc:
            print(f"操作失败：{exc}", file=sys.stderr)
            return 1
        if not tasks:
            print("还没有定时任务。")
            return 0
        for item in tasks:
            when = (
                f"cron {item.cron}"
                if item.cron
                else f"单次 {_local_time(item.run_at, item.timezone)}"
            )
            print(
                f"{item.id}  [{item.approval_status.value}]  {item.name}\n"
                f"  动作 {item.action_skill} {item.action_args}\n"
                f"  计划 {when}（{item.timezone}）；"
                f"下次 {_local_time(item.next_run_at, item.timezone)}\n"
                f"  上次 {item.last_status or '未执行'} {item.last_detail}".rstrip()
            )
        return 0

    if action == "plan":
        if rt.weather is None:
            print("未配置天气服务（缺少 config/weather.yaml）。", file=sys.stderr)
            return 2
        now = datetime.now(UTC)
        try:
            planned = await asyncio.to_thread(
                plan_weather_auto_task,
                store,
                rt.weather.config,
                create=not bool(getattr(args, "preview", False)),
                actor="cli:schedule-plan",
                now=now,
            )
        except (SwitchboardError, sqlite3.Error, OSError) as exc:
            print(f"操作失败：{exc}", file=sys.stderr)
            return 1
        if not planned.enabled:
            print(planned.detail, file=sys.stderr)
            return 2
        if getattr(args, "json", False):
            print(json.dumps(planned.model_dump(mode="json"), ensure_ascii=False, indent=2))
        else:
            print(planned.detail)
            if planned.next_runs:
                print(f"预计执行：{'、'.join(planned.next_runs)}")
        if planned.created and planned.task is not None:
            audit_ok = True
            try:
                await rt.audit.start()
                audit_ok = rt.audit.record_event(
                    "schedule_planned",
                    actor="cli:schedule-plan",
                    detail=planned.detail,
                    data={
                        "task_id": planned.task.id,
                        "name": planned.task.name,
                        "skill": planned.skill,
                        "when": planned.when,
                        "next_runs": planned.next_runs,
                    },
                )
            finally:
                await rt.audit.stop()
            if not audit_ok or rt.audit.degraded:
                print(
                    f"[warn] 审计降级：{rt.audit.last_error or '规划事件未落盘'}",
                    file=sys.stderr,
                )
                return 1
        return 0

    task_id = args.task_id
    now = datetime.now(UTC)
    selected: ScheduledTask | None = None
    event = ""
    detail = ""
    try:
        if action == "approve":
            def _estop_state() -> tuple[int, bool]:
                # 先读代次再读闩锁：两者之间若发生急停+复位，代次变化会被
                # 批准前后的两次读取发现，不能被"已复位"掩盖。
                return rt.gateway.estop_generation, rt.gateway.halted

            generation_before, halted_before = await asyncio.to_thread(_estop_state)
            if halted_before:
                print("急停闩锁生效中，不能批准定时任务。", file=sys.stderr)
                return 1
            selected = await asyncio.to_thread(
                store.approve_task,
                task_id,
                approved_by=args.by,
                policy_confirm_hash=rt.policy.confirm_policy_fingerprint(),
                approval_expires_at=now + timedelta(days=store.approval_ttl_days),
                now=now,
                expected_estop_generation=generation_before,
            )
            generation_after, halted_after = await asyncio.to_thread(_estop_state)
            if halted_after or generation_after != generation_before:
                # 检查-再执行竞态兜底（原子检查在 ScheduleStore.approve_task 的
                # 同一事务里）：批准落库后若急停闩锁置位或代次前进（含急停后
                # 已复位），立即撤回批准，避免旧授权在复位后复活。
                with contextlib.suppress(SwitchboardError, sqlite3.Error, OSError):
                    await asyncio.to_thread(
                        store.mark_needs_reapproval,
                        task_id,
                        reason="批准期间急停闩锁生效或急停代次变化，需解除急停后重新批准",
                        now=now,
                    )
                print(
                    "急停闩锁在批准期间生效或急停代次变化，已撤销本次批准；"
                    "任务需解除急停后重新批准。",
                    file=sys.stderr,
                )
                return 1
            event = "schedule_approved"
            detail = f"批准定时任务「{selected.name}」"
            print(
                f"已批准 {selected.id}「{selected.name}」；"
                f"下次执行 {_local_time(selected.next_run_at, selected.timezone)}；"
                f"授权到期 {selected.approval_expires_at}。"
                "任务只在 switchboard serve 运行时执行。"
            )
        else:
            selected = await asyncio.to_thread(
                store.cancel_task, task_id, actor="cli", now=now
            )
            if selected is None:
                print(f"没有找到定时任务 {task_id!r}。", file=sys.stderr)
                return 1
            event = "schedule_cancelled"
            detail = f"取消定时任务「{selected.name}」"
            print(f"已取消 {selected.id}「{selected.name}」，后续不会再执行。")
    except (SwitchboardError, sqlite3.Error, OSError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1
    if selected is None:  # pragma: no cover - 两个分支都赋值或已返回
        print("操作失败：未找到定时任务。", file=sys.stderr)
        return 1
    audit_ok = True
    try:
        await rt.audit.start()
        audit_ok = rt.audit.record_event(
            event,
            actor=f"cli:{getattr(args, 'by', 'cli')}",
            detail=detail,
            data={"task_id": selected.id},
        )
    finally:
        await rt.audit.stop()
    # 与 _set/_stop 一致：审批事件没有落盘时不能当成功退出。
    if not audit_ok or rt.audit.degraded:
        print(
            f"[warn] 审计降级：{rt.audit.last_error or '审批事件未落盘'}",
            file=sys.stderr,
        )
        return 1
    return 0


# --------------------------------------------------------------------------- #
# selftest
# --------------------------------------------------------------------------- #


async def _selftest(args: argparse.Namespace) -> int:
    """用 mock 跑一遍完整链路，覆盖：读取、写入回读、越界拒绝、机房读数、
    确认拦截、场景、急停。不连硬件、不调模型。

    调度器与使用历史在自检里关闭：`emergency_stop` 会推进共享急停代次并撤销
    已批准任务，自检不该把生产闩锁留在置位状态、动到定时任务授权表或打开
    生产历史库。审计仍写配置目录，这样“审计未降级”检查的是真实落盘路径。
    """
    base_settings = load_runtime_settings(Path(args.config))
    settings = base_settings.model_copy(
        update={
            "scheduler": base_settings.scheduler.model_copy(update={"enabled": False}),
            "history": base_settings.history.model_copy(update={"enabled": False}),
        }
    )
    rt = build_runtime(args.config, settings=settings)
    try:
        return await _selftest_body(rt)
    finally:
        await rt.stop()


async def _selftest_body(rt: Runtime) -> int:
    await rt.start()
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        checks.append((name, bool(condition), detail))

    # 1. 初始状态
    initial = await rt.gateway.read("chiller_plant", "chiller_1_run")
    check(
        "读取初始状态",
        initial.value is True and initial.quality.value == "good",
        f"1#冷水机组运行={initial.value} [{initial.quality.value}]",
    )

    # 2. 写入并回读（板换二次侧调节阀设定）
    switched = await rt.gateway.write(
        DeviceCommand(
            device_id="heat_exchanger_plant",
            point="hx_1_valve_setpoint",
            value=50,
            actor="selftest",
            reason="selftest 阀位设定",
        )
    )
    check(
        "写后回读校验",
        switched.status is ReceiptStatus.APPLIED and switched.verified is True,
        f"status={switched.status.value} verified={switched.verified}",
    )

    # 3. 越界拒绝
    over_range = await rt.gateway.write(
        DeviceCommand(
            device_id="heat_exchanger_plant",
            point="hx_1_valve_setpoint",
            value=150,
            actor="selftest",
            reason="selftest 故意越界",
        )
    )
    check(
        "越界被策略拒绝",
        over_range.status is ReceiptStatus.REJECTED,
        f"rule={over_range.decision.rule_id if over_range.decision else None}",
    )

    # 4. 机房读数与缩放（送风温度设定点 scale 0.1 + 板换阀实际开度跟随上一步设定）
    temp = await rt.gateway.read("fresh_air_plant", "fresh_air_unit_1_temp_setpoint")
    opening = await rt.gateway.read("heat_exchanger_plant", "hx_1_valve_opening")
    check(
        "设定点读数与缩放",
        abs(float(temp.value) - 24.0) < 1e-6 and float(opening.value) == 50.0,
        f"送风温度设定={temp.value}°C 板换阀实际开度={opening.value}%",
    )

    # 5. 设备启停需人工确认：生活热水循环泵写入应停在待确认，不碰设备
    pending = await rt.gateway.write(
        DeviceCommand(
            device_id="dhw_plant",
            point="dhw_low_zone_pump_enable",
            value=False,
            actor="selftest",
            reason="selftest 确认拦截",
        )
    )
    check(
        "设备启停需确认",
        pending.status is ReceiptStatus.CONFIRM_PENDING
        and (pending.decision.rule_id == "CF-dhw" if pending.decision else False),
        f"status={pending.status.value} "
        f"rule={pending.decision.rule_id if pending.decision else None}",
    )

    # 6. 场景：一次意图 → 多条命令 → 整批判定 → 回读
    scene_ctx = SkillContext(
        rt.gateway,
        rt.shadow,
        rt.registry,
        rt.resolver,
        scenes=rt.scenes,
        session_id="selftest",
    )
    scene = await SetSceneSkill().run(SetSceneArgs(scene="outpatient_day"), scene_ctx)
    fan = await rt.gateway.read("fresh_air_plant", "fresh_air_unit_1_enable")
    valve = await rt.gateway.read("fresh_air_plant", "air_valve_1_setpoint")
    airflow = await rt.gateway.read("fresh_air_plant", "diffuser_1_airflow_setpoint")
    check(
        "场景批量执行",
        scene.ok
        and scene.data.get("applied") == 8
        and fan.value is True
        and float(valve.value) == 80.0
        and float(airflow.value) == 80.0,
        f"applied={scene.data.get('applied')}/{scene.data.get('total')} "
        f"fan={fan.value} valve={valve.value} airflow={airflow.value}",
    )

    # 7. 急停：跳过互锁与设备状态，断开全部可写输出（模拟量回到安全值）
    stops = await rt.gateway.emergency_stop(actor="selftest-estop")
    pump_after = await rt.gateway.read("dhw_plant", "dhw_low_zone_pump_enable")
    valve_after = await rt.gateway.read("fresh_air_plant", "air_valve_1_setpoint")
    check(
        "急停断开全部可写输出",
        bool(stops)
        and all(r.ok for r in stops)
        and pump_after.value is False
        and float(valve_after.value) == 0.0,
        f"{len(stops)} 个输出，dhw_pump={pump_after.value} fresh_valve={valve_after.value}",
    )

    # 8. 审计完整性（含场景的 4 条）与落盘健康
    check("审计记录完整", len(rt.audit) >= 9, f"{len(rt.audit)} 条记录")
    # 只数内存条数会在磁盘满/目录不可写时给出虚假的全绿结论。
    check(
        "审计未降级",
        not rt.audit.degraded,
        rt.audit.last_error or "ok",
    )

    print("\nswitchboard selftest\n" + "-" * 48)
    for name, ok, detail in checks:
        mark = "[ok]  " if ok else "[FAIL]"
        line = f"{mark} {name}"
        if detail:
            line += f"  —— {detail}"
        print(line)
    failures = sum(1 for _, ok, _ in checks if not ok)
    print("-" * 48)
    print(f"{len(checks) - failures}/{len(checks)} 通过")
    return 0 if failures == 0 else 1


# --------------------------------------------------------------------------- #
# chat
# --------------------------------------------------------------------------- #


async def _chat(args: argparse.Namespace) -> int:
    rt = _build_runtime_for(args)
    session: AgentSession | None = None
    try:
        await _start_runtime(rt)
        llm_config = load_llm_config(args.config)

        llm: LLMClient = build_llm(llm_config, provider=args.provider, model=args.model)
        mode = describe_llm(llm_config, provider=args.provider, model=args.model)

        session = AgentSession(
            llm=llm,
            skills=rt.skills,
            registry=rt.registry,
            resolver=rt.resolver,
            gateway=rt.gateway,
            shadow=rt.shadow,
            scenes=rt.scenes,
            history=rt.history.catalog if rt.history is not None else None,
            weather=rt.weather,
            schedules=rt.scheduler_store,
            schedule_timezone=rt.settings.scheduler.timezone,
        )

        print(f"switchboard chat（{mode}，会话 {session.session_id}）。输入 exit 退出。")
        while True:
            try:
                # 不要直接在事件循环里阻塞 input()：poll 模式的后台刷新与审计
                # writer 会在用户思考期间全部停摆。
                line = (await asyncio.to_thread(input, "> ")).strip()
            except EOFError:
                break
            if not line:
                continue
            if line in {"exit", "quit", "退出"}:
                break
            try:
                reply = await session.send(line)
            except Exception as exc:  # noqa: BLE001 - 交互模式不应崩掉
                print(f"[error] {type(exc).__name__}: {exc}")
                continue
            print(reply)
            await _chat_pending(session, rt)
    finally:
        # build_llm 抛配置/密钥错误时 session 还没建好，也必须停止 runtime
        #（刷新 poller、把审计队列刷盘）。
        if session is not None:
            await session.aclose()
        await rt.stop()
    return 0


async def _chat_pending(session: AgentSession, rt: Runtime) -> None:
    """把本轮产生的待确认操作摆给用户，而不是静默丢掉 token。"""
    pending = session.pending_confirmations
    if not pending:
        return
    print("以下操作需要人工确认：")
    for item in pending:
        command = item.command
        print(
            f"  {command.device_id}.{command.point} → {command.value!r}"
            f"（{item.reason or item.rule_id or '策略要求'}）"
        )
    try:
        answer = (await asyncio.to_thread(input, "确认执行？[y/N] ")).strip().lower()
    except EOFError:
        answer = ""
    if answer in {"y", "yes", "是"}:
        for item in pending:
            receipt = await rt.gateway.confirm(item.command, item.token)
            _print_receipt(receipt)
    else:
        print(
            "已跳过。token 只在本进程有效；跨进程确认请在同一 "
            f"{CONFIRM_SECRET_ENV} 下用 set --confirm 重试。"
        )
    session.clear_pending()


async def _models(args: argparse.Namespace) -> int:
    config = load_llm_config(args.config)
    print(f"默认 provider：{config.default}")
    print("")
    width = max((len(name) for name in config.providers), default=4)
    for name in sorted(config.providers):
        spec = config.providers[name]
        source = key_source(config, name)
        key_state = {
            "env": f"环境变量 {spec.api_key_env}",
            "keyring": "系统凭据库",
            "file": "本地文件（明文，装 keyring 可升级）",
            "none": f"未设置 {spec.api_key_env}",
        }[source]
        location = spec.base_url or "-"
        print(
            f"{name:<{width}}  {spec.kind:<14}  {spec.model:<20}  "
            f"{location}  key={key_state}"
        )
    return 0


async def _serve(args: argparse.Namespace) -> int:
    from switchboard.server import create_app, require_startable

    runtime = build_runtime(args.config)
    llm_config = load_llm_config(args.config)
    host = args.host or runtime.settings.server.bind
    port = args.port or runtime.settings.server.port
    require_startable(runtime, host=host)

    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - 可选依赖
        print("需要 fastapi 与 uvicorn：pip install -e '.[http]'", file=sys.stderr)
        raise SettingsError(str(exc)) from exc

    app = create_app(runtime, llm_config, bind=host, port=port)
    print(f"switchboard Web：http://{host}:{port}/  （Ctrl+C 退出）")
    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="info")
    )
    await server.serve()
    return 0


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #


def _parse_value(raw: str, spec: PointSpec) -> PointValue:
    if spec.kind.is_bit:
        lowered = raw.strip().lower()
        if lowered in {"on", "true", "1", "yes", "开", "打开"}:
            return True
        if lowered in {"off", "false", "0", "no", "关", "关闭"}:
            return False
        raise ProfileError(f"无法把 {raw!r} 解析为开关值（on / off）")
    try:
        text = raw.strip()
        value = int(text) if text.lstrip("-").isdigit() else float(text)
    except ValueError:
        raise ProfileError(f"无法把 {raw!r} 解析为数值") from None
    try:
        numeric = float(value)
    except OverflowError:
        raise ProfileError(
            f"无法把 {raw!r} 解析为可表示的有限数值（超出范围）"
        ) from None
    if not math.isfinite(numeric):
        raise ProfileError(f"无法把 {raw!r} 解析为有限数值（NaN/Inf 不能写入设备）")
    # 按档案 dtype 归一化数值类型：整型点一律 int，float32 点一律 float，
    # 保证 "26" 与 "26.0" 编码相同、确认 token 指纹也相同。
    if spec.dtype is DataType.FLOAT32:
        return numeric
    if (
        spec.dtype is not DataType.BOOL
        and isinstance(value, float)
        and value.is_integer()
    ):
        return int(value)
    return value


def _local_time(moment: datetime | None, tz_name: str) -> str:
    """按任务时区展示存储里的 UTC 时间（带偏移的 ISO 8601）。"""
    if moment is None:
        return "无"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return moment.astimezone(ZoneInfo(tz_name)).isoformat()
    except (ValueError, ZoneInfoNotFoundError):
        return moment.isoformat()


def _default_audit_path(config_dir: str) -> Path:
    """按 `runtime.yaml` 的 `audit.path` 解析审计文件位置（与 build_runtime 一致）。"""
    settings = load_runtime_settings(config_dir)
    path = Path(settings.audit.path)
    if not path.is_absolute():
        path = Path(config_dir).resolve().parent / path
    return path


def _parse_since(raw: str) -> datetime:
    """解析 `--since`。支持 ISO 8601、尾部 `Z`；不带时区按 UTC。"""
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _export_jsonl(path: str, records: list[AuditRecord]) -> None:
    """把记录写成 JSONL（与 `JsonlSink` 的行格式一致）。目录不存在时创建。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "".join(f"{record.to_jsonl()}\n" for record in records), encoding="utf-8"
    )


#: 回执状态的中文名。新增状态（如 `event`，只用于审计）没有文案时退回枚举值，
#: 不让 CLI 因为一张"理论上不会出现"的回执抛 `KeyError`。
_RECEIPT_STATUS_TEXT = {
    ReceiptStatus.APPLIED: "已执行",
    ReceiptStatus.REJECTED: "被拒绝",
    ReceiptStatus.CONFIRM_PENDING: "待确认",
    ReceiptStatus.VERIFY_MISMATCH: "回读不一致",
    ReceiptStatus.UNVERIFIED: "回读未校验",
    ReceiptStatus.FAILED: "执行失败",
}


def _print_receipt(receipt: CommandReceipt) -> None:
    status = _RECEIPT_STATUS_TEXT.get(receipt.status, receipt.status.value)
    print(f"{receipt.device_id}.{receipt.point}: {status}")
    print(f"  {receipt.prev} -> {receipt.final}（请求 {receipt.requested}）")
    if receipt.verified is not None:
        print(f"  回读校验：{'通过' if receipt.verified else '不一致'}")
    if receipt.detail:
        print(f"  {receipt.detail}")
    if receipt.warning:
        print(f"  [告警] {receipt.warning}")
    if (
        receipt.status is ReceiptStatus.CONFIRM_PENDING
        and receipt.decision
        and receipt.decision.confirm_token
    ):
        if os.environ.get(CONFIRM_SECRET_ENV):
            print(
                "  重新执行：switchboard set ... --confirm "
                f"{receipt.decision.confirm_token}"
            )
        else:
            print(
                "  确认 token 只在本进程内有效；跨进程确认请先设置 "
                f"{CONFIRM_SECRET_ENV}，并在同一密钥下重跑"
            )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
