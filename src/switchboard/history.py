"""使用历史持久化：SQLite 中的对话记录、用电采样与累计量。

边界：

- 只记录与查询，不参与任何**设备**写入。历史库读写失败只影响页面历史，
  不阻塞对话、设备操作或急停；`build_runtime` 建库失败时历史功能整体降级为
  `None`，Runtime 仍然可用（`switchboard stop` 不能因为历史库打不开而失效）。
- 对话记录分两份保存：
  - `chat_messages`：页面展示用的 `(role, text, ts)`，中断后可直接还原对话面板；
  - `chat_sessions.transcript`：模型上下文（provider 格式）的 JSON 快照，
    重启后继续发送时恢复上下文。页面接口永远不返回 transcript。
- 用电采样由 Web 服务后台任务从 `ShadowState` 读取，只接受 `quality=good`
  的数值；累计量与采样在**同一个事务**里提交，进程崩溃不会出现"采样进了、
  累计没进"的错位。
- SQLite 使用 WAL，每个操作独立连接，因此可以在 `asyncio.to_thread` 里安全执行。
  设计假设仍是**一个 Web 服务进程**写入；多实例共享同一库不在当前保证范围。
- 对历史数据的修改（重命名/删除会话）记入 `history_events`，与设备审计分开：
  它不是硬件操作，不能进 `CommandGateway` 的审计语义。
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from switchboard.devices.registry import DeviceRegistry
from switchboard.models import PointValue, Quality, utcnow
from switchboard.state.shadow import ShadowState

logger = logging.getLogger(__name__)

DB_FILENAME = "history.db"

#: 会话 id 进 SQL 参数与接口路径，只允许安全字符。
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: 标题最大长度（字符）。
_TITLE_MAX = 40

#: 对话记录保留的条数上限（页面展示）。超出后只保留最近的部分。
_MAX_DISPLAY_MESSAGES = 500

#: `history_events` 默认保留的最近事件条数（超出的最旧事件被清理）。
DEFAULT_HISTORY_EVENTS_KEEP = 2000

#: `history_events` 默认按时间保留天数（更早的事件被清理）。
DEFAULT_HISTORY_EVENTS_RETENTION_DAYS = 180

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_sessions (
    session_id TEXT PRIMARY KEY,
    title      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    provider   TEXT NOT NULL DEFAULT '',
    model      TEXT NOT NULL DEFAULT '',
    transcript TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES chat_sessions(session_id) ON DELETE CASCADE,
    role       TEXT NOT NULL,
    text       TEXT NOT NULL,
    ts         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_session
    ON chat_messages(session_id, id);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated
    ON chat_sessions(updated_at);

CREATE TABLE IF NOT EXISTS telemetry_samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    t_ms       INTEGER NOT NULL,
    t_iso      TEXT NOT NULL,
    power_kw   REAL,
    voltage_v  REAL,
    current_a  REAL,
    energy_kwh REAL NOT NULL,
    circuits   TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS telemetry_totals (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    energy_kwh      REAL NOT NULL DEFAULT 0,
    peak_kw         REAL,
    peak_at         TEXT,
    last_power_kw   REAL,
    last_voltage_v  REAL,
    last_current_a  REAL,
    last_t          TEXT,
    circuits        TEXT NOT NULL DEFAULT '{}'
);

INSERT OR IGNORE INTO telemetry_totals (id) VALUES (1);

CREATE TABLE IF NOT EXISTS history_events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    actor  TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_history_events_ts
    ON history_events(ts, id);
"""


class HistoryError(Exception):
    """历史记录读写失败。调用方可以忽略它——历史不是控制路径。"""


def _check_session_id(session_id: str) -> str:
    if not SESSION_ID_RE.fullmatch(session_id):
        raise HistoryError(f"会话 id {session_id!r} 不合法")
    return session_id


def _iso(moment: datetime) -> str:
    """统一成 UTC ISO 文本；SQLite 里按字符串排序即按时间排序。"""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def _parse_iso(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _title(text: str) -> str:
    first = text.strip().splitlines()[0] if text.strip() else ""
    return first[:_TITLE_MAX]


def _json_safe(value: Any) -> Any:
    """把模型上下文转成严格 JSON 可编码的结构（NaN/Inf → null）。

    provider SDK 的 content block 可能是 pydantic 模型；转成 dict 再递归，
    保证 transcript 可落库。仍不可编码的对象保持原样，由 `ChatStore.save`
    统一捕获并转成 `HistoryError`。
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, BaseModel):
        return _json_safe(value.model_dump(mode="json", exclude_none=True))
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _finite(value: PointValue | None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _integrate(
    previous_kw: float | None,
    current_kw: float | None,
    seconds: float,
    max_gap_s: float,
) -> float:
    """梯形积分（kWh）。断档、缺读数、时钟回拨一律返回 0。"""
    if previous_kw is None or current_kw is None:
        return 0.0
    if not math.isfinite(seconds) or seconds <= 0 or seconds > max_gap_s:
        return 0.0
    return ((previous_kw + current_kw) / 2) * (seconds / 3600)


# --------------------------------------------------------------------------- #
# 数据库
# --------------------------------------------------------------------------- #


class SqlStatementResult(BaseModel):
    """SQL 控制台里一条语句的结果。"""

    sql: str
    kind: Literal["rows", "changes"]
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False


class SqlRunResult(BaseModel):
    statements: list[SqlStatementResult] = Field(default_factory=list)
    elapsed_ms: float = 0.0


#: 控制台不允许的语句：会跳出历史库或写出文件。
_FORBIDDEN_SQL: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\bATTACH\b", re.IGNORECASE),
        "不允许 ATTACH：SQL 控制台只能操作历史数据库本身",
    ),
    (
        re.compile(r"\bDETACH\b", re.IGNORECASE),
        "不允许 DETACH：SQL 控制台只能操作历史数据库本身",
    ),
    (
        re.compile(r"\bLOAD_EXTENSION\b", re.IGNORECASE),
        "不允许加载扩展",
    ),
    (
        # SQLite 允许 `VACUUM [schema.] INTO filename`，schema 还可以带引号；
        # `_visible_sql` 已把引号标识符和字符串字面量替换为空格，这里容忍
        # 可选 schema 与换行。
        re.compile(r"\bVACUUM\b[^;]*?\bINTO\b", re.IGNORECASE | re.DOTALL),
        "不允许 VACUUM INTO：控制台不能写历史目录之外的文件",
    ),
)

#: SQLite 标识符 token：裸标识符或带引号/方括号/反引号/单引号的标识符。
_IDENT = (
    r'(?:"(?:[^"]|"")*"'
    r"|\[[^\]]*\]"
    r"|`(?:[^`]|``)*`"
    r"|'(?:[^']|'')*'"
    r"|[A-Za-z_][A-Za-z0-9_]*)"
)
_PRAGMA_HEAD_RE = re.compile(
    rf"^\s*PRAGMA\s+(?:(?P<schema>{_IDENT})\s*\.\s*)?(?P<name>{_IDENT})(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_PRAGMA_WRITABLE_SCHEMA_REASON = "不允许修改 writable_schema"
_QUOTED_LOAD_EXTENSION_RE = re.compile(r"\bLOAD_EXTENSION\b", re.IGNORECASE)

_READ_KEYWORDS = frozenset({"SELECT", "VALUES", "EXPLAIN"})

#: 带参数、但只返回元信息的 PRAGMA（括号里是表/索引名）。
_INFO_PRAGMAS = frozenset(
    {
        "table_info",
        "table_xinfo",
        "table_list",
        "index_list",
        "index_info",
        "index_xinfo",
        "foreign_key_list",
        "integrity_check",
        "quick_check",
        "collation_list",
        "function_list",
        "module_list",
        "pragma_list",
        "database_list",
        "compile_options",
    }
)

#: 无参数时只读取值的 PRAGMA；带括号/赋值的一律按写处理。
_VALUE_PRAGMAS = frozenset(
    {
        "busy_timeout",
        "cache_size",
        "data_version",
        "defer_foreign_keys",
        "encoding",
        "foreign_keys",
        "freelist_count",
        "journal_mode",
        "max_page_count",
        "mmap_size",
        "page_count",
        "page_size",
        "recursive_triggers",
        "schema_version",
        "secure_delete",
        "user_version",
    }
)


def _strip_comments(sql: str) -> str:
    """去掉注释但保留引号内的原文（PRAGMA 头解析用）。

    U+FEFF（BOM）在 SQLite 里会被当成输入开头的空白跳过，但 Python 的
    `strip()` 与正则 `\\s` 都不包含它；统一替换成空格，避免
    BOM + `PRAGMA writable_schema=1` 绕过语句头解析。
    """
    sql = sql.replace("\ufeff", " ")
    out: list[str] = []
    index = 0
    quote: str | None = None
    while index < len(sql):
        char = sql[index]
        if quote is not None:
            out.append(char)
            if char == quote:
                if quote in {"'", '"', "`"} and index + 1 < len(sql) and sql[index + 1] == quote:
                    out.append(sql[index + 1])
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if char in {"'", '"', "`"}:
            quote = char
            out.append(char)
            index += 1
            continue
        if char == "[":
            end = sql.find("]", index + 1)
            stop = len(sql) if end == -1 else end + 1
            out.append(sql[index:stop])
            index = stop
            continue
        if char == "-" and sql.startswith("--", index):
            end = sql.find("\n", index)
            out.append(" ")
            index = len(sql) if end == -1 else end + 1
            continue
        if char == "/" and sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            out.append(" ")
            index = len(sql) if end == -1 else end + 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _unquote_identifier(token: str) -> str:
    """去掉 SQLite 标识符的引号并还原转义；裸标识符原样返回。"""
    token = token.strip()
    if len(token) >= 2:
        first, last = token[0], token[-1]
        if first == '"' and last == '"':
            return token[1:-1].replace('""', '"')
        if first == "`" and last == "`":
            return token[1:-1].replace("``", "`")
        if first == "'" and last == "'":
            return token[1:-1].replace("''", "'")
        if first == "[" and last == "]":
            return token[1:-1]
    return token


def _pragma_head(statement: str) -> tuple[str, str, str] | None:
    """解析语句开头的 `PRAGMA [schema.]name`，返回 (schema, name, rest)。"""
    cleaned = _strip_comments(statement).strip()
    match = _PRAGMA_HEAD_RE.match(cleaned)
    if match is None:
        return None
    schema = _unquote_identifier(match.group("schema") or "")
    name = _unquote_identifier(match.group("name"))
    return schema, name, match.group("rest") or ""


def _visible_sql(sql: str) -> str:
    """去掉注释、字符串字面量与带引号标识符，只留下会执行的关键字。

    只用于语句分类与禁用词检查，不参与真正的执行——真正的执行交给 SQLite
    自己的解析器，避免"自己写解析器再被绕过"。

    单引号是字符串字面量（内容不可执行），双引号/反引号/方括号是标识符；
    两类都整体剔除并替换成空格，避免相邻 token 被拼成禁用词。
    """
    sql = sql.replace("\ufeff", " ")
    out: list[str] = []
    index = 0
    while index < len(sql):
        char = sql[index]
        if char == "'":
            index += 1
            while index < len(sql):
                if sql[index] == "'":
                    if index + 1 < len(sql) and sql[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            out.append(" ")
            continue
        if char in {'"', "`"}:
            delim = char
            index += 1
            while index < len(sql):
                if sql[index] == delim:
                    if index + 1 < len(sql) and sql[index + 1] == delim:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            out.append(" ")
            continue
        if char == "[":
            end = sql.find("]", index + 1)
            index = len(sql) if end == -1 else end + 1
            out.append(" ")
            continue
        if char == "-" and sql.startswith("--", index):
            end = sql.find("\n", index)
            out.append(" ")
            index = len(sql) if end == -1 else end + 1
            continue
        if char == "/" and sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            out.append(" ")
            index = len(sql) if end == -1 else end + 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _quoted_identifier_names(sql: str) -> list[str]:
    """提取双引号/反引号/方括号标识符的内部文本。

    SQLite 允许把函数名写成引号标识符（`SELECT "load_extension"('x')`），
    而 `_visible_sql` 会把它们整体剔除；禁用函数名需要单独检查标识符内容。
    单引号是字符串字面量，不算标识符。
    """
    names: list[str] = []
    index = 0
    while index < len(sql):
        char = sql[index]
        if char in {'"', "`"}:
            delim = char
            index += 1
            buffer: list[str] = []
            while index < len(sql):
                if sql[index] == delim:
                    if index + 1 < len(sql) and sql[index + 1] == delim:
                        buffer.append(delim)
                        index += 2
                        continue
                    index += 1
                    break
                buffer.append(sql[index])
                index += 1
            names.append("".join(buffer))
            continue
        if char == "[":
            end = sql.find("]", index + 1)
            stop = len(sql) if end == -1 else end
            names.append(sql[index + 1 : stop])
            index = len(sql) if end == -1 else end + 1
            continue
        if char == "'":
            index += 1
            while index < len(sql):
                if sql[index] == "'":
                    if index + 1 < len(sql) and sql[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        index += 1
    return names


def _first_keyword(statement: str) -> str:
    match = re.match(r"\s*([A-Za-z_]+)", _visible_sql(statement))
    return match.group(1).upper() if match else ""


#: 控制台按整批单事务执行，不允许语句自己控制事务。
_TRANSACTION_CONTROL = frozenset(
    {"BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE"}
)


def _needs_autocommit(statement: str) -> bool:
    """VACUUM 与修改 journal_mode 不能在显式事务里执行。"""
    keyword = _first_keyword(statement)
    if keyword == "VACUUM":
        return True
    if keyword == "PRAGMA":
        head = _pragma_head(statement)
        if (
            head is not None
            and head[1].lower() == "journal_mode"
            and "=" in _visible_sql(head[2])
        ):
            return True
    return False


def split_sql(sql: str) -> list[str]:
    """按 SQLite 自己的语句边界切分；忽略空语句与纯注释。

    逐字符累积而不是逐行：一行里写 `SELECT 1; SELECT 2;` 也要拆成两条。
    只有遇到分号才调用 `complete_statement`，避免把字符串里的分号当边界。
    """
    statements: list[str] = []
    buffer: list[str] = []
    for char in sql:
        buffer.append(char)
        if char != ";":
            continue
        candidate = "".join(buffer).strip()
        if not sqlite3.complete_statement(candidate):
            continue
        buffer = []
        if _visible_sql(candidate).strip(" \t\r\n;"):
            statements.append(candidate)
    tail = "".join(buffer).strip()
    if tail and _visible_sql(tail).strip(" \t\r\n;"):
        statements.append(tail)
    return statements


def forbidden_reason(sql: str) -> str | None:
    """返回拦截原因；`None` 表示允许执行。"""
    visible = _visible_sql(sql)
    for pattern, reason in _FORBIDDEN_SQL:
        if pattern.search(visible):
            return reason
    # 引号标识符形式的函数名：`"load_extension"`、`[load_extension]` 等。
    for name in _quoted_identifier_names(sql):
        if _QUOTED_LOAD_EXTENSION_RE.search(name):
            return "不允许加载扩展"
    # PRAGMA 的名字允许任意引号写法与任意 schema 前缀（temp./main./"temp". 等），
    # 必须在原始 token 上按语句头解析，不能依赖剥离引号后的文本。
    for statement in split_sql(sql):
        head = _pragma_head(statement)
        if head is not None and head[1].lower() == "writable_schema":
            return _PRAGMA_WRITABLE_SCHEMA_REASON
    return None


def classify_sql(sql: str) -> Literal["read", "write"]:
    """整批语句里只要有一条可能写库，就按 write 处理（需要页面确认）。"""
    statements = split_sql(sql)
    if not statements:
        raise HistoryError("没有可执行的 SQL")
    for statement in statements:
        keyword = _first_keyword(statement)
        if keyword in _READ_KEYWORDS:
            continue
        if keyword == "PRAGMA":
            head = _pragma_head(statement)
            if head is None:
                return "write"
            _schema, name, rest = head
            # 赋值写法（=）一律按写处理；带括号参数只有信息类 PRAGMA 是只读。
            if "=" in _visible_sql(rest):
                return "write"
            has_argument = rest.lstrip().startswith("(")
            lowered = name.lower()
            # 信息类 PRAGMA 带括号只读；设置类 PRAGMA 只允许无参数查询。
            if lowered in _INFO_PRAGMAS:
                continue
            if lowered in _VALUE_PRAGMAS and not has_argument:
                continue
            return "write"
        return "write"
    return "read"


def _cell(value: Any) -> Any:
    """SQLite 返回值 → JSON 安全值。BLOB 只报大小，不回传内容。"""
    if isinstance(value, bytes):
        return f"<blob {len(value)} bytes>"
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (str, int, type(None))):
        return value
    return str(value)


class HistoryDatabase:
    """`history/history.db` 的连接工厂。

    每个操作独立连接：调用方通常在 `asyncio.to_thread` 里执行，共享连接不是线程
    安全的。WAL 让读请求不被单个写事务挡住。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        events_keep: int = DEFAULT_HISTORY_EVENTS_KEEP,
        events_retention_days: int = DEFAULT_HISTORY_EVENTS_RETENTION_DAYS,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        #: `history_events` 留存策略：保留最近 N 条且不超过保留天数。
        self.events_keep = max(1, int(events_keep))
        self.events_retention_days = max(1, int(events_retention_days))
        try:
            with self.connect() as conn:
                conn.executescript(_SCHEMA)
                self._migrate_telemetry_samples(conn)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_telemetry_t"
                    " ON telemetry_samples(t_ms, id)"
                )
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                try:
                    # 启动时清一次过期事件；清理失败不影响历史库打开。
                    self._prune_events_in_tx(conn)
                except Exception as exc:  # noqa: BLE001 - 清理失败不能阻断打开
                    logger.warning("历史事件初始清理失败：%s", exc)
        except sqlite3.Error as exc:
            raise HistoryError(f"历史数据库初始化失败: {exc}") from exc

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        return row is not None

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
        # 表名只来自本模块常量白名单，避免把外部输入拼进 PRAGMA。
        info_sql = {
            "telemetry_samples": "PRAGMA table_info(telemetry_samples)",
            "telemetry_samples_old": "PRAGMA table_info(telemetry_samples_old)",
            "telemetry_samples_migrating": (
                "PRAGMA table_info(telemetry_samples_migrating)"
            ),
        }[table]
        return {row["name"] for row in conn.execute(info_sql)}

    @staticmethod
    def _rebuild_telemetry_samples(conn: sqlite3.Connection) -> None:
        """在调用方事务里把旧 `telemetry_samples` 重建为自增 `id` 结构。"""
        conn.execute("DROP TABLE IF EXISTS telemetry_samples_migrating")
        conn.execute(
            """
            CREATE TABLE telemetry_samples_migrating (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                t_ms       INTEGER NOT NULL,
                t_iso      TEXT NOT NULL,
                power_kw   REAL,
                voltage_v  REAL,
                current_a  REAL,
                energy_kwh REAL NOT NULL,
                circuits   TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        conn.execute(
            "INSERT INTO telemetry_samples_migrating"
            " (t_ms, t_iso, power_kw, voltage_v, current_a, energy_kwh, circuits)"
            " SELECT t_ms, t_iso, power_kw, voltage_v, current_a, energy_kwh, circuits"
            " FROM telemetry_samples ORDER BY t_ms"
        )
        conn.execute("DROP TABLE telemetry_samples")
        conn.execute(
            "ALTER TABLE telemetry_samples_migrating RENAME TO telemetry_samples"
        )

    @staticmethod
    def _migrate_telemetry_samples(conn: sqlite3.Connection) -> None:
        """旧库的 `telemetry_samples` 以 `t_ms` 为主键，同毫秒采样会互相覆盖。

        迁移为自增 `id` 主键、`t_ms` 普通索引列；保留已有数据。
        整个迁移（以及旧版本非原子迁移遗留的 `telemetry_samples_old` 恢复）
        在显式 `BEGIN IMMEDIATE ... COMMIT` 事务里逐条 `execute`——不用会
        先隐式提交的 `executescript`。SQLite 的 DDL 是事务性的，中途崩溃会
        整体回滚，旧表与数据保持原样；若旧版本已经留下孤儿
        `telemetry_samples_old`，下次启动在这里把数据补回并清掉备份表。
        """
        old_exists = HistoryDatabase._table_exists(conn, "telemetry_samples_old")
        current_exists = HistoryDatabase._table_exists(conn, "telemetry_samples")
        needs_migration = current_exists and "id" not in HistoryDatabase._table_columns(
            conn, "telemetry_samples"
        )
        if not old_exists and not needs_migration:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            if old_exists:
                if current_exists and "id" not in HistoryDatabase._table_columns(
                    conn, "telemetry_samples"
                ):
                    HistoryDatabase._rebuild_telemetry_samples(conn)
                if HistoryDatabase._table_exists(conn, "telemetry_samples"):
                    new_count = int(
                        conn.execute(
                            "SELECT COUNT(*) AS n FROM telemetry_samples"
                        ).fetchone()["n"]
                    )
                    old_count = int(
                        conn.execute(
                            "SELECT COUNT(*) AS n FROM telemetry_samples_old"
                        ).fetchone()["n"]
                    )
                    # 旧迁移的 INSERT 是单条语句：要么没复制（新表为空），要么
                    # 整个复制完（新表行数 >= 旧表）。只在没复制时补写，避免重复。
                    if new_count < old_count:
                        conn.execute(
                            "INSERT INTO telemetry_samples"
                            " (t_ms, t_iso, power_kw, voltage_v, current_a,"
                            "  energy_kwh, circuits)"
                            " SELECT t_ms, t_iso, power_kw, voltage_v, current_a,"
                            "  energy_kwh, circuits FROM telemetry_samples_old"
                            " ORDER BY t_ms"
                        )
                    conn.execute("DROP TABLE telemetry_samples_old")
                else:
                    conn.execute(
                        "ALTER TABLE telemetry_samples_old"
                        " RENAME TO telemetry_samples"
                    )
            if HistoryDatabase._table_exists(conn, "telemetry_samples") and (
                "id"
                not in HistoryDatabase._table_columns(conn, "telemetry_samples")
            ):
                HistoryDatabase._rebuild_telemetry_samples(conn)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_telemetry_t"
                " ON telemetry_samples(t_ms, id)"
            )
            conn.execute("COMMIT")
        except Exception:
            with suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """一次事务。异常回滚，正常提交；连接总是关闭。"""
        try:
            conn = sqlite3.connect(self.path, timeout=5.0)
        except sqlite3.Error as exc:
            raise HistoryError(f"历史数据库打开失败: {exc}") from exc
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            # synchronous 是每连接属性，不随库文件持久化；只在新连接上设置
            # 才能让所有业务连接真正使用 NORMAL，而不只是初始化那一次。
            conn.execute("PRAGMA synchronous = NORMAL")
            yield conn
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            raise HistoryError(f"历史数据库读写失败: {exc}") from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def log_event(
        self,
        connection: sqlite3.Connection,
        *,
        actor: str,
        action: str,
        target: str,
        detail: str = "",
    ) -> None:
        connection.execute(
            "INSERT INTO history_events (ts, actor, action, target, detail)"
            " VALUES (?, ?, ?, ?, ?)",
            (_iso(utcnow()), actor, action, target, detail),
        )
        try:
            # 事件写入本身很稀疏：每次写完顺手清理超额/过期事件，避免无界增长。
            # 清理失败不能让修改事件的业务操作失败（事件只是旁路记录）。
            self._prune_events_in_tx(connection)
        except Exception as exc:  # noqa: BLE001 - 清理失败不能阻断事件记录
            logger.warning("历史事件清理失败：%s", exc)

    def prune_events(
        self,
        *,
        keep: int | None = None,
        retention_days: int | None = None,
        now: datetime | None = None,
    ) -> int:
        """清理超出保留条数或保留天数的旧 `history_events`，返回删除条数。

        清理在单个事务内完成；失败按历史库既有契约抛 `HistoryError`。
        """
        with self.connect() as conn:
            return self._prune_events_in_tx(
                conn,
                keep=keep,
                retention_days=retention_days,
                now=now,
            )

    def _prune_events_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        keep: int | None = None,
        retention_days: int | None = None,
        now: datetime | None = None,
    ) -> int:
        keep_n = max(1, int(self.events_keep if keep is None else keep))
        days = max(
            1,
            int(
                self.events_retention_days
                if retention_days is None
                else retention_days
            ),
        )
        cutoff = _iso((now or utcnow()) - timedelta(days=days))
        cursor = conn.execute(
            "DELETE FROM history_events WHERE ts < ? OR id NOT IN ("
            " SELECT id FROM history_events ORDER BY ts DESC, id DESC LIMIT ?)",
            (cutoff, keep_n),
        )
        return max(0, int(cursor.rowcount or 0))

    def execute_sql(
        self,
        sql: str,
        *,
        max_rows: int = 200,
        timeout_s: float = 5.0,
    ) -> SqlRunResult:
        """在历史库上执行一段 SQL（可多条语句）。

        安全边界由调用方先做（`forbidden_reason` / `classify_sql`）；这里只负责：
        - 一批语句在**单一事务**里执行（`isolation_level=None` + 显式
          `BEGIN ... COMMIT`）：DDL 与 DML 混批时任何一条失败都整批回滚，
          不会留下部分生效的 DDL；
        - 单条语句最多返回 `max_rows` 行，超出截断；
        - 总执行时间超过 `timeout_s` 用 SQLite progress handler 中止；
        - 结果集只返回 JSON 安全值，BLOB 只报大小。

        `VACUUM` 与修改 `journal_mode` 不能在事务里执行：只允许单独一条。
        """
        statements = split_sql(sql)
        if not statements:
            raise HistoryError("没有可执行的 SQL")
        for statement in statements:
            if _first_keyword(statement) in _TRANSACTION_CONTROL:
                raise HistoryError(
                    "SQL 控制台不支持事务控制语句（BEGIN/COMMIT/ROLLBACK/SAVEPOINT）"
                )
        autocommit_only = any(_needs_autocommit(item) for item in statements)
        if autocommit_only and len(statements) > 1:
            raise HistoryError(
                "VACUUM / PRAGMA journal_mode 需要单独执行，不能与其它语句同批"
            )
        try:
            kind = classify_sql(sql)
        except HistoryError:
            kind = "write"
        started = time.monotonic()
        deadline = started + max(timeout_s, 0.1)
        try:
            # isolation_level=None：关掉 Python sqlite3 的隐式事务，改由下面
            # 显式 BEGIN/COMMIT 包裹整批（否则 DDL 在 autocommit 下不受回滚保护）。
            connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        except sqlite3.Error as exc:
            raise HistoryError(f"历史数据库打开失败: {exc}") from exc
        connection.row_factory = sqlite3.Row
        results: list[SqlStatementResult] = []
        timed_out = False

        def _progress() -> int:
            nonlocal timed_out
            if time.monotonic() > deadline:
                timed_out = True
                raise HistoryError(f"SQL 执行超过 {timeout_s:g} 秒，已中止")
            return 0

        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.set_progress_handler(_progress, 5_000)
            in_transaction = not autocommit_only
            if in_transaction:
                connection.execute("BEGIN" if kind == "read" else "BEGIN IMMEDIATE")
            try:
                for statement in statements:
                    cursor = connection.execute(statement)
                    if cursor.description is not None:
                        columns = [str(item[0]) for item in cursor.description]
                        fetched = cursor.fetchmany(max_rows + 1)
                        truncated = len(fetched) > max_rows
                        rows = [
                            [_cell(value) for value in row]
                            for row in fetched[:max_rows]
                        ]
                        results.append(
                            SqlStatementResult(
                                sql=statement,
                                kind="rows",
                                columns=columns,
                                rows=rows,
                                row_count=len(rows),
                                truncated=truncated,
                            )
                        )
                    else:
                        changes = cursor.rowcount if cursor.rowcount > 0 else 0
                        results.append(
                            SqlStatementResult(
                                sql=statement, kind="changes", row_count=changes
                            )
                        )
                if in_transaction:
                    connection.execute("COMMIT")
            except BaseException:
                if in_transaction:
                    # 先摘掉 progress handler 再回滚：超时后 handler 仍会抛错，
                    # 不能让回滚本身失败。
                    connection.set_progress_handler(None, 0)
                    with suppress(sqlite3.Error):
                        connection.execute("ROLLBACK")
                raise
        except sqlite3.Error as exc:
            # progress handler 抛出的异常会被 SQLite 包成 "interrupted"，
            # 用标志位还原成对用户有意义的超时说明。
            if timed_out:
                raise HistoryError(f"SQL 执行超过 {timeout_s:g} 秒，已中止") from exc
            raise HistoryError(f"SQL 执行失败: {exc}") from exc
        except HistoryError:
            raise
        finally:
            connection.set_progress_handler(None, 0)
            connection.close()
        return SqlRunResult(
            statements=results,
            elapsed_ms=round((time.monotonic() - started) * 1000, 1),
        )


# --------------------------------------------------------------------------- #
# 对话
# --------------------------------------------------------------------------- #


class ChatEntry(BaseModel):
    """对话面板里的一条消息。`role` 与页面一致。"""

    role: Literal["user", "assistant", "error"]
    text: str
    ts: datetime = Field(default_factory=utcnow)


class ChatSession(BaseModel):
    """一段对话的完整存档。`transcript` 只供恢复上下文，页面接口不返回它。"""

    session_id: str
    title: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    provider: str = ""
    model: str = ""
    messages: list[ChatEntry] = Field(default_factory=list)
    transcript: list[dict[str, Any]] = Field(default_factory=list, repr=False)


class ChatSessionView(BaseModel):
    """给 Skill 看的会话：有展示消息，**没有**模型上下文（transcript）。

    结构性地收窄：Skill 不需要也拿不到另一段会话的 provider 格式上下文。
    """

    session_id: str
    title: str = ""
    created_at: datetime
    updated_at: datetime
    provider: str = ""
    model: str = ""
    messages: list[ChatEntry] = Field(default_factory=list)


class ChatSessionSummary(BaseModel):
    """历史列表的一行；不含消息内容。"""

    session_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    provider: str
    model: str
    message_count: int


class ChatStore:
    """对话记录的 SQLite 读写。

    契约：
    - `save()` 在一个事务里替换整段会话（会话行 + 展示消息 + transcript），
      失败抛 `HistoryError`。
    - `load()` 对未知 id、坏行返回 `None`，不抛——历史损坏不能拦住页面。
    - `rename()` / `delete()` 返回是否命中，并把改动记进 `history_events`。
    - 超过 `keep` 个会话时删除 `updated_at` 最旧的。
    """

    def __init__(self, db: HistoryDatabase, *, keep: int = 100) -> None:
        self.db = db
        self.keep = max(keep, 1)

    def save(self, record: ChatSession) -> ChatSession:
        _check_session_id(record.session_id)
        record.updated_at = utcnow()
        if len(record.messages) > _MAX_DISPLAY_MESSAGES:
            record.messages = record.messages[-_MAX_DISPLAY_MESSAGES:]
        transcript_items = [item for item in record.transcript if isinstance(item, dict)]
        try:
            transcript = json.dumps(
                _json_safe(transcript_items), ensure_ascii=False, separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise HistoryError(f"对话记录 transcript 无法序列化：{exc}") from exc
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO chat_sessions"
                " (session_id, title, created_at, updated_at, provider, model, transcript)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET"
                " title=excluded.title, updated_at=excluded.updated_at,"
                " provider=excluded.provider, model=excluded.model,"
                " transcript=excluded.transcript",
                (
                    record.session_id,
                    record.title,
                    _iso(record.created_at),
                    _iso(record.updated_at),
                    record.provider,
                    record.model,
                    transcript,
                ),
            )
            conn.execute(
                "DELETE FROM chat_messages WHERE session_id = ?", (record.session_id,)
            )
            conn.executemany(
                "INSERT INTO chat_messages (session_id, role, text, ts) VALUES (?, ?, ?, ?)",
                [
                    (record.session_id, entry.role, entry.text, _iso(entry.ts))
                    for entry in record.messages
                ],
            )
            self._prune(conn)
        return record

    def load(self, session_id: str) -> ChatSession | None:
        try:
            return self._load_session(session_id)
        except HistoryError as exc:
            logger.warning("对话记录 %s 读取失败：%s", session_id, exc)
            return None

    def _load_session(self, session_id: str) -> ChatSession | None:
        """严格读取：不存在返回 None，任何读取/解码失败抛 HistoryError。

        `load()` 为页面展示宽容吞错返回 None；`append_turn()` 必须走本方法——
        否则一次瞬时读失败会被当成"新会话"，保存时覆盖并清空整段历史。
        """
        _check_session_id(session_id)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                return None
            messages = conn.execute(
                "SELECT role, text, ts FROM chat_messages"
                " WHERE session_id = ? ORDER BY id",
                (session_id,),
            ).fetchall()
        try:
            transcript = json.loads(row["transcript"])
        except (TypeError, ValueError) as exc:
            raise HistoryError(f"对话记录 {session_id} transcript 损坏：{exc}") from exc
        # 手工改库可能塞进非对象元素；模型上下文只接受 provider 格式的对象，
        # 过滤掉坏元素而不是让整段会话（展示消息）一起读不出来。
        if not isinstance(transcript, list):
            transcript = []
        transcript = [item for item in transcript if isinstance(item, dict)]
        try:
            return ChatSession(
                session_id=row["session_id"],
                title=row["title"],
                created_at=_parse_iso(row["created_at"]),
                updated_at=_parse_iso(row["updated_at"]),
                provider=row["provider"],
                model=row["model"],
                messages=[
                    ChatEntry(
                        role=item["role"], text=item["text"], ts=_parse_iso(item["ts"])
                    )
                    for item in messages
                ],
                transcript=transcript,
            )
        except (TypeError, ValueError) as exc:
            raise HistoryError(f"对话记录 {session_id} 行数据损坏：{exc}") from exc

    def list_sessions(self, limit: int = 30) -> list[ChatSessionSummary]:
        try:
            with self.db.connect() as conn:
                rows = conn.execute(
                    "SELECT s.session_id, s.title, s.created_at, s.updated_at,"
                    " s.provider, s.model,"
                    " (SELECT COUNT(*) FROM chat_messages m"
                    "  WHERE m.session_id = s.session_id) AS message_count"
                    " FROM chat_sessions s ORDER BY s.updated_at DESC LIMIT ?",
                    (max(limit, 1),),
                ).fetchall()
        except HistoryError as exc:
            logger.warning("对话记录列表读取失败：%s", exc)
            return []
        sessions: list[ChatSessionSummary] = []
        for row in rows:
            try:
                sessions.append(
                    ChatSessionSummary(
                        session_id=row["session_id"],
                        title=row["title"],
                        created_at=_parse_iso(row["created_at"]),
                        updated_at=_parse_iso(row["updated_at"]),
                        provider=row["provider"],
                        model=row["model"],
                        message_count=row["message_count"],
                    )
                )
            except (TypeError, ValueError) as exc:
                logger.warning(
                    "对话记录 %s 时间戳损坏，已跳过：%s", row["session_id"], exc
                )
        return sessions

    def append_turn(
        self,
        session_id: str,
        *,
        user_text: str,
        reply_text: str,
        role: Literal["assistant", "error"] = "assistant",
        provider: str = "",
        model: str = "",
        transcript: list[dict[str, Any]] | None = None,
        reset_transcript: bool = False,
    ) -> ChatSession:
        """追加一轮对话并落盘；不存在的会话按 `session_id` 新建。

        读取失败抛 `HistoryError` 而不新建：不能把读不到的旧记录覆盖掉。
        """
        record = self._load_session(session_id)
        if record is None:
            record = ChatSession(session_id=session_id)
        if not record.title:
            record.title = _title(user_text)
        record.provider = provider or record.provider
        record.model = model or record.model
        record.messages.append(ChatEntry(role="user", text=user_text))
        record.messages.append(ChatEntry(role=role, text=reply_text))
        if reset_transcript or transcript is not None:
            record.transcript = list(transcript or [])
        return self.save(record)

    def rename(
        self, session_id: str, title: str, *, actor: str = "web"
    ) -> ChatSessionSummary | None:
        """改会话标题。`title` 会去首尾空白并截到 80 字符；空标题拒绝。"""
        cleaned = title.strip()[:80]
        if not cleaned:
            raise HistoryError("会话标题不能为空")
        try:
            _check_session_id(session_id)
            with self.db.connect() as conn:
                cursor = conn.execute(
                    "UPDATE chat_sessions SET title = ?, updated_at = ?"
                    " WHERE session_id = ?",
                    (cleaned, _iso(utcnow()), session_id),
                )
                if cursor.rowcount == 0:
                    return None
                self.db.log_event(
                    conn,
                    actor=actor,
                    action="rename_session",
                    target=session_id,
                    detail=cleaned,
                )
        except sqlite3.Error as exc:  # pragma: no cover - connect 已转换，防御性
            raise HistoryError(f"重命名会话失败: {exc}") from exc
        sessions = self.list_sessions(limit=200)
        return next((item for item in sessions if item.session_id == session_id), None)

    def delete(self, session_id: str, *, actor: str = "web") -> bool:
        """删除会话及其消息（外键级联）。历史不可恢复，调用方负责确认。"""
        try:
            _check_session_id(session_id)
            with self.db.connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM chat_sessions WHERE session_id = ?", (session_id,)
                )
                if cursor.rowcount == 0:
                    return False
                self.db.log_event(
                    conn,
                    actor=actor,
                    action="delete_session",
                    target=session_id,
                )
        except sqlite3.Error as exc:  # pragma: no cover - connect 已转换，防御性
            raise HistoryError(f"删除会话失败: {exc}") from exc
        return True

    def exists(self, session_id: str) -> bool:
        """会话是否还在库里。用于 SQL 控制台写完后同步进程内会话。"""
        try:
            _check_session_id(session_id)
            with self.db.connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM chat_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
        except HistoryError:
            return False
        return row is not None

    def _prune(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT session_id FROM chat_sessions ORDER BY updated_at DESC"
            " LIMIT -1 OFFSET ?",
            (self.keep,),
        ).fetchall()
        if rows:
            conn.executemany(
                "DELETE FROM chat_sessions WHERE session_id = ?",
                [(row["session_id"],) for row in rows],
            )


# --------------------------------------------------------------------------- #
# 用电 / 功率采样
# --------------------------------------------------------------------------- #


class CircuitTotals(BaseModel):
    """单个功率点的累计量与峰值。`last_t` 是该回路上一次有读数的时间。"""

    last_kw: float | None = None
    energy_kwh: float = 0.0
    peak_kw: float | None = None
    peak_at: datetime | None = None
    last_t: datetime | None = None


class TelemetryTotals(BaseModel):
    """跨进程持久化的累计量。`last_t` 是上一次采样的墙钟时刻。"""

    energy_kwh: float = 0.0
    peak_kw: float | None = None
    peak_at: datetime | None = None
    last_power_kw: float | None = None
    last_voltage_v: float | None = None
    last_current_a: float | None = None
    last_t: datetime | None = None
    circuits: dict[str, CircuitTotals] = Field(default_factory=dict)


class TelemetrySample(BaseModel):
    """一次采样。`circuits` 是全部 quality=good 的 kW 点（按 `device.point`）。"""

    t: datetime = Field(default_factory=utcnow)
    power_kw: float | None = None
    voltage_v: float | None = None
    current_a: float | None = None
    energy_kwh: float = 0.0
    circuits: dict[str, float] = Field(default_factory=dict)


def _good_numeric(
    shadow: ShadowState,
    device_id: str,
    point: str,
    stale_after: timedelta,
    *,
    now: datetime,
) -> tuple[float, str | None] | None:
    reading = shadow.aged(device_id, point, stale_after, now=now)
    if reading is None or reading.quality is not Quality.GOOD:
        return None
    value = _finite(reading.value)
    if value is None:
        return None
    return value, reading.unit


def _point_name(key: str) -> str:
    return key.rsplit(".", 1)[-1]


def _total_power(circuits: dict[str, float]) -> float | None:
    """从全部 quality=good 的 kW 点里得出总功率。

    契约（按优先级）：
    1. 有精确点名为 `power_total` 的点时，对这些点求和（多个总表按 key
       排序求浮点和，结果确定）；
    2. 否则有后缀 `_power_total` 的总表点（如仓库配置里的
       `power_monitor_power_total`）时，对这些点求和；
    3. 没有总功率点时把所有 kW 点视为分回路求和（单点即该点）；
    4. 没有任何 kW 点返回 `None`。
    """
    if not circuits:
        return None
    exact_keys = [
        key for key in sorted(circuits) if _point_name(key) == "power_total"
    ]
    if exact_keys:
        return math.fsum(circuits[key] for key in exact_keys)
    total_keys = [
        key
        for key in sorted(circuits)
        if _point_name(key).endswith("_power_total")
    ]
    if total_keys:
        return math.fsum(circuits[key] for key in total_keys)
    return math.fsum(circuits[key] for key in sorted(circuits))


class TelemetryStore:
    """把影子状态采样成时间序列，并维护跨重启的累计用电。

    契约：
    - 构造函数读累计行；坏行按从零开始处理并记日志。
    - `record()` 在一个事务里写采样与累计。
    - `recent()` 只查时间索引，不扫描全表历史。
    - `aggregate()` 给会话语义的时间窗汇总（电量增量、峰值、平均功率）。
    """

    def __init__(
        self,
        db: HistoryDatabase,
        *,
        interval_s: float = 5.0,
        retention_days: int = 30,
    ) -> None:
        self.db = db
        self.interval_s = max(interval_s, 0.2)
        self.retention_days = max(retention_days, 1)
        #: 断档判定：错过多轮采样就不再补算。
        self.max_gap_s = max(self.interval_s * 4, 30.0)
        #: 串行化采样写入，避免并发调用重复积分/互相覆盖累计量。
        self._record_lock = threading.Lock()
        self._last_prune = utcnow()
        self._totals = TelemetryTotals()
        #: 累计行是否已成功读取；读取失败时保持 False，下次 record 重试，
        #: 绝不把内存里的 0 写回覆盖数据库里的真实累计。
        self._totals_loaded = self._try_load_totals()
        self._prune_samples()

    @property
    def totals(self) -> TelemetryTotals:
        return self._totals

    # -- 读 ---------------------------------------------------------------- #

    def recent(self, window_s: float = 120.0) -> list[TelemetrySample]:
        cutoff_ms = int((utcnow() - timedelta(seconds=max(window_s, 1.0))).timestamp() * 1000)
        return self.series(since_ms=cutoff_ms)

    def series(
        self,
        *,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = 2000,
    ) -> list[TelemetrySample]:
        """按时间升序返回采样；`limit` 取**最近**的 N 条。"""
        clauses: list[str] = []
        params: list[Any] = []
        if since_ms is not None:
            clauses.append("t_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("t_ms <= ?")
            params.append(until_ms)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(limit, 1))
        try:
            with self.db.connect() as conn:
                # where 只由本方法的常量条件（t_ms 比较）拼接，值全走 ? 参数化。
                rows = conn.execute(
                    "SELECT * FROM (SELECT * FROM telemetry_samples"  # nosec
                    f"{where} ORDER BY t_ms DESC, id DESC LIMIT ?)"
                    " ORDER BY t_ms ASC, id ASC",
                    params,
                ).fetchall()
        except HistoryError as exc:
            logger.warning("用电历史读取失败：%s", exc)
            return []
        samples: list[TelemetrySample] = []
        for row in rows:
            try:
                samples.append(self._sample_from_row(row))
            except (TypeError, ValueError) as exc:
                logger.warning("用电采样行损坏，已跳过：%s", exc)
        return samples

    def aggregate(
        self,
        *,
        since_ms: int | None = None,
        until_ms: int | None = None,
    ) -> dict[str, Any]:
        """时间窗内的观测汇总。

        电量按窗口内相邻采样（`t_ms, id` 顺序）的正向增量求和：累计量被
        重置（损坏回退、手工改小）时，重置前的旧采样不会把后面的新采样
        抬成一次性大跳变。
        """
        clauses: list[str] = []
        params: list[Any] = []
        if since_ms is not None:
            clauses.append("t_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("t_ms <= ?")
            params.append(until_ms)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with self.db.connect() as conn:
                # 同上：SQL 文本只有常量，外部输入不进入拼接。
                row = conn.execute(
                    "SELECT COUNT(*) AS n, MIN(t_ms) AS first_ms, MAX(t_ms) AS last_ms,"  # nosec
                    " MAX(power_kw) AS peak_kw, AVG(power_kw) AS avg_kw"
                    f" FROM telemetry_samples{where}",
                    params,
                ).fetchone()
                # 同上：SQL 文本只有常量片段，值全走 ? 参数化。
                energy_row = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN diff > 0 THEN diff ELSE 0 END), 0.0)"  # nosec
                    " AS energy_kwh FROM (SELECT energy_kwh - LAG(energy_kwh)"
                    " OVER (ORDER BY t_ms, id) AS diff"
                    f" FROM telemetry_samples{where})",
                    params,
                ).fetchone()
                # 同上：SQL 文本只有常量片段，值全走 ? 参数化。
                peak = conn.execute(
                    "SELECT t_iso, power_kw FROM telemetry_samples"  # nosec
                    f"{where + ' AND' if where else ' WHERE'} power_kw IS NOT NULL"
                    " ORDER BY power_kw DESC LIMIT 1",
                    params,
                ).fetchone()
        except HistoryError as exc:
            logger.warning("用电汇总失败：%s", exc)
            return {
                "samples": 0,
                "energy_kwh": 0.0,
                "peak_kw": None,
                "peak_at": None,
                "average_kw": None,
                "first_t": None,
                "last_t": None,
            }
        count = int(row["n"] or 0)
        energy = float(energy_row["energy_kwh"] or 0.0) if count else 0.0
        return {
            "samples": count,
            "energy_kwh": round(energy, 6),
            "peak_kw": row["peak_kw"],
            "peak_at": peak["t_iso"] if peak is not None else None,
            "average_kw": (
                round(float(row["avg_kw"]), 4) if row["avg_kw"] is not None else None
            ),
            "first_t": (
                datetime.fromtimestamp(int(row["first_ms"]) / 1000, UTC).isoformat()
                if count
                else None
            ),
            "last_t": (
                datetime.fromtimestamp(int(row["last_ms"]) / 1000, UTC).isoformat()
                if count
                else None
            ),
        }

    @staticmethod
    def _sample_from_row(row: sqlite3.Row) -> TelemetrySample:
        try:
            circuits = json.loads(row["circuits"])
        except (TypeError, ValueError):
            circuits = {}
        return TelemetrySample(
            t=_parse_iso(row["t_iso"]),
            power_kw=row["power_kw"],
            voltage_v=row["voltage_v"],
            current_a=row["current_a"],
            energy_kwh=row["energy_kwh"],
            circuits={str(key): float(value) for key, value in circuits.items()}
            if isinstance(circuits, dict)
            else {},
        )

    # -- 写 ---------------------------------------------------------------- #

    def record(
        self,
        shadow: ShadowState,
        registry: DeviceRegistry,
        *,
        now: datetime | None = None,
    ) -> TelemetrySample:
        """从影子状态取一次快照并落盘。返回本次样本（含累计电量）。

        累计量先在副本上推进，与样本在同一事务里提交成功后才替换内存状态：
        落盘失败时内存累计量保持不变，不会领先数据库。
        """
        now = now or utcnow()
        with self._record_lock:
            if not self._totals_loaded and not self._try_load_totals():
                raise HistoryError("累计用电尚未成功读取，跳过本次采样以免覆盖累计")
            circuits: dict[str, float] = {}
            voltage: float | None = None
            current: float | None = None
            for device in registry.all():
                for spec in device.profile.points.values():
                    item = _good_numeric(
                        shadow, device.id, spec.name, spec.stale_after, now=now
                    )
                    if item is None:
                        continue
                    value, unit = item
                    if unit == "kW":
                        circuits[f"{device.id}.{spec.name}"] = value
                    elif unit == "V" and voltage is None:
                        voltage = value
                    elif unit == "A" and current is None:
                        current = value

            power = _total_power(circuits)

            totals = self._totals.model_copy(deep=True)
            seconds = (
                (now - totals.last_t).total_seconds()
                if totals.last_t is not None
                else 0.0
            )
            totals.energy_kwh += _integrate(
                totals.last_power_kw, power, seconds, self.max_gap_s
            )
            if power is not None and (
                totals.peak_kw is None or power > totals.peak_kw
            ):
                totals.peak_kw = power
                totals.peak_at = now
            for key, value in circuits.items():
                circuit = totals.circuits.setdefault(key, CircuitTotals())
                # 每个回路用自己上一次有读数的时刻算间隔：某个回路缺读数时
                # 不能用其它回路的采样时刻前推它的 last_t，否则断档保护失效。
                circuit_seconds = (
                    (now - circuit.last_t).total_seconds()
                    if circuit.last_t is not None
                    else 0.0
                )
                circuit.energy_kwh += _integrate(
                    circuit.last_kw, value, circuit_seconds, self.max_gap_s
                )
                circuit.last_kw = value
                circuit.last_t = now
                if circuit.peak_kw is None or value > circuit.peak_kw:
                    circuit.peak_kw = value
                    circuit.peak_at = now
            totals.last_power_kw = power
            totals.last_voltage_v = (
                voltage if voltage is not None else totals.last_voltage_v
            )
            totals.last_current_a = (
                current if current is not None else totals.last_current_a
            )
            totals.last_t = now

            sample = TelemetrySample(
                t=now,
                power_kw=power,
                voltage_v=voltage,
                current_a=current,
                energy_kwh=totals.energy_kwh,
                circuits=circuits,
            )
            with self.db.connect() as conn:
                self._insert(conn, sample)
                self._write_totals(conn, totals)
            self._totals = totals
            self._maybe_prune(now)
            return sample

    def _insert(self, conn: sqlite3.Connection, sample: TelemetrySample) -> None:
        conn.execute(
            "INSERT INTO telemetry_samples"
            " (t_ms, t_iso, power_kw, voltage_v, current_a, energy_kwh, circuits)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(sample.t.timestamp() * 1000),
                _iso(sample.t),
                sample.power_kw,
                sample.voltage_v,
                sample.current_a,
                sample.energy_kwh,
                json.dumps(
                    _json_safe(sample.circuits),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ),
            ),
        )

    def _try_load_totals(self) -> bool:
        """尝试读取累计行；数据库暂时不可读返回 False，不覆盖已持久化累计。"""
        try:
            loaded = self._load_totals()
        except HistoryError as exc:
            logger.warning("累计用电读取失败，暂不覆盖持久化累计：%s", exc)
            return False
        self._totals = loaded
        return True

    def _load_totals(self) -> TelemetryTotals:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM telemetry_totals WHERE id = 1"
            ).fetchone()
        if row is None:
            return TelemetryTotals()
        try:
            raw = json.loads(row["circuits"])
        except (TypeError, ValueError):
            raw = {}
        circuits: dict[str, CircuitTotals] = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                try:
                    circuits[str(key)] = CircuitTotals.model_validate(value)
                except (TypeError, ValueError):
                    continue
        try:
            energy = float(row["energy_kwh"] or 0.0)
            if not math.isfinite(energy):
                raise ValueError("energy_kwh 不是有限数")
            peak_kw = row["peak_kw"]
            if peak_kw is not None and not math.isfinite(float(peak_kw)):
                raise ValueError("peak_kw 不是有限数")
            for label in ("last_power_kw", "last_voltage_v", "last_current_a"):
                if row[label] is not None and not math.isfinite(float(row[label])):
                    raise ValueError(f"{label} 不是有限数")
            return TelemetryTotals(
                energy_kwh=energy,
                peak_kw=peak_kw,
                peak_at=_parse_iso(row["peak_at"]) if row["peak_at"] else None,
                last_power_kw=row["last_power_kw"],
                last_voltage_v=row["last_voltage_v"],
                last_current_a=row["last_current_a"],
                last_t=_parse_iso(row["last_t"]) if row["last_t"] else None,
                circuits=circuits,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            logger.warning("累计用电行损坏，从零开始：%s", exc)
            return TelemetryTotals()

    def _write_totals(
        self, conn: sqlite3.Connection, totals: TelemetryTotals | None = None
    ) -> None:
        totals = totals if totals is not None else self._totals
        conn.execute(
            "UPDATE telemetry_totals SET energy_kwh = ?, peak_kw = ?, peak_at = ?,"
            " last_power_kw = ?, last_voltage_v = ?, last_current_a = ?, last_t = ?,"
            " circuits = ? WHERE id = 1",
            (
                totals.energy_kwh,
                totals.peak_kw,
                _iso(totals.peak_at) if totals.peak_at else None,
                totals.last_power_kw,
                totals.last_voltage_v,
                totals.last_current_a,
                _iso(totals.last_t) if totals.last_t else None,
                json.dumps(
                    _json_safe(
                        {
                            key: value.model_dump(mode="json")
                            for key, value in totals.circuits.items()
                        }
                    ),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ),
            ),
        )

    def _maybe_prune(self, now: datetime) -> None:
        """周期性清理过期采样（默认每 6 小时一次），避免长期运行服务无界增长。"""
        if now - self._last_prune < timedelta(hours=6):
            return
        self._last_prune = now
        self._prune_samples(now=now)

    def _prune_samples(self, *, now: datetime | None = None) -> None:
        reference = (now or utcnow()).astimezone(UTC)
        cutoff_ms = int(
            (
                reference.replace(hour=0, minute=0, second=0, microsecond=0)
                - timedelta(days=self.retention_days)
            ).timestamp()
            * 1000
        )
        try:
            with self.db.connect() as conn:
                conn.execute(
                    "DELETE FROM telemetry_samples WHERE t_ms < ?", (cutoff_ms,)
                )
        except HistoryError as exc:
            logger.warning("清理过期采样失败：%s", exc)


# --------------------------------------------------------------------------- #
# 组合
# --------------------------------------------------------------------------- #


class HistoryStore:
    """对话与用电历史的根。

    目录布局：

    ```
    history/
      history.db        # SQLite：会话、消息、采样、累计、修改事件
      history.db-wal    # SQLite WAL（运行时存在）
    ```
    """

    def __init__(
        self,
        root: str | Path,
        *,
        chat_keep: int = 100,
        sample_interval_s: float = 5.0,
        retention_days: int = 30,
        events_keep: int = DEFAULT_HISTORY_EVENTS_KEEP,
        events_retention_days: int = DEFAULT_HISTORY_EVENTS_RETENTION_DAYS,
    ) -> None:
        self.root = Path(root)
        self.db = HistoryDatabase(
            self.root / DB_FILENAME,
            events_keep=events_keep,
            events_retention_days=events_retention_days,
        )
        self.chats = ChatStore(self.db, keep=chat_keep)
        self.telemetry = TelemetryStore(
            self.db,
            interval_s=sample_interval_s,
            retention_days=retention_days,
        )
        #: 给 Skill 用的收窄入口：没有原始连接、没有采样写入。
        self.catalog: HistoryCatalog = HistoryCatalog(self)

    @property
    def db_path(self) -> Path:
        return self.db.path

    def log_change(
        self,
        *,
        actor: str,
        action: str,
        target: str,
        detail: str = "",
    ) -> None:
        """记录一次历史数据修改（供 SQL 控制台等人工路径使用）。"""
        with self.db.connect() as conn:
            self.db.log_event(
                conn,
                actor=actor,
                action=action,
                target=target,
                detail=detail[:1000],
            )


class HistoryCatalog:
    """Skill 能触达的历史能力面。

    刻意**不**暴露 `HistoryStore.db` / `TelemetryStore.record`：Skill 拿不到
    任意 SQL 或改写测量数据的入口，这与设备的 `DeviceCatalog` 是同一条思路。
    人工 SQL 控制台走 `/api/history/sql`，不经过这里。
    """

    def __init__(self, store: HistoryStore) -> None:
        self._store = store

    def list_sessions(self, limit: int = 30) -> list[ChatSessionSummary]:
        return self._store.chats.list_sessions(limit)

    def load_session(self, session_id: str) -> ChatSessionView | None:
        record = self._store.chats.load(session_id)
        if record is None:
            return None
        return ChatSessionView.model_validate(
            record.model_dump(exclude={"transcript"})
        )

    def rename_session(
        self, session_id: str, title: str, *, actor: str
    ) -> ChatSessionSummary | None:
        return self._store.chats.rename(session_id, title, actor=actor)

    def delete_session(self, session_id: str, *, actor: str) -> bool:
        return self._store.chats.delete(session_id, actor=actor)

    def energy_totals(self) -> TelemetryTotals:
        return self._store.telemetry.totals

    def energy_aggregate(
        self,
        *,
        since_ms: int | None = None,
        until_ms: int | None = None,
    ) -> dict[str, Any]:
        return self._store.telemetry.aggregate(since_ms=since_ms, until_ms=until_ms)

    def energy_series(
        self,
        *,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = 2000,
    ) -> list[TelemetrySample]:
        return self._store.telemetry.series(
            since_ms=since_ms, until_ms=until_ms, limit=limit
        )
