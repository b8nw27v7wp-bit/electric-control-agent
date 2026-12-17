"""天气调温的自动任务规划。

按 `config/weather.yaml` 的 `auto_plan` 模板生成一条待批准的
`apply_weather_setpoint` 定时任务。安全边界与 `create_schedule` 一致：
- 只创建 `pending_approval`，绝不自动批准、不写设备；
- 幂等：已有同名/同计划的活动任务时不重复创建；
- 尊重人工取消：同名任务被 `revoked` 后不自动重建；
- 过期（`expired`）任务视为可重新规划。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from switchboard.errors import ScheduleError
from switchboard.models import utcnow
from switchboard.scheduling.cron import parse_cron
from switchboard.scheduling.models import (
    ApprovalStatus,
    ScheduledTask,
    ScheduleKind,
    ScheduleView,
)
from switchboard.scheduling.store import ScheduleStore
from switchboard.weather.config import WeatherConfig

#: 自动规划任务的固定动作：确定性天气规则计算 + 经网关写温度设定点。
AUTO_PLAN_SKILL = "apply_weather_setpoint"

_APPROVAL_TEXT = {
    "pending_approval": "待人工批准",
    "approved": "已批准",
    "needs_reapproval": "需重新批准",
    "revoked": "已取消",
    "expired": "已过期",
}

_ACTIVE_STATUSES = frozenset(
    {
        ApprovalStatus.PENDING,
        ApprovalStatus.APPROVED,
        ApprovalStatus.NEEDS_REAPPROVAL,
    }
)


class AutoPlanResult(BaseModel):
    """一次自动任务规划的结果（不包含任何授权 token）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool
    created: bool
    skill: str = AUTO_PLAN_SKILL
    name: str
    when: str
    timezone: str
    next_runs: list[str] = Field(default_factory=list)
    task: ScheduleView | None = None
    existing: ScheduleView | None = None
    detail: str


def _utc(now: datetime | None) -> datetime:
    moment = now or utcnow()
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def next_runs(cron: str, timezone: str, after: datetime, *, count: int = 3) -> list[str]:
    """返回 cron 在 `after` 之后的前 `count` 个执行时刻（按任务时区的 ISO 8601）。"""
    expression = parse_cron(cron)
    try:
        tz = ZoneInfo(timezone)
    except Exception as exc:  # noqa: BLE001 - 配置期错误统一为 ScheduleError
        raise ScheduleError(f"未知时区 {timezone!r}") from exc
    current = _utc(after)
    runs: list[str] = []
    for _ in range(max(0, count)):
        nxt = expression.next_after(current, tz)
        runs.append(nxt.astimezone(tz).isoformat())
        current = nxt
    return runs


def _matches(task: ScheduledTask, *, name: str, cron: str, timezone: str) -> bool:
    return (
        task.action_skill == AUTO_PLAN_SKILL
        and task.action_args == {}
        and task.schedule_kind is ScheduleKind.CRON
        and task.cron == cron
        and task.timezone == timezone
        and task.name == name
    )


def plan_weather_auto_task(
    store: ScheduleStore,
    config: WeatherConfig,
    *,
    create: bool = False,
    actor: str = "system:weather-auto-plan",
    now: datetime | None = None,
) -> AutoPlanResult:
    """按 `config.auto_plan` 预览（`create=False`）或幂等创建（`create=True`）任务。

    契约：
    - `config.auto_plan.enabled` 为假时返回 `enabled=False`，不读写任务库；
    - 创建成功返回 `created=True` 且 `task` 为待批准任务；重复调用返回已有任务，
      `created=False`；同名任务曾被人工取消（`revoked`）时同样不重建；
    - 任务到执行期仍需人工批准；`serve` 到点执行时仍走策略、回读与审计。
    """
    plan = config.auto_plan
    timezone = store.timezone
    moment = _utc(now)
    preview = next_runs(plan.when, timezone, moment)
    if not plan.enabled:
        return AutoPlanResult(
            enabled=False,
            created=False,
            name=plan.name,
            when=plan.when,
            timezone=timezone,
            next_runs=preview,
            detail="自动任务规划未启用（config/weather.yaml 的 auto_plan.enabled=false）",
        )

    tasks = store.list_tasks(limit=500)
    matches = [
        task
        for task in tasks
        if _matches(task, name=plan.name, cron=plan.when, timezone=timezone)
    ]
    active = [task for task in matches if task.approval_status in _ACTIVE_STATUSES]
    if active:
        chosen = active[0]
        view = ScheduleView.from_task(chosen)
        return AutoPlanResult(
            enabled=True,
            created=False,
            name=plan.name,
            when=plan.when,
            timezone=timezone,
            next_runs=preview,
            existing=view,
            task=view,
            detail=(
                f"已存在天气调温任务「{chosen.name}」（{chosen.id}，"
                f"状态：{_APPROVAL_TEXT.get(chosen.approval_status.value, '待处理')}），"
                "不重复创建。"
            ),
        )
    revoked = [task for task in matches if task.approval_status is ApprovalStatus.REVOKED]
    if revoked:
        chosen = revoked[0]
        view = ScheduleView.from_task(chosen)
        return AutoPlanResult(
            enabled=True,
            created=False,
            name=plan.name,
            when=plan.when,
            timezone=timezone,
            next_runs=preview,
            existing=view,
            detail=(
                f"同名天气调温任务「{chosen.name}」已被取消（{chosen.id}），"
                "尊重人工取消，不自动重建；如需重新规划请修改 auto_plan.name 或手动创建。"
            ),
        )

    if not create:
        return AutoPlanResult(
            enabled=True,
            created=False,
            name=plan.name,
            when=plan.when,
            timezone=timezone,
            next_runs=preview,
            detail=(
                f"可创建待批准任务「{plan.name}」：cron {plan.when}（{timezone}），"
                f"动作：按天气调温，预计执行 {'、'.join(preview) or '无'}。"
            ),
        )

    task = store.create_task(
        name=plan.name,
        action_skill=AUTO_PLAN_SKILL,
        action_args={},
        when=plan.when,
        timezone=timezone,
        created_by=actor,
        catch_up_grace_s=plan.catch_up_grace_min * 60,
        expires_at=moment + timedelta(days=plan.expires_days),
        now=moment,
    )
    view = ScheduleView.from_task(task)
    return AutoPlanResult(
        enabled=True,
        created=True,
        name=task.name,
        when=plan.when,
        timezone=timezone,
        next_runs=preview,
        task=view,
        detail=(
            f"已创建天气调温任务「{task.name}」（{task.id}），状态：待人工批准，尚未生效；"
            f"预计执行：{'、'.join(preview) or '无'}。"
        ),
    )
