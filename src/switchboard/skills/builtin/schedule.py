"""定时任务的 Agent 工具：创建、查看、取消。

安全边界：
- Agent 只能创建“待批准”任务，不能批准、不能给自己签发授权。
- 到点执行由服务端调度器按保存的 Skill 参数完成，不调用 LLM；人工批准时冻结的
  确认策略指纹/急停代次一旦变化，任务会停在待重新批准，不会自动放行。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, StrictBool

from switchboard.errors import ProfileError, ScheduleError, SignalError, WeatherError
from switchboard.models import RiskLevel, SkillResult, utcnow
from switchboard.scheduling.cron import CronExpression
from switchboard.scheduling.models import (
    ApprovalStatus,
    ScheduledTask,
    ScheduleKind,
    ScheduleView,
)
from switchboard.scheduling.planner import plan_weather_auto_task
from switchboard.scheduling.runner import SCHEDULABLE_SKILLS
from switchboard.scheduling.store import parse_when
from switchboard.skills.base import Skill, SkillContext
from switchboard.skills.builtin._helpers import (
    OptionalStrictNumber,
    StrictInteger,
    percent_to_engineering,
)
from switchboard.weather.service import compute_target_c

ScheduleSkillName = Literal[
    "apply_weather_setpoint",
    "set_temperature",
    "set_switch",
    "set_level",
    "set_scene",
]


_APPROVAL_LABELS: dict[ApprovalStatus, str] = {
    ApprovalStatus.PENDING: "待人工批准",
    ApprovalStatus.APPROVED: "已批准",
    ApprovalStatus.NEEDS_REAPPROVAL: "需重新批准",
    ApprovalStatus.REVOKED: "已取消",
    ApprovalStatus.EXPIRED: "已过期",
}

_SKILL_LABELS: dict[str, str] = {
    "apply_weather_setpoint": "按天气调温",
    "set_temperature": "设置温度",
    "set_switch": "开关设备",
    "set_level": "调节百分比",
    "set_scene": "执行场景",
}

_RUN_STATUS_LABELS: dict[str, str] = {
    "running": "执行中",
    "succeeded": "成功",
    "failed": "失败",
    "skipped": "跳过",
    "missed": "错过",
    "needs_reapproval": "需重新批准",
}

#: 仍有效的任务状态：同一动作 + 同一计划已有这些状态的任务时不再重复创建。
_ACTIVE_APPROVAL_STATUSES = frozenset(
    {
        ApprovalStatus.PENDING,
        ApprovalStatus.APPROVED,
        ApprovalStatus.NEEDS_REAPPROVAL,
    }
)


def _schedule_text(task: ScheduledTask) -> str:
    if task.schedule_kind is ScheduleKind.CRON:
        return f"计划 {task.cron}（时区 {task.timezone}）"
    return f"单次 {_local_iso(task.run_at, task.timezone)}"


def _find_duplicate_task(
    tasks: list[ScheduledTask],
    *,
    skill: str,
    action_args: dict[str, Any],
    kind: ScheduleKind,
    cron: str | None,
    run_at: datetime | None,
    timezone: str,
) -> ScheduledTask | None:
    """查找动作、参数与计划完全相同的有效任务（不看名称，名称不影响语义）。"""
    for task in tasks:
        if not task.enabled or task.approval_status not in _ACTIVE_APPROVAL_STATUSES:
            continue
        if task.action_skill != skill or task.action_args != action_args:
            continue
        if task.schedule_kind is not kind or task.timezone != timezone:
            continue
        if kind is ScheduleKind.CRON and task.cron == cron:
            return task
        if kind is ScheduleKind.ONCE and task.run_at == run_at:
            return task
    return None


def _local_iso(moment: datetime | None, tz_name: str) -> str:
    """按任务时区展示时间（存储里是 UTC，展示给用户/模型时换算并带偏移）。"""
    if moment is None:
        return "无"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return moment.astimezone(ZoneInfo(tz_name)).isoformat()
    except (ValueError, ZoneInfoNotFoundError):
        return moment.isoformat()


def _next_previews(task: ScheduledTask, count: int = 3) -> list[str]:
    if task.next_run_at is None:
        return []
    previews = [_local_iso(task.next_run_at, task.timezone)]
    if task.schedule_kind is not ScheduleKind.CRON or not task.cron:
        return previews
    cron = CronExpression(task.cron)
    try:
        tz = ZoneInfo(task.timezone)
    except (ValueError, ZoneInfoNotFoundError):
        return previews
    current = task.next_run_at
    while len(previews) < count:
        nxt = cron.next_after(current, tz)
        if task.expires_at is not None and nxt > task.expires_at:
            break
        previews.append(_local_iso(nxt, task.timezone))
        current = nxt
    return previews


def _action_args(args: CreateScheduleArgs, ctx: SkillContext) -> dict[str, Any]:
    """把扁平工具参数收敛成目标 Skill 的参数，并在创建时做一次静态校验。"""
    if args.skill == "apply_weather_setpoint":
        if ctx.weather is None:
            raise ScheduleError("未配置天气服务（缺少 config/weather.yaml），不能创建天气调温任务")
        for signal in ctx.weather.config.effective_target_signals:
            try:
                _, spec = ctx.resolve(signal)
            except SignalError as exc:
                raise ScheduleError(f"天气调温目标信号 {signal} 不可用：{exc}") from exc
            if spec.unit not in {"°C", "℃"} or not spec.effective_writable:
                raise ScheduleError(f"天气调温目标 {signal} 不是可写的温度设定点")
        return {}
    if args.skill == "set_temperature":
        if not args.target.strip():
            raise ScheduleError("set_temperature 需要提供 target（温度设定信号）")
        if args.temperature_c is None:
            raise ScheduleError("set_temperature 需要提供 temperature_c")
        try:
            _, spec = ctx.resolve(args.target.strip())
        except SignalError as exc:
            raise ScheduleError(str(exc)) from exc
        if not spec.effective_writable or spec.unit not in {"°C", "℃"}:
            raise ScheduleError(f"{args.target} 不是可写的温度设定点")
        # 与 SetTemperatureSkill 写入的值一致（保留两位小数）做量程与编码校验，
        # 避免保存一条到点必然被策略/编码拒绝的任务。
        target_temp = round(float(args.temperature_c), 2)
        try:
            spec.check_range(target_temp)
            spec.encode(target_temp)
        except ProfileError as exc:
            raise ScheduleError(f"温度设定不可执行：{exc}") from exc
        return {"target": args.target.strip(), "temperature_c": args.temperature_c}
    if args.skill == "set_switch":
        if not args.target.strip():
            raise ScheduleError("set_switch 需要提供 target（开关信号）")
        if args.on is None:
            raise ScheduleError("set_switch 需要提供 on（true=开，false=关）")
        try:
            _, spec = ctx.resolve(args.target.strip())
        except SignalError as exc:
            raise ScheduleError(str(exc)) from exc
        if not spec.effective_writable or not spec.kind.is_bit:
            raise ScheduleError(f"{args.target} 不是可写的开关量信号")
        return {"target": args.target.strip(), "on": args.on}
    if args.skill == "set_level":
        if not args.target.strip():
            raise ScheduleError("set_level 需要提供 target（数值调节信号）")
        if args.percent is None:
            raise ScheduleError("set_level 需要提供 percent")
        try:
            _, spec = ctx.resolve(args.target.strip())
        except SignalError as exc:
            raise ScheduleError(str(exc)) from exc
        if not spec.effective_writable or spec.kind.is_bit:
            raise ScheduleError(f"{args.target} 不是可写的数值调节信号")
        # 与 SetLevelSkill 共用同一套百分比校验：单位必须是 '%' 且量程完整，
        # 避免保存一条到点必然失败的任务。
        try:
            percent_to_engineering(spec, args.percent, name=args.target.strip())
        except ValueError as exc:
            raise ScheduleError(str(exc)) from exc
        return {"target": args.target.strip(), "percent": args.percent}
    if not args.scene.strip():
        raise ScheduleError("set_scene 需要提供 scene（场景名，先用 list_devices 查看）")
    if args.scene not in ctx.scenes.scenes:
        known = "、".join(sorted(ctx.scenes.scenes)) or "（无）"
        raise ScheduleError(f"没有场景 {args.scene!r}；可用场景: {known}")
    return {"scene": args.scene}


class CreateScheduleArgs(BaseModel):
    name: str = Field(min_length=1, max_length=80, description="任务名称，如 工作日早晨天气调温")
    skill: ScheduleSkillName = Field(description="到点执行的 Skill 名")
    when: str = Field(
        description=(
            "调度时间：5 字段 cron（分 时 日 月 周，按配置时区，如 '0 8 * * *' 表示每天 8:00），"
            "或 ISO 8601 单次时间（如 '2026-12-16T08:00:00+08:00'）"
        )
    )
    target: str = Field(default="", description="目标信号名；apply_weather_setpoint/set_scene 留空")
    temperature_c: OptionalStrictNumber = Field(
        default=None,
        allow_inf_nan=False,
        description="set_temperature 的目标温度（℃）；其它 skill 传 null",
    )
    percent: OptionalStrictNumber = Field(
        default=None,
        allow_inf_nan=False,
        description="set_level 的百分比；其它 skill 传 null",
    )
    on: StrictBool | None = Field(
        default=None, description="set_switch 的开关状态（true 开/false 关）；其它 skill 传 null"
    )
    scene: str = Field(default="", description="set_scene 的场景名；其它 skill 留空")
    catch_up_grace_min: StrictInteger = Field(
        default=30, ge=0, le=1440, description="服务停机错过时刻后的补跑宽限（分钟）"
    )
    expires_days: StrictInteger = Field(default=30, ge=1, le=365, description="任务有效天数")


class CreateScheduleSkill(Skill[CreateScheduleArgs]):
    name = "create_schedule"
    description = (
        "创建一个定时任务（待人工批准后才生效）。时间按配置时区（Asia/Shanghai）。"
        "可调度按天气调温、设温度、开关、调节百分比或执行场景。用户要求每天/某时自动执行时使用；"
        "创建后必须告诉用户任务 id 以及需要批准，不能声称已经生效。"
    )
    risk = RiskLevel.MEDIUM
    args_model = CreateScheduleArgs

    async def run(self, args: CreateScheduleArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        store = ctx.schedules
        if store is None:
            return SkillResult.failure("定时任务未启用（检查 runtime.yaml 的 scheduler.enabled）。")
        if args.skill not in SCHEDULABLE_SKILLS:  # pragma: no cover - Literal 已限定
            return SkillResult.failure(f"Skill {args.skill!r} 不允许被定时调度")
        if not args.name.strip():
            return SkillResult.failure("任务名称不能为空。")
        try:
            action_args = _action_args(args, ctx)
            # 用目标 Skill 自己的参数模型校验，避免保存一条到点必然失败的任务。
            if ctx.skill_registry is None:
                raise ScheduleError("Skill 注册表不可用，无法校验任务动作")
            target_skill = ctx.skill_registry.get(args.skill)
            target_skill.args_model.model_validate(action_args)
            now = utcnow()
            kind, cron, run_at, _next_run = parse_when(
                args.when, store.timezone, now=now
            )
            # 已有动作、参数与计划完全相同的有效任务时不重复创建（例如 serve 启动时
            # 自动规划的天气调温任务与用户口头创建的是同一条）。
            existing = await asyncio.to_thread(store.list_tasks, limit=500)
            duplicate = _find_duplicate_task(
                existing,
                skill=args.skill,
                action_args=action_args,
                kind=kind,
                cron=cron,
                run_at=run_at,
                timezone=store.timezone,
            )
            if duplicate is not None:
                view = ScheduleView.from_task(duplicate)
                previews = _next_previews(duplicate)
                status_text = _APPROVAL_LABELS.get(
                    duplicate.approval_status, "待处理"
                )
                pending_note = (
                    "该任务仍在等待人工批准，尚未生效；请直接批准已有任务，无需重复创建。"
                    if duplicate.approval_status is ApprovalStatus.PENDING
                    else "该任务已存在，无需重复创建。"
                )
                return SkillResult.success(
                    f"已存在相同的定时任务「{duplicate.name}」（{duplicate.id}），"
                    f"当前状态：{status_text}，未重复创建。{pending_note}"
                    f"预计执行时间：{'、'.join(previews) or '无'}。",
                    data={
                        "task": view.model_dump(mode="json"),
                        "next_runs": previews,
                        "needs_approval": (
                            duplicate.approval_status is not ApprovalStatus.APPROVED
                        ),
                        "created": False,
                        "duplicate": True,
                    },
                )
            # 调度库是 SQLite：阻塞调用放到线程里，不能卡住事件循环。
            task = await asyncio.to_thread(
                store.create_task,
                name=args.name.strip(),
                action_skill=args.skill,
                action_args=action_args,
                when=args.when,
                timezone=store.timezone,
                created_by=ctx.actor,
                catch_up_grace_s=args.catch_up_grace_min * 60,
                expires_at=now + timedelta(days=args.expires_days),
                now=now,
            )
        except (ScheduleError, ValueError) as exc:
            return SkillResult.failure(f"未创建：{exc}")
        previews = _next_previews(task)
        when_text = (
            f"计划 {task.cron}"
            if task.cron
            else f"单次 {_local_iso(task.run_at, task.timezone)}"
        )
        summary = (
            f"已创建定时任务「{task.name}」（{task.id}，{when_text}，时区 {task.timezone}），"
            f"状态：待人工批准，尚未生效。请用户批准后再执行；"
            f"预计执行时间：{'、'.join(previews) or '无'}。"
        )
        return SkillResult.success(
            summary,
            data={
                "task": ScheduleView.from_task(task).model_dump(mode="json"),
                "next_runs": previews,
                "needs_approval": True,
                "created": True,
                "duplicate": False,
            },
        )


class ListSchedulesArgs(BaseModel):
    """无参数。"""


class ListSchedulesSkill(Skill[ListSchedulesArgs]):
    name = "list_schedules"
    description = (
        "查看已发布的定时任务：计划、下次执行时间、批准状态和最近结果。只读。"
    )
    risk = RiskLevel.READ
    args_model = ListSchedulesArgs

    async def run(self, args: ListSchedulesArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        store = ctx.schedules
        if store is None:
            return SkillResult.failure("定时任务未启用（检查 runtime.yaml 的 scheduler.enabled）。")
        tasks = await asyncio.to_thread(store.list_tasks, limit=50)
        if not tasks:
            return SkillResult.success("还没有定时任务。", data={"tasks": []})
        lines = []
        for task in tasks:
            next_text = _local_iso(task.next_run_at, task.timezone)
            last = (
                "未执行"
                if not task.last_status
                else _RUN_STATUS_LABELS.get(task.last_status, "已执行")
            )
            lines.append(
                f"- {task.id}「{task.name}」："
                f"{_SKILL_LABELS.get(task.action_skill, '自定义操作')}；"
                f"{_schedule_text(task)}；"
                f"状态：{_APPROVAL_LABELS.get(task.approval_status, '待处理')}；"
                f"下次 {next_text}；上次 {last}"
            )
        return SkillResult.success(
            "定时任务：\n" + "\n".join(lines),
            data={"tasks": [ScheduleView.from_task(t).model_dump(mode="json") for t in tasks]},
        )


class CancelScheduleArgs(BaseModel):
    task_id: str = Field(description="要取消的任务 id，可先用 list_schedules 查看")
    confirm: StrictBool = Field(
        default=False,
        description="取消不可恢复；必须先向用户确认并得到明确同意后设为 true",
    )


class CancelScheduleSkill(Skill[CancelScheduleArgs]):
    name = "cancel_schedule"
    description = (
        "取消一个定时任务并作废它的无人值守授权。取消不可恢复；"
        "必须先向用户确认，得到同意后再带 confirm=true 重试。"
    )
    risk = RiskLevel.MEDIUM
    args_model = CancelScheduleArgs

    async def run(self, args: CancelScheduleArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        store = ctx.schedules
        if store is None:
            return SkillResult.failure("定时任务未启用（检查 runtime.yaml 的 scheduler.enabled）。")
        task_id = args.task_id.strip()
        if not task_id:
            return SkillResult.failure("cancel_schedule 需要提供 task_id。")
        if not args.confirm:
            return SkillResult.failure(
                f"取消定时任务 {task_id!r} 不可恢复，且会作废无人值守授权。"
                "请先向用户确认，得到明确同意后再用 confirm=true 重试；"
                "也可以由运维在 Web 页面或 CLI `switchboard schedule cancel` 取消。"
            )
        task = await asyncio.to_thread(
            store.cancel_task, task_id, actor=ctx.actor, now=utcnow()
        )
        if task is None:
            return SkillResult.failure(f"没有找到定时任务 {args.task_id!r}。")
        return SkillResult.success(
            f"已取消定时任务「{task.name}」（{task.id}），后续不会再执行。",
            data={"task": ScheduleView.from_task(task).model_dump(mode="json")},
        )


class PlanWeatherScheduleArgs(BaseModel):
    create: StrictBool = Field(
        default=False,
        description=(
            "false 仅预览计划（不写任务库）；true 按 config/weather.yaml 的 auto_plan "
            "创建一条待人工批准的任务（仍需用户批准后才生效）"
        ),
    )


class PlanWeatherScheduleSkill(Skill[PlanWeatherScheduleArgs]):
    name = "plan_weather_schedule"
    description = (
        "按 config/weather.yaml 的 auto_plan（名称、cron、宽限、有效期）自动规划天气调温"
        "定时任务：create=false 只预览，create=true 创建待人工批准任务（幂等；已取消的不重建）。"
        "用户要求「每天自动按天气调温」但没给具体时间，或想查看默认天气任务计划时使用；"
        "创建成功后必须告诉用户任务 id 与待批准状态，不能声称已生效。"
    )
    risk = RiskLevel.MEDIUM
    args_model = PlanWeatherScheduleArgs

    async def run(self, args: PlanWeatherScheduleArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        if ctx.weather is None:
            return SkillResult.failure("未配置天气服务（缺少 config/weather.yaml）。")
        if ctx.schedules is None:
            return SkillResult.failure("定时任务未启用（检查 runtime.yaml 的 scheduler.enabled）。")
        config = ctx.weather.config
        for signal in config.effective_target_signals:
            try:
                _, spec = ctx.resolve(signal)
            except SignalError as exc:
                return SkillResult.failure(f"天气调温目标信号 {signal} 不可用：{exc}")
            if not spec.effective_writable or spec.unit not in {"°C", "℃"}:
                return SkillResult.failure(
                    f"天气调温目标 {signal} 不是可写的温度设定点。"
                )
        try:
            result = await asyncio.to_thread(
                plan_weather_auto_task,
                ctx.schedules,
                config,
                create=args.create,
                actor=ctx.actor,
                now=utcnow(),
            )
        except (ScheduleError, ValueError) as exc:
            return SkillResult.failure(f"规划天气任务失败：{exc}")
        if not result.enabled:
            return SkillResult.failure(result.detail)
        data: dict[str, Any] = {"plan": result.model_dump(mode="json")}
        weather_note = ""
        try:
            snapshot = await ctx.weather.get_weather()
            decision = compute_target_c(snapshot, config)
            data["weather"] = snapshot.public_dict()
            data["decision"] = decision.model_dump(mode="json")
            weather_note = (
                f"当前 {snapshot.location_name} {snapshot.condition} "
                f"{snapshot.temperature_c:g}℃；{decision.explain()}；"
            )
        except WeatherError:
            weather_note = "当前天气暂不可用，不影响任务规划；到点执行时仍以当时天气为准；"
        return SkillResult.success(f"{weather_note}{result.detail}", data=data)
