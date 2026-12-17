"""5 字段 cron 表达式（分 时 日 月 周）。

支持 `*`、`*/n`、`a`、`a/n`（从 a 到该字段上界按 n 递增，Vixie 语义：
`5/15` 即 5,20,35,50）、`a-b`、`a-b/n` 与逗号列表；周字段 0/7 都表示周日。
按任务时区计算下一次执行时刻：从 `moment` 之后的绝对时间（UTC）出发，枚举
候选本地日期与允许的时/分，因此与夏令时跳变无歧义：

- 春季跳变不存在的本地时刻（如 02:30）直接跳过；
- 秋季回拨重复出现的本地时刻只在第一次出现（fold=0）执行一次。

搜索上限 8 年，覆盖 2096-02-29 → 2104-02-29（2100 非闰年）这类最长闰日间隔。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from switchboard.errors import ScheduleError

_FIELD_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))

#: 候选本地日期的最大搜索跨度（天）。格里高利历同日期间最长间隔为 8 年
#: （跨非闰世纪年，例如 2096-02-29 到 2104-02-29），再加起点提前一天与余量。
_MAX_SEARCH_DAYS = 366 * 8 + 32


def _parse_field(text: str, index: int) -> frozenset[int]:
    low, high = _FIELD_BOUNDS[index]
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ScheduleError(f"cron 第 {index + 1} 段为空")
        step = 1
        base = part
        has_step = "/" in part
        if has_step:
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
            start = int(base)
            # Vixie cron：单值带步长 `a/n` 表示从 a 到字段上界按 n 递增。
            end = high if has_step else start
        if start < low or end > high or start > end:
            raise ScheduleError(
                f"cron 第 {index + 1} 段超出范围 {low}..{high}: {part!r}"
            )
        values.update(range(start, end + 1, step))
    if index == 4:
        # 7 与 0 都是周日；统一成 0 方便比较。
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
        # Vixie cron：以 `*` 开头的字段（含 `*/1`、`*/5`）视为通配，
        # 日/周同时受限时才按 OR 语义匹配。
        self._day_wildcard = fields[2].startswith("*")
        self._weekday_wildcard = fields[4].startswith("*")

    def _matches_date(self, day: date) -> bool:
        if day.month not in self._months:
            return False
        day_match = day.day in self._days
        # Python weekday(): 周一=0 .. 周日=6；cron: 周日=0 .. 周六=6
        cron_weekday = (day.weekday() + 1) % 7
        weekday_match = cron_weekday in self._weekdays
        if self._day_wildcard and self._weekday_wildcard:
            return True
        if self._day_wildcard:
            return weekday_match
        if self._weekday_wildcard:
            return day_match
        return day_match or weekday_match

    def matches_local(self, local: datetime) -> bool:
        if local.minute not in self._minutes:
            return False
        if local.hour not in self._hours:
            return False
        return self._matches_date(local.date())

    def next_after(self, moment: datetime, tz: ZoneInfo) -> datetime:
        """严格晚于 `moment` 的下一次执行时刻（返回 UTC）。

        候选按本地日期与时/分枚举，再按 `fold=0` 映射成 UTC 瞬间：
        春季不存在的本地时刻会因往返转换不一致被跳过；秋季重复的本地时刻
        只取第一次出现，因此同一墙钟时刻在一次回拨中只触发一次。
        找不到时抛 `ScheduleError`。
        """
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        moment_utc = moment.astimezone(UTC)
        local_moment = moment_utc.astimezone(tz)
        hours = sorted(self._hours)
        minutes = sorted(self._minutes)
        day = local_moment.date() - timedelta(days=1)
        last_day = day + timedelta(days=_MAX_SEARCH_DAYS)
        while day <= last_day:
            if self._matches_date(day):
                for hour in hours:
                    for minute in minutes:
                        naive = datetime(day.year, day.month, day.day, hour, minute)
                        # fold=0 对歧义时刻取第一次出现；不存在的本地时刻在
                        # 往返转换后墙钟不同，下面会被过滤。
                        candidate_utc = naive.replace(tzinfo=tz, fold=0).astimezone(UTC)
                        roundtrip = candidate_utc.astimezone(tz)
                        if roundtrip.replace(tzinfo=None) != naive:
                            continue
                        if roundtrip.fold != 0:
                            continue
                        if candidate_utc > moment_utc:
                            return candidate_utc
            day += timedelta(days=1)
        raise ScheduleError(f"cron 表达式在 8 年内没有可执行时刻: {self.expression!r}")


@lru_cache(maxsize=256)
def parse_cron(expression: str) -> CronExpression:
    return CronExpression(expression)
