"""审计日志。

每一条命令——放行还是拒绝——都留一条记录。
「谁在什么时候试图做什么、被哪条规则拦下来了、回读是什么」必须可查。

两段式设计：
- `MemorySink` 保留最近 N 条，供 CLI/Web 即时查询，进程退出即消失。
- `JsonlSink` append-only 落盘，后台协程写，避免在事件循环里做阻塞 IO。

落盘失败不阻塞硬件路径：`record()` 返回 False 时回执标 `audit_ok=False`，
`AuditLog.degraded` 供 Web 告警条读取。已经发生的写入不会因为审计失败而回滚。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from switchboard.models import (
    CommandReceipt,
    DeviceCommand,
    PointValue,
    ReceiptStatus,
    finite_or_none,
    new_id,
    utcnow,
)

logger = logging.getLogger(__name__)


def _finite_json(value: Any) -> Any:
    """递归把非有限浮点（NaN/Inf）换成 None，保证 JSONL 语法合法。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _finite_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_json(item) for item in value]
    return value

#: 队列满了就标记降级，而不是无限占内存。
_QUEUE_MAX = 10_000
#: stop() 等待写盘排空的上限（秒）。
_STOP_TIMEOUT_S = 5.0
#: 写盘失败后的重试退避上限（秒）。磁盘/权限恢复后自动补写。
_RETRY_MAX_S = 10.0


class AuditRecord(BaseModel):
    """一条审计记录。字段与服务端事件溯源对齐，便于后续入库。

    两类记录共用同一模型，靠 `kind` 区分：

    - `kind="command"`：一次写操作/判定，字段与 `CommandReceipt` 对应；
    - `kind="event"`：系统事件（如 `policy_reload`），`status=event`，
      `device`/`point` 为空，结构化信息放在 `event_data`。

    旧 JSONL 没有 `kind`/`event`/`event_data`，按默认值解析为 command 记录；
    新增字段只增不改，读取端必须保持向后兼容。
    """

    ts: datetime = Field(default_factory=utcnow)
    kind: Literal["command", "event"] = Field(
        default="command", description="command | event"
    )
    command_id: str
    actor: str
    device: str = ""
    point: str = ""
    requested: PointValue | None = None
    prev: PointValue | None = None
    final: PointValue | None = None
    verified: bool | None = None
    status: ReceiptStatus
    verdict: str | None = None
    rule_id: str | None = None
    reason: str = Field(default="", description="命令自带的操作理由（人写的）")
    decision_reason: str = Field(
        default="", description="策略判定的理由：哪条规则、为什么拒绝/要求确认"
    )
    detail: str = Field(
        default="", description="回执细节：写入失败、回读不一致、超时等具体原因"
    )
    emergency: bool = False
    transport: str = ""
    warning: str = Field(default="", description="非致命告警，如非独占设备上的回读不一致")
    event: str = Field(default="", description="系统事件名，如 policy_reload")
    event_data: dict[str, Any] = Field(
        default_factory=dict, description="系统事件的结构化数据"
    )

    def to_jsonl(self) -> str:
        payload = _finite_json(self.model_dump(mode="json"))
        # allow_nan=False：任何漏网的非有限值都必须在这里失败，
        # 绝不能写出带 NaN/Infinity 字面量的非法 JSON。
        text = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        # U+2028/U+2029/U+0085 在 JSON 字符串里合法，但会被很多按
        # "行" 处理的工具（包括 Python 的 splitlines）当成换行符，把一条
        # 记录劈成两段。转成等价的 \uXXXX 转义，物理行始终只有一个。
        return (
            text.replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
            .replace("\u0085", "\\u0085")
        )

    @classmethod
    def from_jsonl(cls, line: str) -> AuditRecord:
        """解析一行 JSONL。坏行抛 `ValueError`（含 pydantic 的 `ValidationError`）。"""
        return cls.model_validate_json(line)


def read_jsonl(path: str | Path) -> tuple[list[AuditRecord], list[str]]:
    """读取审计 JSONL 文件，返回 `(records, problems)`。

    契约：
    - 文件不存在或不可读时抛 `OSError`（`FileNotFoundError` 是子类）。
    - 空行跳过；坏行不中断读取，只把「第 N 行: 原因」放进 `problems`，
      这样现场拿到被截断的文件也能读出现有记录。
    - 没有时区的时间戳按 UTC 解释，避免与 `--since` 比较时抛 `TypeError`。
    """
    records: list[AuditRecord] = []
    problems: list[str] = []
    # 按字节读入再逐行容错解码：断电/崩溃可能把文件截断在多字节 UTF-8
    # 中间，`read_text` 会抛 UnicodeDecodeError，让最需要审计的事故现场
    # 一条记录都看不到。
    data = Path(path).read_bytes()
    text = data.decode("utf-8-sig", errors="replace")
    # 只按写盘时使用的 `\n` 分行：`splitlines()` 还会在 U+2028/U+2029/
    # U+0085 等 Unicode 行分隔符处切开，旧文件里这些字符在 JSON 字符串
    # 里是合法的，按 splitlines 会把一条记录拆成两条坏行并丢掉。
    for lineno, line in enumerate(text.split("\n"), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = AuditRecord.from_jsonl(stripped)
        except ValueError as exc:
            problems.append(f"第 {lineno} 行: {exc}")
            continue
        if record.ts.tzinfo is None:
            record = record.model_copy(update={"ts": record.ts.replace(tzinfo=UTC)})
        records.append(record)
    return records, problems


def _mtime(path: Path) -> int:
    """纳秒级修改时间。秒级的 `st_mtime` 在连续轮转时会打平，导致分片顺序错乱。"""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def audit_files(path: str | Path) -> list[Path]:
    """审计活动文件与全部轮转分片（旧 → 新）。

    轮转有两种落点：
    - rename 成功：活动文件继续收新记录，旧记录在分片里；
    - Windows 上活动文件被其它进程占用、rename 失败：新记录直接写进分片，
      活动文件停在旧内容。

    读取端必须把两种布局都算进去，否则上一种布局下查不到最新记录，
    下一种布局下 `audit` 会一直显示最初的文件。
    """
    base = Path(path)
    files: list[Path] = [base] if base.is_file() else []
    pattern = f"{base.stem}-*{base.suffix}"
    # 文件名里的时间戳+补零序号 = 创建顺序；mtime 在粗粒度时钟下会打平。
    shards = sorted(
        (item for item in base.parent.glob(pattern) if item.is_file()),
        key=lambda item: item.name,
    )
    files.extend(item for item in shards if item not in files)
    return files


def read_audit_log(path: str | Path) -> tuple[list[AuditRecord], list[str]]:
    """读取活动文件与轮转分片，按时间戳合并排序。`problems` 带文件名前缀。"""
    records: list[AuditRecord] = []
    problems: list[str] = []
    for file in audit_files(path):
        try:
            part, issues = read_jsonl(file)
        except OSError as exc:
            problems.append(f"{file.name}: {exc}")
            continue
        records.extend(part)
        problems.extend(f"{file.name} {issue}" for issue in issues)
    records.sort(key=lambda record: record.ts)
    return records, problems


# --------------------------------------------------------------------------- #
# Sink
# --------------------------------------------------------------------------- #


class AuditSink(Protocol):
    """审计落地端。`write` 返回 False 表示降级（记录没被接受）。"""

    @property
    def degraded(self) -> bool: ...

    @property
    def last_error(self) -> str: ...

    def write(self, record: AuditRecord) -> bool: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...


class MemorySink:
    """内存环形缓冲。CLI/Web 的即时查询走这里。"""

    def __init__(self, capacity: int = 2000) -> None:
        self._records: deque[AuditRecord] = deque(maxlen=capacity)

    @property
    def degraded(self) -> bool:
        return False

    @property
    def last_error(self) -> str:
        return ""

    def write(self, record: AuditRecord) -> bool:
        self._records.append(record)
        return True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def recent(self, limit: int = 20) -> list[AuditRecord]:
        return list(self._records)[-limit:]

    def since(self, moment: datetime) -> list[AuditRecord]:
        return [record for record in self._records if record.ts >= moment]

    def to_jsonl(self, limit: int | None = None) -> str:
        records = list(self._records) if limit is None else self.recent(limit)
        return "\n".join(record.to_jsonl() for record in records)

    def __len__(self) -> int:
        return len(self._records)

    def __iter__(self) -> Iterator[AuditRecord]:
        return iter(self._records)


class JsonlSink:
    """append-only JSONL 文件，按大小轮转。

    写盘在后台协程里通过 `asyncio.to_thread` 完成；`write()` 只入队，
    所以返回值表示「已接受」而不是「已落盘」。写盘失败通过 `degraded` 暴露，
    不会反过来阻塞或回滚已经发生的硬件操作。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        rotate_bytes: int = 32 * 1024 * 1024,
        keep: int = 10,
        retry_delay_s: float = 0.5,
    ) -> None:
        self.path = Path(path)
        self._rotate_bytes = max(rotate_bytes, 1024)
        self._keep = max(keep, 1)
        self._retry_delay_s = max(retry_delay_s, 0.01)
        self._delay = self._retry_delay_s
        self._queue: asyncio.Queue[AuditRecord | None] = asyncio.Queue(maxsize=_QUEUE_MAX)
        self._stopping = asyncio.Event()
        #: stop() 开始后不再接受新记录：此时 writer 正在排空/退出，
        #: 再入队只会留下永远不会落盘的"已接受"记录。
        self._stopped = False
        self._task: asyncio.Task[None] | None = None
        self._handle: Any | None = None
        #: 当前正在写的文件。正常是活动文件；Windows 上轮转 rename 失败后
        #: 会切到分片，此后不再回到可能仍被其它进程占用的活动文件。
        self._active: Path | None = None
        #: 本进程的轮转序号（只用于分片命名，保证字典序 = 创建顺序）。
        self._rotation = 0
        self._size = 0
        self._degraded = False
        self._last_error = ""
        #: 已从队列取出、正在退避重试的记录。停机时由 `_flush_pending`
        #: 补写；写成功后由 `_append` 在锁内清空，避免取消竞态下重复写。
        self._inflight: AuditRecord | None = None
        #: 串行化工作线程里的文件操作：`_drain` 取消 writer 后，被取消的
        #: `to_thread(_append)` 仍可能跑完，`_flush_pending` 必须等它释放锁
        #: 再检查 `_inflight`，否则同一 handle 会被并发写。
        self._io_lock = threading.RLock()

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def last_error(self) -> str:
        return self._last_error

    def _mark_degraded(self, message: str) -> None:
        if not self._degraded:
            logger.warning("审计降级：%s", message)
        self._degraded = True
        self._last_error = message

    def _clear_degraded(self) -> None:
        if self._degraded:
            logger.info("审计写入已恢复：%s", self.path)
        self._degraded = False
        self._last_error = ""

    # -- 生命周期 ---------------------------------------------------------- #

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping.clear()
        self._stopped = False
        try:
            await asyncio.to_thread(self._open)
        except OSError as exc:
            # 不直接放弃：仍启动 writer，第一条记录到来时按退避重试打开。
            self._mark_degraded(f"无法打开 {self.path}: {exc}")
        self._task = asyncio.create_task(self._run(), name="switchboard-audit-writer")

    async def stop(self) -> None:
        # 同步置位：在 `_drain` 的第一次 await 之前就不再接受新记录，
        # 避免与 stop() 并发的 write() 被报告为已接受却永远不落盘。
        self._stopping.set()
        self._stopped = True
        await self._drain()
        await asyncio.to_thread(self._close)

    async def _drain(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        # 队列满时不能直接放弃哨兵，否则队列里剩余记录会被取消丢掉。
        # 等 writer 排空腾出位置（FIFO 保证哨兵在最后一条之后）。
        try:
            await asyncio.wait_for(self._queue.put(None), timeout=_STOP_TIMEOUT_S)
        except TimeoutError:
            self._mark_degraded("stop() 时审计队列仍满，可能丢失最后几条记录")
        try:
            await asyncio.wait_for(task, timeout=_STOP_TIMEOUT_S)
        except TimeoutError:
            self._mark_degraded("stop() 等待写盘超时，可能丢失最后几条记录")
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        # 无论 writer 是正常退出（退避中看到停机信号返回）还是被取消，
        # 都要把队列与在途记录补写一次：不留下"进程退出前最后几条审计
        # 静默消失"的窗口。
        await asyncio.to_thread(self._flush_pending)

    def _flush_pending(self) -> None:
        """把在途记录与队列里剩下的记录直接写掉（停机兜底；不重试）。"""
        with self._io_lock:
            if self._handle is None:
                try:
                    self._open()
                except OSError as exc:
                    self._mark_degraded(f"停止时无法打开审计文件: {exc}")
                    return
            inflight = self._inflight
            if inflight is not None:
                try:
                    self._append(inflight)
                except OSError as exc:
                    self._mark_degraded(f"停止时补写审计记录失败: {exc}")
                    return
            while True:
                try:
                    record = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                if record is None:
                    continue
                try:
                    self._append(record)
                except OSError as exc:
                    self._mark_degraded(f"停止时补写审计记录失败: {exc}")
                    return

    # -- 写入 -------------------------------------------------------------- #

    def write(self, record: AuditRecord) -> bool:
        """入队一条记录。

        降级时仍然入队（受队列上限约束），让 writer 在磁盘恢复后补写；
        返回值表示**当前是否健康**——False 会让回执标 `audit_ok=False`。
        `stop()` 开始后不再接受记录（返回 False 并标降级），不会留下
        "已接受但永远不会写盘"的记录。
        """
        if self._stopped:
            self._mark_degraded("审计 sink 已停止，记录被拒绝")
            return False
        if self._task is not None and self._task.done():
            # writer 意外退出时不能再假装健康：队列只会涨不会落。
            self._mark_degraded("审计 writer 已停止，记录只进队列不落盘")
        try:
            self._queue.put_nowait(record)
        except asyncio.QueueFull:
            self._mark_degraded("审计队列已满，记录被丢弃")
            return False
        return not self._degraded

    async def _run(self) -> None:
        """后台 writer。

        任何非 OSError 的异常（例如编码错误）都不能让这里静默死掉——
        否则审计停止落盘，直到队列满才暴露。捕获后标记降级并继续消费。
        """
        while True:
            if self._stopping.is_set():
                # 停机信号已置位：不再从队列取新记录，留在队列里的由
                # `_drain` 的 `_flush_pending` 统一补写，避免多条退避记录
                # 互相覆盖 `_inflight`。
                return
            record: AuditRecord | None = None
            try:
                record = await self._queue.get()
                if record is None:
                    return
                self._inflight = record
                await self._write_with_retry(record)
                # 成功路径由 `_append` 清空 `_inflight`；退避中看到停机信号
                # 返回时保留它，交给 `_drain` 的 `_flush_pending` 补写。
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - writer 不能因为单条记录退出
                if record is not None and self._inflight is record:
                    self._inflight = None
                self._mark_degraded(f"审计 writer 异常: {type(exc).__name__}: {exc}")
                logger.exception("审计 writer 处理记录时异常，已跳过该条")

    async def _write_with_retry(self, record: AuditRecord) -> None:
        """写一条；失败时按退避重开文件并补写，恢复后清除降级标记。

        只在 writer 协程里执行，因此阻塞写仍然留在 `asyncio.to_thread` 里。
        若退避期间收到停机信号，记录保留在 `_inflight`，由 `_drain` 的
        `_flush_pending` 补写，不能静默丢弃。
        """
        while True:
            try:
                await asyncio.to_thread(self._append, record)
            except OSError as exc:
                self._mark_degraded(f"写审计文件失败: {exc}")
                try:
                    # 等待停机信号或退避结束，谁先到算谁：停机时立刻把
                    # 在途记录留给 _drain 补写，不白等完整退避。
                    await asyncio.wait_for(self._stopping.wait(), timeout=self._delay)
                    return
                except TimeoutError:
                    pass
                self._delay = min(self._delay * 2, _RETRY_MAX_S)
                try:
                    await asyncio.to_thread(self._open)
                except OSError as reopen_exc:
                    self._mark_degraded(f"重新打开审计文件失败: {reopen_exc}")
                    continue
                self._clear_degraded()
                continue
            self._delay = self._retry_delay_s
            # 写成功后清除降级标记：慢盘/突发写满不应让告警条亮到进程重启。
            self._clear_degraded()
            return

    # -- 文件操作（在线程里执行） ------------------------------------------ #

    def _open(self, path: Path | None = None) -> None:
        with self._io_lock:
            if self._handle is not None:
                with suppress(OSError):
                    self._handle.close()
                self._handle = None
            target = path or self._active or self.path
            target.parent.mkdir(parents=True, exist_ok=True)
            # backslashreplace：记录里出现孤立代理字符（U+DC80 之类）时不能让
            # UTF-8 编码抛异常打死 writer，也不能静默丢记录。
            self._handle = target.open("a", encoding="utf-8", errors="backslashreplace")
            self._active = target
            self._size = self._handle.tell()

    def _append(self, record: AuditRecord) -> None:
        with self._io_lock:
            if self._handle is None:
                raise OSError("审计文件未打开")
            line = record.to_jsonl() + "\n"
            encoded = line.encode("utf-8", errors="backslashreplace")
            if self._size + len(encoded) > self._rotate_bytes:
                self._rotate()
                if self._handle is None:
                    raise OSError("轮转后无法重新打开审计文件")
            self._handle.write(line)
            self._handle.flush()
            self._size += len(encoded)
            # 以「确实已写盘」为准清除在途标记：被取消的 to_thread(_append)
            # 跑完后，停机兜底不会再把同一条写第二遍。
            if self._inflight is record:
                self._inflight = None

    def _new_shard(self) -> Path:
        """新分片文件名。

        时间戳 + 补零序号：文件名的字典序与创建顺序一致。Windows 的文件时间
        与系统时钟分辨率可能只有 ~16ms，一批突发写入的若干分片时间戳完全相同；
        靠 mtime 排序会把 `-2` 排到 `-10` 后面，审计顺序就乱了。
        """
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        while True:
            self._rotation += 1
            candidate = self.path.with_name(
                f"{self.path.stem}-{stamp}-{self._rotation:04d}{self.path.suffix}"
            )
            if not candidate.exists():
                return candidate

    def _rotate(self) -> None:
        """切出一个新文件。

        正常路径：把**当前活动文件** rename 成分片，再在原路径继续写；
        `read_jsonl(活动文件)` 因此始终是最新记录。

        Windows 上活动文件被其它进程（CLI `set` / `serve`）打开时 rename 会
        失败（没有 delete share）。此时不重命名、也不无限退避：直接开一个新
        分片继续写，记录不丢，writer 继续工作。读取端用 `read_audit_log()`
        把活动文件与全部分片合并，两种布局都能看到完整历史。
        """
        active = self._active or self.path
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        rotated = self._new_shard()
        try:
            active.rename(rotated)
        except OSError as exc:
            logger.warning("审计轮转重命名失败（%s），改为直接写新分片：%s", exc, rotated)
            self._open(rotated)
            self._prune(protect=rotated)
            return
        if active == self.path:
            # 活动文件已被搬走，回到原路径继续写。
            self._open(self.path)
        else:
            # 已经在分片模式：继续开新分片，不要回到可能仍被占用的活动文件
            # （它已经超过阈值，回去会立刻再次触发轮转）。
            self._open(self._new_shard())
        # 先打开下一个活动文件再清理：保留预算必须把新活动分片也算进去，
        # 否则分片模式下稳定保留 keep+1 个分片。
        self._prune(protect=rotated)

    def _prune(self, *, protect: Path | None = None) -> None:
        pattern = f"{self.path.stem}-*{self.path.suffix}"
        # 文件名里的时间戳+补零序号才是创建顺序（与 audit_files 一致）；
        # mtime 在粗粒度时钟（Windows ~16ms）下会打平，只作并列时的次序。
        files = sorted(
            self.path.parent.glob(pattern),
            key=lambda item: (item.name, _mtime(item)),
        )
        # 保留预算按全部分片（含正在写的分片与 protect）计算，总数不超过
        # keep；但这两类永远不删（删打开中的文件在 POSIX 上会静默丢记录）。
        excess = max(len(files) - self._keep, 0)
        removable = [
            item for item in files if item != self._active and item != protect
        ]
        for old in removable[:excess]:
            with suppress(OSError):
                os.remove(old)

    def _close(self) -> None:
        with self._io_lock:
            if self._handle is not None:
                self._handle.close()
                self._handle = None


# --------------------------------------------------------------------------- #
# 门面
# --------------------------------------------------------------------------- #


class AuditLog:
    """审计门面：内存 + 可选落盘。CLI/Web 与 gateway 都只认这个接口。"""

    def __init__(self, capacity: int = 2000, sink: AuditSink | None = None) -> None:
        self._memory = MemorySink(capacity)
        self._sink = sink

    @property
    def degraded(self) -> bool:
        return self._sink.degraded if self._sink is not None else False

    @property
    def last_error(self) -> str:
        return self._sink.last_error if self._sink is not None else ""

    @property
    def sink(self) -> AuditSink | None:
        return self._sink

    async def start(self) -> None:
        if self._sink is not None:
            await self._sink.start()

    async def stop(self) -> None:
        if self._sink is not None:
            await self._sink.stop()

    def record(self, command: DeviceCommand, receipt: CommandReceipt) -> bool:
        """记一条。返回 False 表示落盘端已降级（内存记录仍然保留）。"""
        entry = AuditRecord(
            ts=utcnow(),
            command_id=receipt.command_id,
            actor=command.actor,
            device=receipt.device_id,
            point=receipt.point,
            # requested 由 DeviceCommand 保证有限；prev/final 来自读数，可能是 NaN。
            requested=receipt.requested,
            prev=finite_or_none(receipt.prev),
            final=finite_or_none(receipt.final),
            verified=receipt.verified,
            status=receipt.status,
            verdict=receipt.decision.verdict.value if receipt.decision else None,
            rule_id=receipt.decision.rule_id if receipt.decision else None,
            reason=command.reason,
            decision_reason=receipt.decision.reason if receipt.decision else "",
            detail=receipt.detail,
            emergency=receipt.emergency,
            transport=receipt.transport,
            warning=receipt.warning,
        )
        self._memory.write(entry)
        if self._sink is None:
            return True
        return self._sink.write(entry)

    def record_event(
        self,
        event: str,
        *,
        actor: str,
        detail: str = "",
        data: Mapping[str, Any] | None = None,
    ) -> bool:
        """记一条系统事件（策略重载、配置变更等）。

        契约：事件不是硬件写操作，`status` 固定为 `event`，不占用
        `command_id` 的写操作语义；返回 False 表示落盘端已降级，
        与 `record()` 一致——事件已经进内存，但可能没有落盘。
        """
        entry = AuditRecord(
            kind="event",
            command_id=new_id("evt"),
            actor=actor,
            requested=None,
            status=ReceiptStatus.EVENT,
            event=event,
            event_data=dict(data or {}),
            detail=detail,
        )
        self._memory.write(entry)
        if self._sink is None:
            return True
        return self._sink.write(entry)

    # -- 查询 -------------------------------------------------------------- #

    def recent(self, limit: int = 20) -> list[AuditRecord]:
        return self._memory.recent(limit)

    def since(self, moment: datetime) -> list[AuditRecord]:
        return self._memory.since(moment)

    def to_jsonl(self, limit: int | None = None) -> str:
        return self._memory.to_jsonl(limit)

    def __len__(self) -> int:
        return len(self._memory)

    def __iter__(self) -> Iterator[AuditRecord]:
        return iter(self._memory)
