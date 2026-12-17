"""跨进程共享的急停闩锁与代次。

`CommandGateway` 的急停状态不能只活在进程内存里：`switchboard stop` 是
独立进程，它置位的闩锁必须让正在运行的 `switchboard serve` 看到，反向亦然。
本模块提供两种实现：

- `InMemoryEstopState`：未注入共享存储时的默认值，语义与旧版单进程行为一致；
- `SqliteEstopState`：落在共享 SQLite 文件（默认复用调度库路径）中的持久状态，
  任何进程的 `latch()` / `reset()` 通过事务与 `BEGIN IMMEDIATE` 对所有进程可见。

状态包含三项：`halted` 闩锁、单调递增的 `generation`（急停代次，旧批次据此
中止）、以及 `estop_at`（最近一次急停的墙钟时刻，早于它签发的确认 token 作废）。
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

#: 急停关键路径：连接/忙等超时收紧（同步调用在事件循环或急停下发之前），
#: 数据库被占用时宁可快速失败交给本地闩锁兜底，也不能拖住硬件断开。
_SQLITE_TIMEOUT_S = 0.5
_SQLITE_BUSY_TIMEOUT_MS = 500


@dataclass(frozen=True)
class EstopSnapshot:
    """某一时刻的急停状态快照。"""

    halted: bool = False
    generation: int = 0
    estop_at: datetime | None = None


class EstopState(Protocol):
    """共享急停状态的最小契约（同步、低延迟；由 gateway 在关键路径调用）。"""

    def snapshot(self) -> EstopSnapshot: ...

    def latch(self, moment: datetime) -> EstopSnapshot: ...

    def reset(self) -> EstopSnapshot: ...


class InMemoryEstopState:
    """进程内状态。用于直接构造 `CommandGateway` 的单测与未装配共享存储的场景。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._halted = False
        self._generation = 0
        self._estop_at: datetime | None = None

    def snapshot(self) -> EstopSnapshot:
        with self._lock:
            return self._snapshot_locked()

    def latch(self, moment: datetime) -> EstopSnapshot:
        with self._lock:
            self._halted = True
            self._generation += 1
            self._estop_at = moment
            return self._snapshot_locked()

    def reset(self) -> EstopSnapshot:
        with self._lock:
            self._halted = False
            return self._snapshot_locked()

    def _snapshot_locked(self) -> EstopSnapshot:
        return EstopSnapshot(
            halted=self._halted,
            generation=self._generation,
            estop_at=self._estop_at,
        )


class SqliteEstopState:
    """基于 SQLite 文件的跨进程共享急停状态。

    同一个 db 路径上的所有进程（serve / CLI stop / CLI schedule approve）
    读取同一份闩锁、代次与急停时刻。每次操作独立连接、`BEGIN IMMEDIATE`
    写事务，避免并发急停时丢失代次递增。数据库不可用时异常向上抛出，
    由调用方决定如何降级（网关必须在闩锁本地置位的前提下继续急停下发）。
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._path, timeout=_SQLITE_TIMEOUT_S, isolation_level=None
        )
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'shared_estop_state'"
            ).fetchone()
            conn.execute(
                "CREATE TABLE IF NOT EXISTS shared_estop_state ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "halted INTEGER NOT NULL DEFAULT 0, "
                "generation INTEGER NOT NULL DEFAULT 0, "
                "estop_at REAL)"
            )
            if existing is not None and (
                conn.execute(
                    "SELECT 1 FROM shared_estop_state WHERE id = 1"
                ).fetchone()
                is None
            ):
                # 已存在的状态库丢了唯一状态行：不能重新插入一条"未急停、
                # 代次 0"的安全状态把事故掩盖过去（fail-closed）。
                raise sqlite3.DatabaseError(
                    "shared_estop_state 状态行缺失，急停状态不可信"
                )
            conn.execute(
                "INSERT OR IGNORE INTO shared_estop_state (id) VALUES (1)"
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def snapshot(self) -> EstopSnapshot:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT halted, generation, estop_at FROM shared_estop_state WHERE id = 1"
            ).fetchone()
        finally:
            conn.close()
        return _row_to_snapshot(row)

    def latch(self, moment: datetime) -> EstopSnapshot:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT halted, generation, estop_at FROM shared_estop_state WHERE id = 1"
            ).fetchone()
            current = _row_to_snapshot(row)
            generation = current.generation + 1
            estop_at = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
            conn.execute(
                "UPDATE shared_estop_state SET halted = 1, generation = ?, estop_at = ? "
                "WHERE id = 1",
                (generation, estop_at.timestamp()),
            )
            conn.execute("COMMIT")
            return EstopSnapshot(
                halted=True, generation=generation, estop_at=estop_at
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def reset(self) -> EstopSnapshot:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE shared_estop_state SET halted = 0 WHERE id = 1")
            row = conn.execute(
                "SELECT halted, generation, estop_at FROM shared_estop_state WHERE id = 1"
            ).fetchone()
            conn.execute("COMMIT")
            return _row_to_snapshot(row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def _row_to_snapshot(row: tuple[Any, ...] | None) -> EstopSnapshot:
    if row is None:
        # 状态行缺失（被清理/文件损坏/换成了空库）绝不能按「未急停」放行：
        # 抛错让网关的 fail-closed 包装把状态当作已闩锁处理。
        raise sqlite3.DatabaseError("shared_estop_state 状态行缺失，急停状态不可信")
    halted = bool(row[0])
    generation = int(row[1]) if row[1] is not None else 0
    raw_at = row[2]
    estop_at = (
        datetime.fromtimestamp(float(raw_at), tz=UTC)
        if raw_at is not None
        else None
    )
    return EstopSnapshot(halted=halted, generation=generation, estop_at=estop_at)
