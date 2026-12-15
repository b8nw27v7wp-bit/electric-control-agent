"""5 字段 cron 表达式（分 时 日 月 周）。

支持 `*`、`*/n`、`a`、`a-b`、`a-b/n` 与逗号列表；周字段 0/7 都表示周日。
按任务时区计算下一次执行时刻。为保持实现可审查、无额外依赖，使用逐分钟搜索，
上限 366 天；亚秒级/夏令时跳变由调用方的时区（默认 Asia/Shanghai）决定。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from switchboard.errors import ScheduleError

_FIELD_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _parse_field(text: str, index: int) -> frozenset[int]:
    low, high = _FIELD_BOUNDS[index]
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ScheduleError(f"cron 第 {index + 1} 段为空")
        step = 1
        base = part
        if "/" in part:
            base, step_text = part.split("/", 1)
            if not step_text.isdigit() or int(step_text) <= 0:
                raise ScheduleError(f"cron 步长非法: {part!r}")
            step = int(step_text)
        if base == "*":
            start, end = low, high
        elif "-" in base:
            left, right = base.split("-", 1)
            if not (left.isdigit() and right.isdigit()):
                raise ScheduleError(f"cron 范围非法: {part!r}")
            start, end = int(left), int(right)
        else:
            if not base.isdigit():
                raise ScheduleError(f"cron 字段非法: {part!r}")
            start = end = int(base)
        if start < low or end > high or start > end:
            raise ScheduleError(
                f"cron 第 {index + 1} 段超出范围 {low}..{high}: {part!r}"
            )
        values.update(range(start, end + 1, step))
    if index == 4:
        # 7 与 0 都是周日；统一成 0 方便与 datetime.weekday() 比较。
        values = {0 if item == 7 else item for item in values}
    return frozenset(values)


class CronExpression:
    """已校验的 5 字段 cron。"""

    def __init__(self, expression: str) -> None:
        fields = expression.split()
        if len(fields) != 5:
            raise ScheduleError(
                f"cron 必须是 5 段（分 时 日 月 周），收到 {len(fields)} 段: {expression!r}"
            )
        self.expression = " ".join(fields)
        self._minutes = _parse_field(fields[0], 0)
        self._hours = _parse_field(fields[1], 1)
        self._days = _parse_field(fields[2], 2)
        self._months = _parse_field(fields[3], 3)
        self._weekdays = _parse_field(fields[4], 4)
        self._day_wildcard = fields[2] == "*"
        self._weekday_wildcard = fields[4] == "*"

    def matches_local(self, local: datetime) -> bool:
        if local.minute not in self._minutes:
            return False
        if local.hour not in self._hours:
            return False
        if local.month not in self._months:
            return False
        day_match = local.day in self._days
        # Python weekday(): 周一=0 .. 周日=6；cron: 周日=0 .. 周六=6
        cron_weekday = (local.weekday() + 1) % 7
        weekday_match = cron_weekday in self._weekdays
        if self._day_wildcard and self._weekday_wildcard:
            return True
        if self._day_wildcard:
            return weekday_match
        if self._weekday_wildcard:
            return day_match
        return day_match or weekday_match

    def next_after(self, moment: datetime, tz: ZoneInfo) -> datetime:
        """严格晚于 `moment` 的下一次执行时刻（返回 UTC）。"""
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        local = moment.astimezone(tz)
        # 从下一分钟整开始搜索；秒/微秒一律舍去并前进一分钟。
        candidate = local.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = candidate + timedelta(days=366)
        while candidate <= limit:
            if self.matches_local(candidate):
                return candidate.astimezone(UTC)
            candidate += timedelta(minutes=1)
        raise ScheduleError(f"cron 表达式在一年内没有可执行时刻: {self.expression!r}")


def parse_cron(expression: str) -> CronExpression:
    return CronExpression(expression)
