"""定时任务领域模型。"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ScheduleKind(StrEnum):
    ONCE = "once"
    CRON = "cron"


class ApprovalStatus(StrEnum):
    PENDING = "pending_approval"
    APPROVED = "approved"
    NEEDS_REAPPROVAL = "needs_reapproval"
    REVOKED = "revoked"
    EXPIRED = "expired"


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    MISSED = "missed"
    NEEDS_REAPPROVAL = "needs_reapproval"


class ScheduledTask(BaseModel):
    """一条已保存的定时任务。

    任务创建后处于 `pending_approval`，Agent 不能自行批准。人工批准后记录当时
    的确认策略指纹与急停代次；任一项在运行时变化，授权立即失效。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    action_skill: str
    action_args: dict[str, Any] = Field(default_factory=dict)
    schedule_kind: ScheduleKind
    cron: str | None = None
    run_at: datetime | None = None
    timezone: str = "Asia/Shanghai"
    enabled: bool = True
    catch_up_grace_s: int = Field(default=1800, ge=0)
    expires_at: datetime | None = None

    created_by: str
    created_at: datetime
    updated_at: datetime

    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    last_status: str = ""
    last_detail: str = ""

    approval_status: ApprovalStatus = ApprovalStatus.PENDING
    approval_policy_hash: str = ""
    approval_estop_generation: int = 0
    approved_by: str = ""
    approved_at: datetime | None = None
    approval_expires_at: datetime | None = None
    approval_revoked_at: datetime | None = None
    approval_reason: str = ""
    running_since: datetime | None = None
    running_owner: str | None = None


class ScheduleRun(BaseModel):
    """一次计划时刻的执行记录。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    task_id: str
    scheduled_for: datetime
    started_at: datetime
    finished_at: datetime | None = None
    status: RunStatus = RunStatus.RUNNING
    detail: str = ""
    result: dict[str, Any] = Field(default_factory=dict)


class ScheduleView(BaseModel):
    """给 Agent / HTTP 列表看的安全视图（不向模型泄露服务端授权细节）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    action_skill: str
    action_args: dict[str, Any]
    schedule_kind: ScheduleKind
    cron: str | None
    run_at: datetime | None
    timezone: str
    enabled: bool
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_status: str
    last_detail: str
    approval_status: ApprovalStatus
    expires_at: datetime | None
    approval_expires_at: datetime | None
    approved_at: datetime | None
    approved_by: str
    created_at: datetime

    @classmethod
    def from_task(cls, task: ScheduledTask) -> ScheduleView:
        return cls(
            id=task.id,
            name=task.name,
            action_skill=task.action_skill,
            action_args=dict(task.action_args),
            schedule_kind=task.schedule_kind,
            cron=task.cron,
            run_at=task.run_at,
            timezone=task.timezone,
            enabled=task.enabled,
            next_run_at=task.next_run_at,
            last_run_at=task.last_run_at,
            last_status=task.last_status,
            last_detail=task.last_detail,
            approval_status=task.approval_status,
            expires_at=task.expires_at,
            approval_expires_at=task.approval_expires_at,
            approved_at=task.approved_at,
            approved_by=task.approved_by,
            created_at=task.created_at,
        )
