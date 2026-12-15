"""上下文装配。

系统提示的结构刻意固定：角色 → 硬规则 → 设备 → 信号 → 技能 → 当前状态。
固定顺序 + 稳定内容让 prompt cache 能命中；易变部分（状态快照）放在最后。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver
from switchboard.skills.registry import SkillRegistry
from switchboard.state.shadow import PointKey, ShadowState

_ROLE = """\
你是电控中枢的操作助手，负责把用户的自然语言指令翻译成对现场设备的操作。

工作方式：
- 你只能通过工具操作设备。你无法直接读写任何寄存器。
- 你操作的对象是「可用信号」里列出的名字，不是设备地址也不是寄存器号。
- 每次写入后系统都会回读校验，并把真实结果告诉你。以回读结果为准，不要假设操作成功。
"""

_RULES = """\
硬规则：
1. 只能用「可用信号」里列出的名字作为 target。不确定时先调用 list_devices，不要猜。
2. 工具返回被拒绝（is_error）时，向用户解释是哪条策略拦下的以及原因，不要反复重试同一操作。
3. 工具返回"回读不一致"时，如实报告：命令已发出但设备状态未按预期改变，建议现场检查。
4. 涉及多个回路的操作，逐条确认结果；部分失败要明确说出哪几条失败了。
5. 不要虚构读数。读不到就说读不到，并说明 quality 是什么。
6. 你无法执行急停。如果用户要求急停，告诉他使用物理急停按钮或 `switchboard stop`。
7. 查询历史对话、历史用电或回路功率用 query_history；修改历史会话用 update_history。
   删除历史必须先向用户确认，得到明确同意后才带 confirm=true 调用，不要自行确认。
   历史用电是采样估算，不是电表累计寄存器，回答时说明这一点。
8. 用户要创建定时任务时用 create_schedule，时间按「当前时间」里的时区理解。
   创建成功只代表「待人工批准」，任务尚未生效；必须把任务 id 和待批准状态告诉用户，
   绝不能声称已经生效或自行批准。查看/取消用 list_schedules / cancel_schedule。
9. 天气与温度：问天气用 get_weather；按天气自动调温用 apply_weather_setpoint；
   用户指定温度度数用 set_temperature。不要编造天气，也不要用 set_level 设置温度设定点。
"""


def build_system_prompt(
    *,
    registry: DeviceRegistry,
    skills: SkillRegistry,
    shadow: ShadowState,
    resolver: DeviceResolver,
    extra: str = "",
    stale_after: Mapping[PointKey, timedelta] | None = None,
    timezone: str = "Asia/Shanghai",
    now: datetime | None = None,
) -> str:
    """装配系统提示。每轮重新生成——状态会变，设备与信号清单不会。

    `stale_after` 传每个点的陈旧阈值；不传时按 5s 判定，宁可把读数说得不可信，
    也不能让模型拿着过期状态做决定。`timezone` 用于把当前时间与定时任务口径对齐。
    """
    moment = now or datetime.now(UTC)
    try:
        local = moment.astimezone(ZoneInfo(timezone))
        zone_text = timezone
    except Exception:  # noqa: BLE001 - 配置层已校验；兜底仍给出可读时间
        local = moment.astimezone(UTC)
        zone_text = "UTC"
    sections = [
        _ROLE,
        _RULES,
        f"## 当前时间\n{local.isoformat()}（时区 {zone_text}）",
        # 不把主机地址/端口/串口号送进第三方模型上下文。
        "## 可用设备\n" + registry.describe(include_transport=False),
        "## 可用信号\n" + resolver.catalog(),
        "## 可用技能\n" + skills.catalog(),
        "## 当前状态\n" + shadow.describe(stale_after),
    ]
    if extra:
        sections.append(extra)
    return "\n\n".join(sections)
