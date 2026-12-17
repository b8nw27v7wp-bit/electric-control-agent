"""定时任务 SQLite 存储。

所有写操作在短事务内完成；跨进程/重启不重复执行靠 `claim_due_tasks` 里的
`BEGIN IMMEDIATE` + `running_since` 占位保证。服务端没有常驻连接，适合 CLI 与
Web 同时读写同一个数据库文件。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import sqlite3
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from switchboard.errors import ScheduleError
from switchboard.models import WriteGrant, new_id, utcnow
from switchboard.scheduling.cron import CronExpression, parse_cron
from switchboard.scheduling.models import (
    ApprovalStatus,
    RunStatus,
    ScheduledTask,
    ScheduleKind,
    ScheduleRun,
)

logger = logging.getLogger(__name__)

#: `running_since` 超过该时长仍未收尾，视为进程异常退出遗留，允许下一次 tick 回收。
_STALE_RUNNING_S = 3600.0

#: `schedule_runs` 默认每个任务保留的最近已完成运行条数（不含仍 running 的记录）。
DEFAULT_RUNS_KEEP_PER_TASK = 500

#: `schedule_runs` 默认保留天数：更早的已完成运行会被清理。
DEFAULT_RUNS_RETENTION_DAYS = 180

#: 周期清理 `schedule_runs` 的最小间隔（按传入 tick 时刻计算）。
_RUNS_PRUNE_INTERVAL_S = 3600.0

#: 其他调度器实例的心跳超过该时长且进程不可确认存活，才允许回收它占用的 running。
_OWNER_STALE_S = 300.0

#: 急停钩子写入调度库的超时上限。急停路径不能被普通数据库事务长时间阻塞；
#: 短超时失败时，共享急停代次仍会在授权核验处兜底作废旧批准。
_ESTOP_HOOK_TIMEOUT_S = 1.0
_ESTOP_HOOK_BUSY_TIMEOUT_MS = 500

#: 读写共享急停状态（`estop_state.db`）的连接超时。
_SHARED_ESTOP_TIMEOUT_S = 2.0

#: 调度库同目录下共享急停状态的默认文件名（与 config.py 装配约定一致）。
_SHARED_ESTOP_FILENAME = "estop_state.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    action_skill TEXT NOT NULL,
    action_args TEXT NOT NULL,
    schedule_kind TEXT NOT NULL,
    cron TEXT,
    run_at TEXT,
    timezone TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    catch_up_grace_s INTEGER NOT NULL,
    expires_at TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    next_run_at TEXT,
    last_run_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    last_detail TEXT NOT NULL DEFAULT '',
    approval_status TEXT NOT NULL,
    approval_policy_hash TEXT NOT NULL DEFAULT '',
    approval_estop_generation INTEGER NOT NULL DEFAULT 0,
    approved_by TEXT NOT NULL DEFAULT '',
    approved_at TEXT,
    approval_expires_at TEXT,
    approval_revoked_at TEXT,
    approval_reason TEXT NOT NULL DEFAULT '',
    running_since TEXT,
    running_owner TEXT
);
CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(enabled, approval_status, next_run_at);
CREATE TABLE IF NOT EXISTS schedule_runs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    scheduled_for TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_schedule_runs_task ON schedule_runs(task_id, started_at);
CREATE TABLE IF NOT EXISTS schedule_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO schedule_meta (key, value) VALUES ('estop_generation', '0');
CREATE TABLE IF NOT EXISTS schedule_owners (
    owner_id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    pid INTEGER NOT NULL,
    heartbeat_at TEXT NOT NULL
);
"""
_COLUMNS = (
    "id, name, action_skill, action_args, schedule_kind, cron, run_at, timezone, enabled, "
    "catch_up_grace_s, expires_at, created_by, created_at, updated_at, next_run_at, "
    "last_run_at, last_status, last_detail, approval_status, approval_policy_hash, "
    "approval_estop_generation, approved_by, approved_at, approval_expires_at, "
    "approval_revoked_at, approval_reason, running_since, running_owner"
)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ScheduleError(f"任务数据中的时间无法解析: {value!r}") from exc
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _moment(now: datetime | None = None) -> datetime:
    """把调用方传入的 now 统一成 aware UTC（naive 按 UTC 解释）。"""
    moment = now or utcnow()
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


@lru_cache(maxsize=64)
def _tz_cached(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def _parse_tz(name: str) -> ZoneInfo:
    try:
        return _tz_cached(name)
    except Exception as exc:  # noqa: BLE001 - 配置期错误统一归一化
        raise ScheduleError(f"未知时区 {name!r}") from exc


def _process_alive(pid: int) -> bool:
    """跨平台判断本机 PID 是否仍存活（仅用于多实例 running 归属判断）。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":  # pragma: no cover - Windows 分支
        import ctypes

        query_limited = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(query_limited, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def parse_when(
    when: str, timezone: str, now: datetime | None = None
) -> tuple[ScheduleKind, str | None, datetime | None, datetime]:
    """解析调度时间。

    `when` 可以是 5 字段 cron（分 时 日 月 周），也可以是带/不带时区的 ISO 8601
    单次时间（不带时区按任务时区解释）。返回
    `(kind, cron, run_at_utc, next_run_at_utc)`；错误抛 `ScheduleError`。
    """
    moment = _moment(now)
    tz = _parse_tz(timezone)
    text = when.strip()
    if not text:
        raise ScheduleError("when 不能为空：请给 5 字段 cron 或 ISO 8601 时间")
    fields = text.split()
    if len(fields) == 5 and not ("-" in fields[0] and "T" in text):
        where = text
        cron = parse_cron(where)
        next_run = cron.next_after(moment, tz)
        return ScheduleKind.CRON, cron.expression, None, next_run
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ScheduleError(
            f"无法解析调度时间 {when!r}：需要 5 字段 cron 或 ISO 8601 时间"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    run_at = parsed.astimezone(UTC)
    if run_at <= moment.astimezone(UTC):
        raise ScheduleError("单次任务的执行时间必须晚于当前时间")
    return ScheduleKind.ONCE, None, run_at, run_at


def next_cron_run(cron: str, timezone: str, after: datetime) -> datetime:
    """严格晚于 `after` 的下一次 cron 时刻（UTC）。"""
    return CronExpression(cron).next_after(after, _parse_tz(timezone))


class ScheduleStore:
    def __init__(
        self,
        path: str | Path,
        *,
        timezone: str = "Asia/Shanghai",
        approval_ttl_days: int = 30,
        default_catch_up_grace_s: int = 1800,
        estop_state_path: str | Path | None = None,
        runs_keep_per_task: int = DEFAULT_RUNS_KEEP_PER_TASK,
        runs_retention_days: int = DEFAULT_RUNS_RETENTION_DAYS,
    ) -> None:
        _parse_tz(timezone)
        self.path = Path(path)
        self.timezone = timezone
        self.approval_ttl_days = approval_ttl_days
        self.default_catch_up_grace_s = default_catch_up_grace_s
        #: `schedule_runs` 留存策略：每个任务保留最近 N 条已完成运行，并丢弃超过
        #: 保留天数的旧记录；仍 running 的行永远不会被清理。
        self.runs_keep_per_task = max(1, int(runs_keep_per_task))
        self.runs_retention_days = max(1, int(runs_retention_days))
        self._last_run_prune_at: datetime | None = None
        # 共享急停状态默认与调度库同目录；文件存在时，授权核验会同时核对共享
        # 急停代次，避免钩子写入失败时旧授权在急停复位后复活。
        self._estop_state_path = (
            Path(estop_state_path)
            if estop_state_path is not None
            else self.path.parent / _SHARED_ESTOP_FILENAME
        )
        self._owner_host = socket.gethostname()
        self._owner_pid = os.getpid()
        self.owner_id = f"{self._owner_host}:{self._owner_pid}:{uuid.uuid4().hex[:8]}"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(schedules)")
            }
            if "running_owner" not in columns:
                conn.execute("ALTER TABLE schedules ADD COLUMN running_owner TEXT")
        self.heartbeat()

    def heartbeat(self, now: datetime | None = None) -> None:
        """登记/刷新本调度实例心跳，供其他实例判断 running 归属是否仍存活。"""
        moment = _moment(now)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO schedule_owners (owner_id, host, pid, heartbeat_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(owner_id) DO UPDATE SET heartbeat_at = excluded.heartbeat_at",
                (self.owner_id, self._owner_host, self._owner_pid, _iso(moment)),
            )

    @staticmethod
    def _owner_alive(
        conn: sqlite3.Connection, owner_id: str | None, moment: datetime, host: str
    ) -> bool:
        if not owner_id:
            return False
        row = conn.execute(
            "SELECT host, pid, heartbeat_at FROM schedule_owners WHERE owner_id = ?",
            (owner_id,),
        ).fetchone()
        if row is None:
            return False
        try:
            hb = _dt(row["heartbeat_at"])
        except ScheduleError:
            return False
        if hb is None:
            return False
        if (moment - hb).total_seconds() > _OWNER_STALE_S:
            return False
        if row["host"] == host:
            return _process_alive(int(row["pid"]))
        return True

    @contextlib.contextmanager
    def _connect(
        self, *, timeout_s: float = 10.0, busy_timeout_ms: int = 5000
    ) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=timeout_s)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # -- 共享急停代次 ------------------------------------------------------ #

    def _read_shared_estop(self) -> tuple[bool, int] | None:
        """读取共享急停状态 `(halted, generation)`。

        共享文件不存在时返回 None（未启用跨进程急停状态，退回调度库自带代次）。
        文件存在但读取失败时异常向上抛出，由调用方按 fail-closed 处理。
        """
        path = self._estop_state_path
        if not path.exists():
            return None
        conn = sqlite3.connect(path, timeout=_SHARED_ESTOP_TIMEOUT_S)
        try:
            conn.execute("PRAGMA busy_timeout = 2000")
            row = conn.execute(
                "SELECT halted, generation FROM shared_estop_state WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return False, 0
        return bool(row[0]), int(row[1] or 0)

    def _sync_shared_estop_generation(
        self, *, observed: int, target: int
    ) -> tuple[bool, int]:
        """在共享急停库事务里复核并推进代次，返回 `(halted, generation)`。

        只增不减：若调度库代次高于共享代次（例如之前共享闩锁写失败但钩子成功），
        把共享代次推进到同一值，使两边对"当前代次"达成一致；若期间发生了新的
        急停（代次变化或已闩锁），抛 `ScheduleError` 让调用方重新批准。
        """
        path = self._estop_state_path
        conn = sqlite3.connect(path, timeout=_SHARED_ESTOP_TIMEOUT_S, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 2000")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT halted, generation FROM shared_estop_state WHERE id = 1"
            ).fetchone()
            if row is None:
                raise ScheduleError("共享急停状态缺少主记录，拒绝批准定时任务")
            halted = bool(row[0])
            current = int(row[1] or 0)
            if halted:
                raise ScheduleError("急停闩锁生效中，不能批准定时任务")
            if current != observed:
                raise ScheduleError("急停状态已变化，请重新批准定时任务")
            new_generation = max(current, target)
            if new_generation != current:
                conn.execute(
                    "UPDATE shared_estop_state SET generation = ? WHERE id = 1",
                    (new_generation,),
                )
            conn.execute("COMMIT")
            return False, new_generation
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise ScheduleError(f"无法更新共享急停状态，拒绝批准定时任务: {exc}") from exc
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _approval_estop_token(self, conn: sqlite3.Connection) -> int:
        """批准时冻结的急停代次：共享急停存在时同时同步两边代次。"""
        schedule_generation = self._estop_generation(conn)
        try:
            shared = self._read_shared_estop()
        except sqlite3.Error as exc:
            raise ScheduleError(f"无法读取共享急停状态，拒绝批准定时任务: {exc}") from exc
        if shared is None:
            return schedule_generation
        halted, shared_generation = shared
        if halted:
            raise ScheduleError("急停闩锁生效中，不能批准定时任务")
        target = max(schedule_generation, shared_generation)
        try:
            _, synced = self._sync_shared_estop_generation(
                observed=shared_generation, target=target
            )
        except sqlite3.Error as exc:  # pragma: no cover - 已在 helper 内归一化
            raise ScheduleError(f"无法同步共享急停代次，拒绝批准定时任务: {exc}") from exc
        if synced > schedule_generation:
            conn.execute(
                "UPDATE schedule_meta SET value = ? WHERE key = 'estop_generation'",
                (str(synced),),
            )
        return synced

    @staticmethod
    def _task_from_row(row: sqlite3.Row) -> ScheduledTask:
        return ScheduledTask(
            id=row["id"],
            name=row["name"],
            action_skill=row["action_skill"],
            action_args=json.loads(row["action_args"]),
            schedule_kind=ScheduleKind(row["schedule_kind"]),
            cron=row["cron"],
            run_at=_dt(row["run_at"]),
            timezone=row["timezone"],
            enabled=bool(row["enabled"]),
            catch_up_grace_s=int(row["catch_up_grace_s"]),
            expires_at=_dt(row["expires_at"]),
            created_by=row["created_by"],
            created_at=_dt(row["created_at"]) or utcnow(),
            updated_at=_dt(row["updated_at"]) or utcnow(),
            next_run_at=_dt(row["next_run_at"]),
            last_run_at=_dt(row["last_run_at"]),
            last_status=row["last_status"],
            last_detail=row["last_detail"],
            approval_status=ApprovalStatus(row["approval_status"]),
            approval_policy_hash=row["approval_policy_hash"],
            approval_estop_generation=int(row["approval_estop_generation"]),
            approved_by=row["approved_by"],
            approved_at=_dt(row["approved_at"]),
            approval_expires_at=_dt(row["approval_expires_at"]),
            approval_revoked_at=_dt(row["approval_revoked_at"]),
            approval_reason=row["approval_reason"],
            running_since=_dt(row["running_since"]),
            running_owner=row["running_owner"],
        )

    @staticmethod
    def _run_from_row(row: sqlite3.Row) -> ScheduleRun:
        return ScheduleRun(
            id=row["id"],
            task_id=row["task_id"],
            scheduled_for=_dt(row["scheduled_for"]) or utcnow(),
            started_at=_dt(row["started_at"]) or utcnow(),
            finished_at=_dt(row["finished_at"]),
            status=RunStatus(row["status"]),
            detail=row["detail"],
            result=json.loads(row["result"] or "{}"),
        )

    def _get(self, conn: sqlite3.Connection, task_id: str) -> ScheduledTask | None:
        # _COLUMNS 是模块内常量列名，外部输入只通过 ? 占位符传值。
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM schedules WHERE id = ?",  # nosec
            (task_id,),
        ).fetchone()
        return self._task_from_row(row) if row is not None else None

    @staticmethod
    def _estop_generation(conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT value FROM schedule_meta WHERE key = 'estop_generation'"
        ).fetchone()
        try:
            return int(row["value"]) if row is not None else 0
        except (TypeError, ValueError):  # pragma: no cover - 数据库损坏时按 0 处理
            return 0

    def get_task(self, task_id: str) -> ScheduledTask | None:
        with self._connect() as conn:
            return self._get(conn, task_id)

    def list_tasks(self, *, include_disabled: bool = True, limit: int = 100) -> list[ScheduledTask]:
        """列出任务；`limit` 会被钳制到 0..500（负值不再被 SQLite 当成不限制）。"""
        limit = max(0, min(int(limit), 500))
        if limit == 0:
            return []
        sql = f"SELECT {_COLUMNS} FROM schedules"  # nosec
        params: list[Any] = []
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._task_from_row(row) for row in rows]

    def create_task(
        self,
        *,
        name: str,
        action_skill: str,
        action_args: dict[str, Any],
        when: str,
        timezone: str,
        created_by: str,
        catch_up_grace_s: int = 1800,
        expires_at: datetime | None = None,
        now: datetime | None = None,
    ) -> ScheduledTask:
        moment = _moment(now)
        if catch_up_grace_s < 0:
            raise ScheduleError("catch_up_grace_s 不能为负")
        kind, cron, run_at, next_run = parse_when(when, timezone, now=moment)
        if expires_at is not None:
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at <= moment:
                raise ScheduleError("任务到期时间必须晚于当前时间")
            if next_run > expires_at:
                raise ScheduleError("任务首次执行时间晚于到期时间，永远不会执行")
        task = ScheduledTask(
            id=new_id("sch"),
            name=name,
            action_skill=action_skill,
            action_args=dict(action_args),
            schedule_kind=kind,
            cron=cron,
            run_at=run_at,
            timezone=timezone,
            enabled=True,
            catch_up_grace_s=catch_up_grace_s,
            expires_at=expires_at,
            created_by=created_by,
            created_at=moment,
            updated_at=moment,
            next_run_at=next_run,
            approval_status=ApprovalStatus.PENDING,
        )
        values = (
            task.id,
            task.name,
            task.action_skill,
            json.dumps(task.action_args, ensure_ascii=False, separators=(",", ":")),
            task.schedule_kind.value,
            task.cron,
            _iso(task.run_at),
            task.timezone,
            int(task.enabled),
            task.catch_up_grace_s,
            _iso(task.expires_at),
            task.created_by,
            _iso(task.created_at),
            _iso(task.updated_at),
            _iso(task.next_run_at),
            _iso(task.last_run_at),
            task.last_status,
            task.last_detail,
            task.approval_status.value,
            task.approval_policy_hash,
            task.approval_estop_generation,
            task.approved_by,
            _iso(task.approved_at),
            _iso(task.approval_expires_at),
            _iso(task.approval_revoked_at),
            task.approval_reason,
            _iso(task.running_since),
            task.running_owner,
        )
        placeholders = ", ".join("?" for _ in range(len(values)))
        with self._connect() as conn:
            # 列名与占位符均为模块内常量，值走参数绑定。
            conn.execute(
                f"INSERT INTO schedules ({_COLUMNS}) VALUES ({placeholders})",  # nosec
                values,
            )
        return task

    def approve_task(
        self,
        task_id: str,
        *,
        approved_by: str,
        policy_confirm_hash: str,
        approval_expires_at: datetime,
        now: datetime | None = None,
        expected_estop_generation: int | None = None,
    ) -> ScheduledTask:
        """批准任务并签发无人值守授权。

        确认策略指纹与**存储中的**急停代次在批准时冻结（不依赖调用方进程的
        内存状态，跨进程 CLI/HTTP 批准一致）；任务到期时间与授权到期时间取更早者。
        共享急停状态（`estop_state.db`）存在时，同时在事务内复核急停闩锁并核对
        共享代次，避免"批准与急停并发"产生可在复位后执行的授权。
        任务不存在/已取消/已过期/下一执行时刻已过期/急停闩锁生效或状态不可读时
        抛 `ScheduleError`。

        `expected_estop_generation` 可由调用方传入其检查前观察到的代次；
        事务内当前代次与之不一致时拒绝批准。

        只有用户取消（`revoked`）的任务不能重新批准；授权到期（`expired`）或
        需重新批准（`needs_reapproval`）的任务会重新启用并按当前时刻计算下次执行。
        任务自身已到期时抛错，且「标记为 expired/停用」的更新会先提交再抛。
        """
        moment = _moment(now)
        if approval_expires_at.tzinfo is None:
            approval_expires_at = approval_expires_at.replace(tzinfo=UTC)
        expired_task_error: str | None = None
        updated: ScheduledTask | None = None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = self._get(conn, task_id)
            if task is None:
                raise ScheduleError(f"没有找到定时任务 {task_id!r}")
            if task.approval_status is ApprovalStatus.REVOKED:
                raise ScheduleError("任务已取消，不能批准")
            if not task.name:  # pragma: no cover - 仅兜底
                raise ScheduleError("任务名称不能为空")
            if task.expires_at is not None and task.expires_at <= moment:
                conn.execute(
                    "UPDATE schedules SET approval_status = ?, enabled = 0, next_run_at = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (ApprovalStatus.EXPIRED.value, _iso(moment), task_id),
                )
                # 不能在 with 块内 raise：_connect 会回滚上面的过期标记。
                expired_task_error = "任务已过期，请重新创建"
            else:
                if task.schedule_kind is ScheduleKind.ONCE:
                    if task.run_at is None or task.run_at <= moment:
                        raise ScheduleError("单次任务的执行时间已过，请重新创建")
                    next_run = task.run_at
                else:
                    if not task.cron:
                        raise ScheduleError("周期任务缺少 cron 表达式")
                    next_run = next_cron_run(task.cron, task.timezone, moment)
                    if task.expires_at is not None and next_run > task.expires_at:
                        raise ScheduleError(
                            "任务到期前已没有可执行时刻，请延长到期时间或修改计划"
                        )
                expires = approval_expires_at
                if task.expires_at is not None and task.expires_at < expires:
                    expires = task.expires_at
                if expires <= moment:
                    raise ScheduleError("授权到期时间必须晚于当前时间")
                generation = self._approval_estop_token(conn)
                if (
                    expected_estop_generation is not None
                    and generation != expected_estop_generation
                ):
                    raise ScheduleError("急停状态已变化，请重新批准定时任务")
                conn.execute(
                    "UPDATE schedules SET enabled = 1, approval_status = ?, "
                    "approval_policy_hash = ?, approval_estop_generation = ?, "
                    "approved_by = ?, approved_at = ?, approval_expires_at = ?, "
                    "approval_revoked_at = NULL, approval_reason = '', "
                    "next_run_at = ?, updated_at = ? WHERE id = ?",
                    (
                        ApprovalStatus.APPROVED.value,
                        policy_confirm_hash,
                        generation,
                        approved_by,
                        _iso(moment),
                        _iso(expires),
                        _iso(next_run),
                        _iso(moment),
                        task_id,
                    ),
                )
                updated = self._get(conn, task_id)
        if expired_task_error is not None:
            raise ScheduleError(expired_task_error)
        if updated is None:  # pragma: no cover - 事务内刚更新过的行应可读回
            raise ScheduleError(f"没有找到定时任务 {task_id!r}")
        return updated

    def cancel_task(
        self, task_id: str, *, actor: str, now: datetime | None = None
    ) -> ScheduledTask | None:
        moment = _moment(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = self._get(conn, task_id)
            if task is None:
                return None
            conn.execute(
                "UPDATE schedules SET enabled = 0, approval_status = ?, "
                "approval_revoked_at = ?, approval_reason = ?, next_run_at = NULL, "
                "updated_at = ? WHERE id = ?",
                (
                    ApprovalStatus.REVOKED.value,
                    _iso(moment),
                    f"已由 {actor} 取消",
                    _iso(moment),
                    task_id,
                ),
            )
            return self._get(conn, task_id)

    def require_reapproval_for_all(
        self, *, actor: str, reason: str, now: datetime | None = None
    ) -> int:
        """把所有已批准任务标成待重新批准（不推进急停代次）。"""
        moment = _moment(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE schedules SET approval_status = ?, approval_revoked_at = ?, "
                "approval_reason = ?, updated_at = ? WHERE approval_status = ?",
                (
                    ApprovalStatus.NEEDS_REAPPROVAL.value,
                    _iso(moment),
                    f"{reason}（{actor}）",
                    _iso(moment),
                    ApprovalStatus.APPROVED.value,
                ),
            )
            return int(cursor.rowcount or 0)

    def register_estop(
        self, *, actor: str, reason: str, now: datetime | None = None
    ) -> tuple[int, int]:
        """登记一次急停（跨进程共享）：推进急停代次并作废所有已批准任务。

        返回 `(新急停代次, 被作废的已批准任务数)`。任何进程批准任务时都会读取
        存储里的当前代次，因此 CLI 在急停复位后重新批准的任务不会被 serve 进程的
        旧内存代次误判失效。
        """
        moment = _moment(now)
        # 急停关键路径：超时收紧，数据库长时间被占用时放弃等待交给共享代次兜底。
        with self._connect(
            timeout_s=_ESTOP_HOOK_TIMEOUT_S,
            busy_timeout_ms=_ESTOP_HOOK_BUSY_TIMEOUT_MS,
        ) as conn:
            conn.execute("BEGIN IMMEDIATE")
            generation = self._estop_generation(conn) + 1
            conn.execute(
                "UPDATE schedule_meta SET value = ? WHERE key = 'estop_generation'",
                (str(generation),),
            )
            cursor = conn.execute(
                "UPDATE schedules SET approval_status = ?, approval_revoked_at = ?, "
                "approval_reason = ?, updated_at = ? WHERE approval_status = ?",
                (
                    ApprovalStatus.NEEDS_REAPPROVAL.value,
                    _iso(moment),
                    f"{reason}（{actor}）",
                    _iso(moment),
                    ApprovalStatus.APPROVED.value,
                ),
            )
            return generation, int(cursor.rowcount or 0)

    def mark_needs_reapproval(
        self, task_id: str, *, reason: str, now: datetime | None = None
    ) -> None:
        moment = _moment(now)
        with self._connect() as conn:
            conn.execute(
                "UPDATE schedules SET approval_status = ?, approval_revoked_at = ?, "
                "approval_reason = ?, updated_at = ? WHERE id = ? AND approval_status = ?",
                (
                    ApprovalStatus.NEEDS_REAPPROVAL.value,
                    _iso(moment),
                    reason[:500],
                    _iso(moment),
                    task_id,
                    ApprovalStatus.APPROVED.value,
                ),
            )

    def recover_interrupted_runs(self, *, now: datetime | None = None) -> int:
        """服务启动时调用：把本进程/已停止实例中断遗留的 `running` 标失败并释放占位。

        其他仍存活调度实例（本机 PID 存活且心跳新鲜）持有的 running 不会被抢走。
        不重放已开始的写入：设备可能已经收到命令，盲目重试会重复动作。
        """
        moment = _moment(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id, running_owner FROM schedules WHERE running_since IS NOT NULL"
            ).fetchall()
            eligible: list[str] = []
            for row in rows:
                owner = row["running_owner"]
                if owner in (None, "", self.owner_id) or not self._owner_alive(
                    conn, owner, moment, self._owner_host
                ):
                    eligible.append(row["id"])
            for task_id in eligible:
                conn.execute(
                    "UPDATE schedule_runs SET status = ?, finished_at = ?, detail = ? "
                    "WHERE task_id = ? AND status = ?",
                    (
                        RunStatus.FAILED.value,
                        _iso(moment),
                        "服务在任务执行期间中断；不自动重放写入",
                        task_id,
                        RunStatus.RUNNING.value,
                    ),
                )
                conn.execute(
                    "UPDATE schedules SET running_since = NULL, running_owner = NULL, "
                    "last_status = ?, last_detail = ?, updated_at = ? WHERE id = ?",
                    (
                        RunStatus.FAILED.value,
                        "上次执行因服务中断未收尾；不自动重放写入",
                        _iso(moment),
                        task_id,
                    ),
                )
            return len(eligible)

    def get_write_grant(self, grant_id: str) -> WriteGrant | None:
        """供网关查询任务授权快照；未批准/已撤销/代次过期/无到期时间一律视为无授权。

        共享急停状态存在时，授权代次必须同时等于调度库代次与共享急停代次；
        共享状态不可读或处于急停闩锁期间一律返回 None（fail-closed）。
        """
        with self._connect() as conn:
            task = self._get(conn, grant_id)
            if task is None:
                return None
            if task.approval_status is not ApprovalStatus.APPROVED:
                return None
            if task.approval_revoked_at is not None or task.approval_expires_at is None:
                return None
            current_generation = self._estop_generation(conn)
            if task.approval_estop_generation != current_generation:
                return None
            try:
                shared = self._read_shared_estop()
            except sqlite3.Error:
                return None
            # 共享状态读取之后在同一连接内复核任务与代次：两步之间被撤销/急停
            # 钩子推进调度库代次时，不能返回读取前的旧授权。
            task = self._get(conn, grant_id)
            if task is None or task.approval_status is not ApprovalStatus.APPROVED:
                return None
            if task.approval_revoked_at is not None or task.approval_expires_at is None:
                return None
            current_generation = self._estop_generation(conn)
            if task.approval_estop_generation != current_generation:
                return None
        if shared is not None:
            halted, shared_generation = shared
            if halted or task.approval_estop_generation != shared_generation:
                return None
        expires = task.approval_expires_at
        if task.expires_at is not None and task.expires_at < expires:
            expires = task.expires_at
        return WriteGrant(
            grant_id=task.id,
            task_id=task.id,
            confirm_policy_hash=task.approval_policy_hash,
            estop_generation=task.approval_estop_generation,
            expires_at=expires,
            revoked=False,
        )

    def claim_due_tasks(
        self, now: datetime | None = None, *, limit: int = 20
    ) -> list[tuple[ScheduledTask, ScheduleRun]]:
        """占位并返回到点的已批准任务；错过的记 `missed`，不重复领取。"""
        moment = _moment(now)
        claimed: list[tuple[ScheduledTask, ScheduleRun]] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                shared = self._read_shared_estop()
            except sqlite3.Error as exc:
                # 急停状态不可读时 fail-closed：本轮不领取任何任务，也不改写批准状态。
                raise ScheduleError(f"读取共享急停状态失败，跳过领取: {exc}") from exc
            if shared is not None and shared[0]:
                # 急停闩锁生效期间不领取；授权作废由急停钩子/执行器负责。
                return []
            schedule_generation = self._estop_generation(conn)
            shared_generation = shared[1] if shared is not None else None
            # 同 _get：只有常量列名进入 SQL 文本。
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM schedules WHERE enabled = 1 AND approval_status = ? "  # nosec
                "AND next_run_at IS NOT NULL AND next_run_at <= ? "
                "ORDER BY next_run_at LIMIT ?",
                (ApprovalStatus.APPROVED.value, _iso(moment), limit),
            ).fetchall()
            for row in rows:
                try:
                    task = self._task_from_row(row)
                except Exception as exc:  # noqa: BLE001 - 单行损坏不能毒死整个领取事务
                    self._quarantine_corrupt_row(conn, row, moment, exc)
                    continue
                if task.approval_estop_generation != schedule_generation or (
                    shared_generation is not None
                    and task.approval_estop_generation != shared_generation
                ):
                    # 急停钩子写入失败或共享闩锁失败导致两边代次曾不一致：
                    # 批准时的代次已不等于当前急停代次，任务需人工重新批准。
                    self._mark_needs_reapproval_in_tx(
                        conn,
                        task.id,
                        moment=moment,
                        reason="急停后任务授权已失效，需重新批准",
                    )
                    continue
                scheduled_for = task.next_run_at
                if scheduled_for is None:
                    continue
                if task.running_since is not None:
                    elapsed = (moment - task.running_since).total_seconds()
                    owner = task.running_owner
                    other_owner_alive = (
                        owner not in (None, self.owner_id)
                        and self._owner_alive(conn, owner or "", moment, self._owner_host)
                    )
                    if elapsed < _STALE_RUNNING_S or other_owner_alive:
                        # 上一次仍在执行：本次计划时刻记为 skipped 并推进到下一次，
                        # 而不是让旧计划时刻一直挂起到上一次结束。
                        skip_next = self._compute_next_or_failure(task, moment)
                        if isinstance(skip_next, str):
                            self._fail_computation(
                                conn, task, scheduled_for, moment, skip_next
                            )
                            continue
                        skip_detail = "上一次执行尚未结束，跳过本次计划时刻"
                        self._insert_run(
                            conn,
                            task_id=task.id,
                            scheduled_for=scheduled_for,
                            started_at=moment,
                            finished_at=moment,
                            status=RunStatus.SKIPPED,
                            detail=skip_detail,
                            result={},
                        )
                        enabled = task.enabled and task.schedule_kind is ScheduleKind.CRON
                        conn.execute(
                            "UPDATE schedules SET next_run_at = ?, enabled = ?, "
                            "last_status = ?, last_detail = ?, updated_at = ? WHERE id = ?",
                            (
                                _iso(skip_next),
                                int(enabled),
                                RunStatus.SKIPPED.value,
                                skip_detail,
                                _iso(moment),
                                task.id,
                            ),
                        )
                        continue
                    conn.execute(
                        "UPDATE schedule_runs SET status = ?, finished_at = ?, detail = ? "
                        "WHERE task_id = ? AND status = ?",
                        (
                            RunStatus.FAILED.value,
                            _iso(moment),
                            "上次执行异常中断（超过最大运行时长），已标记失败",
                            task.id,
                            RunStatus.RUNNING.value,
                        ),
                    )
                    conn.execute(
                        "UPDATE schedules SET running_since = NULL, running_owner = NULL "
                        "WHERE id = ?",
                        (task.id,),
                    )
                approval_expired = (
                    task.approval_expires_at is None or task.approval_expires_at <= moment
                )
                task_expired = task.expires_at is not None and (
                    task.expires_at <= moment or scheduled_for > task.expires_at
                )
                if approval_expired or task_expired:
                    detail = (
                        "任务授权已到期，需重新批准"
                        if approval_expired and not task_expired
                        else "任务已到期"
                    )
                    conn.execute(
                        "UPDATE schedules SET enabled = 0, approval_status = ?, "
                        "next_run_at = NULL, last_status = ?, last_detail = ?, updated_at = ? "
                        "WHERE id = ?",
                        (
                            ApprovalStatus.EXPIRED.value,
                            RunStatus.MISSED.value,
                            detail,
                            _iso(moment),
                            task.id,
                        ),
                    )
                    continue
                grace = timedelta(seconds=task.catch_up_grace_s)
                next_run = self._compute_next_or_failure(task, moment)
                if isinstance(next_run, str):
                    # 坏 cron/时区不能毒死整个领取事务：只停用该任务并留痕。
                    self._fail_computation(conn, task, scheduled_for, moment, next_run)
                    continue
                if moment > scheduled_for + grace:
                    detail = (
                        f"错过计划时刻 {scheduled_for.isoformat()}（宽限 "
                        f"{task.catch_up_grace_s}s），本次不补跑"
                    )
                    self._insert_run(
                        conn,
                        task_id=task.id,
                        scheduled_for=scheduled_for,
                        started_at=moment,
                        finished_at=moment,
                        status=RunStatus.MISSED,
                        detail=detail,
                        result={},
                    )
                    enabled = task.enabled and task.schedule_kind is ScheduleKind.CRON
                    conn.execute(
                        "UPDATE schedules SET next_run_at = ?, enabled = ?, last_status = ?, "
                        "last_detail = ?, updated_at = ? WHERE id = ?",
                        (
                            _iso(next_run),
                            int(enabled),
                            RunStatus.MISSED.value,
                            detail,
                            _iso(moment),
                            task.id,
                        ),
                    )
                    continue
                enabled = task.enabled and task.schedule_kind is ScheduleKind.CRON
                run_id = new_id("run")
                self._insert_run(
                    conn,
                    run_id=run_id,
                    task_id=task.id,
                    scheduled_for=scheduled_for,
                    started_at=moment,
                    finished_at=None,
                    status=RunStatus.RUNNING,
                    detail="",
                    result={},
                )
                conn.execute(
                    "UPDATE schedules SET running_since = ?, running_owner = ?, "
                    "last_run_at = ?, last_status = ?, last_detail = '', next_run_at = ?, "
                    "enabled = ?, updated_at = ? WHERE id = ?",
                    (
                        _iso(moment),
                        self.owner_id,
                        _iso(moment),
                        RunStatus.RUNNING.value,
                        _iso(next_run),
                        int(enabled),
                        _iso(moment),
                        task.id,
                    ),
                )
                fresh = self._get(conn, task.id)
                run = ScheduleRun(
                    id=run_id,
                    task_id=task.id,
                    scheduled_for=scheduled_for,
                    started_at=moment,
                    status=RunStatus.RUNNING,
                )
                if fresh is not None:
                    claimed.append((fresh, run))
        self._maybe_prune_runs(moment)
        return claimed

    @staticmethod
    def _mark_needs_reapproval_in_tx(
        conn: sqlite3.Connection,
        task_id: str,
        *,
        moment: datetime,
        reason: str,
    ) -> None:
        conn.execute(
            "UPDATE schedules SET approval_status = ?, approval_revoked_at = ?, "
            "approval_reason = ?, updated_at = ? WHERE id = ? AND approval_status = ?",
            (
                ApprovalStatus.NEEDS_REAPPROVAL.value,
                _iso(moment),
                reason[:500],
                _iso(moment),
                task_id,
                ApprovalStatus.APPROVED.value,
            ),
        )

    @staticmethod
    def _quarantine_corrupt_row(
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        moment: datetime,
        exc: Exception,
    ) -> None:
        """损坏的任务行：停用该任务并记一条失败执行记录，其余到期任务继续处理。"""
        task_id = str(row["id"])
        detail = (
            f"任务数据损坏，已停用：{type(exc).__name__}: {exc}"[:2000]
        )
        try:
            scheduled_for = _dt(row["next_run_at"]) or moment
        except ScheduleError:
            scheduled_for = moment
        ScheduleStore._insert_run(
            conn,
            task_id=task_id,
            scheduled_for=scheduled_for,
            started_at=moment,
            finished_at=moment,
            status=RunStatus.FAILED,
            detail=detail,
            result={},
        )
        conn.execute(
            "UPDATE schedules SET enabled = 0, next_run_at = NULL, "
            "last_status = ?, last_detail = ?, updated_at = ? WHERE id = ?",
            (RunStatus.FAILED.value, detail, _iso(moment), task_id),
        )

    @staticmethod
    def _compute_next_or_failure(
        task: ScheduledTask, moment: datetime
    ) -> datetime | None | str:
        """计算任务的下一执行时刻；单次任务返回 None，cron 失败返回错误文本。

        失败文本是非空 `str`：调用方据此停用本任务，而不是让 `ScheduleError`
        穿出领取事务回滚其余到期任务。
        """
        if task.schedule_kind is not ScheduleKind.CRON:
            return None  # 单次任务领取后不再有下次
        if not task.cron:
            return "周期任务缺少 cron 表达式，无法计算下次执行时间"
        try:
            return next_cron_run(task.cron, task.timezone, moment)
        except ScheduleError as exc:
            return f"下次执行时间计算失败（{task.cron!r} / {task.timezone}）：{exc}；任务已停用"

    def _fail_computation(
        self,
        conn: sqlite3.Connection,
        task: ScheduledTask,
        scheduled_for: datetime,
        moment: datetime,
        detail: str,
    ) -> None:
        """坏 cron/时区导致无法计算下一次执行：留失败记录并停用该任务。"""
        self._insert_run(
            conn,
            task_id=task.id,
            scheduled_for=scheduled_for,
            started_at=moment,
            finished_at=moment,
            status=RunStatus.FAILED,
            detail=detail,
            result={},
        )
        conn.execute(
            "UPDATE schedules SET enabled = 0, next_run_at = NULL, "
            "last_status = ?, last_detail = ?, updated_at = ? WHERE id = ?",
            (RunStatus.FAILED.value, detail, _iso(moment), task.id),
        )

    @staticmethod
    def _insert_run(
        conn: sqlite3.Connection,
        *,
        task_id: str,
        scheduled_for: datetime,
        started_at: datetime,
        finished_at: datetime | None,
        status: RunStatus,
        detail: str,
        result: dict[str, Any],
        run_id: str | None = None,
    ) -> str:
        rid = run_id or new_id("run")
        conn.execute(
            "INSERT INTO schedule_runs "
            "(id, task_id, scheduled_for, started_at, finished_at, status, detail, result) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rid,
                task_id,
                _iso(scheduled_for),
                _iso(started_at),
                _iso(finished_at),
                status.value,
                detail,
                json.dumps(result, ensure_ascii=False, default=str),
            ),
        )
        return rid

    def finish_run(
        self,
        run_id: str,
        task_id: str,
        *,
        status: RunStatus,
        detail: str,
        result: dict[str, Any] | None = None,
        now: datetime | None = None,
        started_at: datetime | None = None,
    ) -> ScheduledTask | None:
        """结束一次运行并更新任务状态；`started_at` 非空时同时修正实际开始时刻。"""
        moment = _moment(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run_sets = ["status = ?", "finished_at = ?", "detail = ?", "result = ?"]
            run_params: list[Any] = [
                status.value,
                _iso(moment),
                detail[:2000],
                json.dumps(result or {}, ensure_ascii=False, default=str),
            ]
            if started_at is not None:
                run_sets.append("started_at = ?")
                run_params.append(_iso(_moment(started_at)))
            run_params.append(run_id)
            conn.execute(
                f"UPDATE schedule_runs SET {', '.join(run_sets)} WHERE id = ?",  # nosec
                run_params,
            )
            sets = [
                "running_since = NULL",
                "running_owner = NULL",
                "last_run_at = ?",
                "last_status = ?",
                "last_detail = ?",
                "updated_at = ?",
            ]
            params: list[Any] = [
                _iso(moment),
                status.value,
                detail[:2000],
                _iso(moment),
            ]
            params.append(task_id)
            # sets 只由本方法的固定列名片段组成，值全在 params 里。
            conn.execute(
                f"UPDATE schedules SET {', '.join(sets)} WHERE id = ?",  # nosec
                params,
            )
            if status is RunStatus.NEEDS_REAPPROVAL:
                # 只从 approved 迁移：已取消（revoked）/已过期（expired）的任务
                # 不能因在途运行收尾被改写成待重新批准而复活。
                self._mark_needs_reapproval_in_tx(
                    conn, task_id, moment=moment, reason=detail[:500]
                )
            return self._get(conn, task_id)

    def prune_runs(
        self,
        *,
        keep_per_task: int | None = None,
        retention_days: int | None = None,
        now: datetime | None = None,
    ) -> int:
        """清理过旧的 `schedule_runs`，返回删除条数。

        契约：
        - 每个任务保留最近 `keep_per_task` 条已完成运行（默认取实例配置）；
        - 早于 `retention_days` 天的已完成运行一律删除；
        - 仍为 `running` 的运行永远不删；
        - 清理在单个事务内完成；数据库错误向上抛出，调用方决定是否吞掉。
        """
        moment = _moment(now)
        keep = self.runs_keep_per_task if keep_per_task is None else keep_per_task
        days = self.runs_retention_days if retention_days is None else retention_days
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._prune_runs_in_tx(
                conn,
                moment=moment,
                keep_per_task=max(1, int(keep)),
                retention_days=max(1, int(days)),
            )

    def _maybe_prune_runs(self, moment: datetime) -> None:
        """周期节流清理运行历史；失败只记日志，不拖垮领取/调度。"""
        last = self._last_run_prune_at
        if last is not None and (moment - last).total_seconds() < _RUNS_PRUNE_INTERVAL_S:
            return
        self._last_run_prune_at = moment
        try:
            self.prune_runs(now=moment)
        except Exception as exc:  # noqa: BLE001 - 清理失败不能拖垮领取/调度
            logger.warning("清理定时任务运行记录失败：%s", exc)

    @staticmethod
    def _prune_runs_in_tx(
        conn: sqlite3.Connection,
        *,
        moment: datetime,
        keep_per_task: int,
        retention_days: int,
    ) -> int:
        cutoff = _iso(moment - timedelta(days=retention_days))
        cursor = conn.execute(
            "DELETE FROM schedule_runs WHERE status <> ? AND ("
            " started_at < ? OR id IN ("
            "  SELECT id FROM ("
            "   SELECT id, ROW_NUMBER() OVER ("
            "    PARTITION BY task_id ORDER BY started_at DESC, id DESC"
            "   ) AS rn FROM schedule_runs WHERE status <> ?"
            "  ) WHERE rn > ?"
            " )"
            ")",
            (
                RunStatus.RUNNING.value,
                cutoff,
                RunStatus.RUNNING.value,
                keep_per_task,
            ),
        )
        return max(0, int(cursor.rowcount or 0))

    def list_runs(self, task_id: str | None = None, *, limit: int = 50) -> list[ScheduleRun]:
        limit = max(1, min(limit, 200))
        with self._connect() as conn:
            if task_id is None:
                rows = conn.execute(
                    "SELECT * FROM schedule_runs ORDER BY started_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM schedule_runs WHERE task_id = ? "
                    "ORDER BY started_at DESC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
        return [self._run_from_row(row) for row in rows]
