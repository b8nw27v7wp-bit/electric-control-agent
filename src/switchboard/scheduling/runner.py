"""定时任务执行器：到点按保存的 Skill 参数执行，不调用 LLM。

它只是触发器：构造带 `grant_id` 的 `SkillContext`，仍然经 Skill → CommandGateway
写入，网关核验授权（确认策略指纹/急停代次/有效期）后只跳过确认环节，其余策略、
回读与审计全部保留。Agent 会话永远拿不到 `grant_id`。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver
from switchboard.errors import ScheduleError
from switchboard.gateway import CommandGateway
from switchboard.models import ReceiptStatus, SceneConfig, SkillResult, utcnow
from switchboard.policy.audit import AuditLog
from switchboard.scheduling.models import RunStatus, ScheduledTask, ScheduleRun
from switchboard.scheduling.store import ScheduleStore
from switchboard.settings import SchedulerSettings
from switchboard.skills.base import SkillContext
from switchboard.skills.registry import SkillRegistry
from switchboard.state.shadow import ShadowState
from switchboard.weather.service import WeatherService

logger = logging.getLogger(__name__)

#: 允许被定时调度的 Skill 白名单。不包含 list/read/cancel/update_history 等
#: 只读或管理类工具，也不允许任务创建任务。
SCHEDULABLE_SKILLS: frozenset[str] = frozenset(
    {
        "apply_weather_setpoint",
        "set_temperature",
        "set_switch",
        "set_level",
        "set_scene",
    }
)


class SchedulerRunner:
    def __init__(
        self,
        *,
        store: ScheduleStore,
        gateway: CommandGateway,
        shadow: ShadowState,
        registry: DeviceRegistry,
        resolver: DeviceResolver,
        skills: SkillRegistry,
        audit: AuditLog,
        settings: SchedulerSettings,
        scenes: SceneConfig | None = None,
        weather: WeatherService | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.gateway = gateway
        self.shadow = shadow
        self.registry = registry
        self.resolver = resolver
        self.skills = skills
        self.audit = audit
        self.settings = settings
        self.scenes = scenes or SceneConfig()
        self.weather = weather
        self._now = now or utcnow
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        """启动后台循环；已在运行时是空操作。"""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="switchboard-scheduler")

    async def stop(self) -> None:
        """停止后台循环并等待退出。"""
        task = self._task
        if task is None:
            return
        self._task = None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 调度循环不能因单次异常退出
                logger.exception("定时任务调度循环异常: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.settings.poll_interval_s
                )
            except TimeoutError:
                continue

    async def tick(self, now: datetime | None = None) -> list[ScheduleRun]:
        """处理一次到期任务（测试可直接调用）。返回本次实际执行/尝试的记录。"""
        moment = now or self._now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=utcnow().tzinfo)
        if self.gateway.halted:
            # 急停期间不启动任何任务；已有授权全部作废，复位后需要人工重新批准。
            self.store.require_reapproval_for_all(
                actor="scheduler", reason="急停触发，任务授权已失效", now=moment
            )
            return []
        claimed = self.store.claim_due_tasks(moment)
        runs: list[ScheduleRun] = []
        for task, run in claimed:
            finished = await self._execute(task, run, moment)
            runs.append(finished)
        return runs

    async def _execute(
        self, task: ScheduledTask, run: ScheduleRun, moment: datetime
    ) -> ScheduleRun:
        actor = f"scheduler:{task.id}"
        self.audit.record_event(
            "schedule_fired",
            actor=actor,
            detail=f"执行定时任务「{task.name}」：{task.action_skill}",
            data={
                "task_id": task.id,
                "run_id": run.id,
                "skill": task.action_skill,
                "scheduled_for": run.scheduled_for.isoformat(),
            },
        )
        status: RunStatus
        detail: str
        result_payload: dict[str, Any] = {}
        try:
            if task.action_skill not in SCHEDULABLE_SKILLS:
                raise ScheduleError(f"Skill {task.action_skill!r} 不允许被定时调度")
            skill = self.skills.get(task.action_skill)
            args = skill.args_model.model_validate(task.action_args)
            ctx = SkillContext(
                gateway=self.gateway,
                shadow=self.shadow,
                registry=self.registry,
                resolver=self.resolver,
                scenes=self.scenes,
                session_id=task.id,
                weather=self.weather,
                schedules=self.store,
                skill_registry=self.skills,
                actor=actor,
                grant_id=task.id,
            )
            outcome: SkillResult = await skill.run(args, ctx)
            statuses = [receipt.status for receipt in outcome.receipts]
            result_payload = {
                "ok": outcome.ok,
                "summary": outcome.summary,
                "data": outcome.data,
                "receipt_statuses": [item.value for item in statuses],
            }
            if any(item is ReceiptStatus.CONFIRM_PENDING for item in statuses):
                status = RunStatus.NEEDS_REAPPROVAL
                detail = (
                    f"任务授权已失效或确认策略已变化，需重新批准：{outcome.summary}"
                )[:2000]
            elif outcome.ok:
                status = RunStatus.SUCCEEDED
                detail = outcome.summary[:2000]
            else:
                status = RunStatus.FAILED
                detail = outcome.summary[:2000]
        except asyncio.CancelledError:
            raise
        except (ScheduleError, ValidationError) as exc:
            status = RunStatus.FAILED
            detail = f"任务动作参数无效：{exc}"[:2000]
        except Exception as exc:  # noqa: BLE001 - 单次任务失败不能拖垮调度循环
            status = RunStatus.FAILED
            detail = f"执行异常：{type(exc).__name__}: {exc}"[:2000]
            logger.exception("定时任务 %s 执行异常", task.id)

        await asyncio.to_thread(
            self.store.finish_run,
            run.id,
            task.id,
            status=status,
            detail=detail,
            result=result_payload,
            now=moment,
        )
        event = {
            RunStatus.SUCCEEDED: "schedule_succeeded",
            RunStatus.FAILED: "schedule_failed",
            RunStatus.NEEDS_REAPPROVAL: "schedule_needs_reapproval",
            RunStatus.SKIPPED: "schedule_skipped",
        }.get(status, "schedule_finished")
        self.audit.record_event(
            event,
            actor=actor,
            detail=detail,
            data={
                "task_id": task.id,
                "run_id": run.id,
                "status": status.value,
                "scheduled_for": run.scheduled_for.isoformat(),
            },
        )
        return run.model_copy(
            update={"status": status, "detail": detail, "finished_at": moment}
        )
