"""Skill 契约。

Skill 是**代码定义的**富操作，不是模型临时拼装的寄存器写入。
它是模型能看到的全部世界：模型不知道设备地址、不知道传输层、不知道量程。

设计约束（见 `CLAUDE.md` 与 `docs/skill-spec.md`）：
- Skill 只认**领域参数**（信号名、百分比），`(device, point)` 由
  `DeviceResolver` 解析——Skill 自己不拼设备地址。
- `run()` 只能通过 `ctx.gateway` 读写。
- 业务失败用 `SkillResult(ok=False)` 表达，不抛异常。
- 不思考、不调 LLM。Skill 必须是确定性的。
"""

from __future__ import annotations

import asyncio
import math
import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel

from switchboard.devices.device import Device
from switchboard.devices.profile import DeviceProfile, PointSpec
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver
from switchboard.gateway import CommandGateway
from switchboard.history import HistoryCatalog
from switchboard.models import (
    CommandReceipt,
    DeviceCommand,
    PointReading,
    ReceiptStatus,
    RiskLevel,
    SceneConfig,
    SkillResult,
    new_id,
)
from switchboard.state.shadow import ShadowState

if TYPE_CHECKING:
    from switchboard.scheduling.store import ScheduleStore
    from switchboard.skills.registry import SkillRegistry
    from switchboard.weather.service import WeatherService

#: Agent/Skill 写入被最小变位间隔拒绝时，在本次工具调用内最多等待这么久再重试一次。
#: 更长的间隔（例如策略配置的分钟级间隔）不等待，直接把拒绝结果如实返回。
MIN_INTERVAL_RETRY_CAP_S = 5.0
_MIN_INTERVAL_WAIT_RE = re.compile(r"需再等\s*([0-9]+(?:\.[0-9]+)?)s")
_RETRY_MARGIN_S = 0.05


def _min_interval_wait_s(receipt: CommandReceipt) -> float | None:
    """从频率拒绝回执解析还需等待的秒数；不可等待/超过上限返回 None。"""
    if receipt.status is not ReceiptStatus.REJECTED:
        return None
    decision = receipt.decision
    text = receipt.detail or (decision.reason if decision is not None else "")
    if "变位过快" not in text and "需再等" not in text:
        return None
    match = _MIN_INTERVAL_WAIT_RE.search(text)
    if match is None:
        return None
    try:
        remaining = float(match.group(1))
    except ValueError:
        return None
    if not math.isfinite(remaining) or remaining < 0:
        return None
    if remaining > MIN_INTERVAL_RETRY_CAP_S:
        return None
    return remaining


def _fresh_command(command: DeviceCommand) -> DeviceCommand:
    """重试时换一个新的 command_id，避免审计里两条记录共用同一个 id。"""
    return command.model_copy(update={"command_id": new_id("cmd")})


@dataclass(frozen=True)
class DeviceView:
    """Skill 能看到的设备。

    只有身份、连接状态与点定义——**没有** `write_point`，也**没有** `transport`。
    这是结构性的收窄：新增/第三方 Skill 拿不到绕过 gateway 的写入口，
    而不是靠约定"不要那么做"。
    """

    id: str
    name: str
    connected: bool
    point_count: int
    #: 私有：调用方只通过 `spec()` / `point_names()` 读点定义。
    _profile: DeviceProfile

    @classmethod
    def from_device(cls, device: Device) -> DeviceView:
        return cls(
            id=device.id,
            name=device.profile.name,
            connected=device.connected,
            point_count=len(device.profile.points),
            _profile=device.profile,
        )

    def spec(self, point: str) -> PointSpec:
        return self._profile.spec(point)

    def point_names(self) -> list[str]:
        return list(self._profile.points)


class DeviceCatalog:
    """只读的设备清单门面。写能力只存在于 `ctx.gateway`。"""

    def __init__(self, registry: DeviceRegistry) -> None:
        self._registry = registry

    def get(self, device_id: str) -> DeviceView:
        return DeviceView.from_device(self._registry.get(device_id))

    def all(self) -> list[DeviceView]:
        return [DeviceView.from_device(device) for device in self._registry.all()]

    def ids(self) -> list[str]:
        return self._registry.ids()

    def __contains__(self, device_id: object) -> bool:
        return device_id in self._registry

    def __len__(self) -> int:
        return len(self._registry)

    def describe(self) -> str:
        """描述里**不含**主机地址/端口/串口号：它们不该进模型上下文。"""
        return "\n\n".join(
            device.profile.describe(include_transport=False) for device in self._registry.all()
        )


class SkillContext:
    """Skill 能触达的能力面。

    刻意**不**提供 `Transport` 或裸 `Device.write_point`——
    Skill 拿不到绕过 gateway 的手段，这是结构性的，不是靠自觉：
    `ctx.registry` 是只读 `DeviceCatalog`，`ctx.resolve()` 返回 `DeviceView`。

    读走 `ctx.read()`，写走 `ctx.gateway`。信号名到设备点的翻译走 `ctx.resolve()`。
    """

    def __init__(
        self,
        gateway: CommandGateway,
        shadow: ShadowState,
        registry: DeviceRegistry,
        resolver: DeviceResolver,
        *,
        scenes: SceneConfig | None = None,
        session_id: str = "local",
        history: HistoryCatalog | None = None,
        weather: WeatherService | None = None,
        schedules: ScheduleStore | None = None,
        skill_registry: SkillRegistry | None = None,
        actor: str | None = None,
        grant_id: str | None = None,
    ) -> None:
        self.gateway = gateway
        self.shadow = shadow
        self._registry = registry
        self.catalog = DeviceCatalog(registry)
        #: 解析器不公开：`DeviceResolver.resolve()` 返回真实 `Device`，
        #: 公开它等于给 Skill 留了一条回到设备对象的旁路。
        self._resolver = resolver
        self.scenes = scenes or SceneConfig()
        self.session_id = session_id
        #: 使用历史（对话/用电）的只读与受控修改入口。不是设备写路径。
        self.history = history
        #: 天气服务只提供外部数值，不碰设备；未配置时为 None。
        self.weather = weather
        #: 定时任务存储；未启用调度器时为 None。
        self.schedules = schedules
        #: 已注册 Skill 清单，供 create_schedule 用目标 Skill 的参数模型做创建时校验。
        self.skill_registry = skill_registry
        #: 调度器执行任务时使用的 actor（如 scheduler:<id>）；Agent 会话不设置。
        self._actor_override = actor
        #: 仅由调度执行器在服务端注入的任务授权 id；Agent 会话永远为 None。
        self._grant_id = grant_id

    @property
    def registry(self) -> DeviceCatalog:
        """只读设备清单。故意不再是 `DeviceRegistry`：防止结构性旁路。"""
        return self.catalog

    @property
    def actor(self) -> str:
        return self._actor_override or f"agent:{self.session_id}"

    async def write(
        self, command: DeviceCommand, *, risk: RiskLevel = RiskLevel.LOW
    ) -> CommandReceipt:
        """经唯一写入口写一个点；任务授权只由服务端上下文透传，模型无法设置。

        若仅因最小变位间隔被拒且剩余等待不超过 `MIN_INTERVAL_RETRY_CAP_S`，
        等待所需间隔后**经网关**重试一次（仍受策略、急停闩锁、回读与审计约束）。
        """
        receipt = await self.gateway.write(command, risk=risk, grant_id=self._grant_id)
        wait = _min_interval_wait_s(receipt)
        if wait is None:
            return receipt
        await asyncio.sleep(wait + _RETRY_MARGIN_S)
        return await self.gateway.write(
            _fresh_command(command), risk=risk, grant_id=self._grant_id
        )

    async def write_many(
        self, commands: Sequence[DeviceCommand], *, risk: RiskLevel = RiskLevel.LOW
    ) -> list[CommandReceipt]:
        """经唯一写入口批量写入；授权语义与频率重试同 `write()`。"""
        batch = list(commands)
        receipts = await self.gateway.write_many(
            batch, risk=risk, grant_id=self._grant_id
        )
        retry_indices = [
            index
            for index, receipt in enumerate(receipts)
            if _min_interval_wait_s(receipt) is not None
        ]
        if not retry_indices:
            return receipts
        waits = [
            _min_interval_wait_s(receipts[index]) or 0.0 for index in retry_indices
        ]
        await asyncio.sleep(max(waits) + _RETRY_MARGIN_S)
        retry_commands = [_fresh_command(batch[index]) for index in retry_indices]
        retried = await self.gateway.write_many(
            retry_commands, risk=risk, grant_id=self._grant_id
        )
        merged = list(receipts)
        for index, receipt in zip(retry_indices, retried, strict=True):
            merged[index] = receipt
        return merged

    def resolve(self, signal: str) -> tuple[DeviceView, PointSpec]:
        """信号名 → `(设备视图, 点定义)`。未定义时抛 `SignalError` 并附可用名字。"""
        device, spec = self._resolver.resolve(signal)
        return DeviceView.from_device(device), spec

    def label(self, signal: str) -> str:
        """信号的人话名字：别名表的 label → 点档案的 label → 信号名本身。"""
        binding = self._resolver.binding(signal)
        _, spec = self._resolver.resolve(signal)
        return binding.label or spec.label or signal

    def signal_catalog(self) -> str:
        """给模型看的信号清单（只读）。"""
        return self._resolver.catalog()

    def signal_names(self) -> list[str]:
        return self._resolver.names()

    def device(self, device_id: str) -> DeviceView:
        return self.catalog.get(device_id)

    async def read(self, device_id: str, point: str) -> PointReading:
        """读取并刷新影子状态。"""
        return await self.gateway.read(device_id, point)

    def cached(self, device_id: str, point: str) -> PointReading | None:
        device = self._registry.get(device_id)
        spec = device.spec(point)
        return self.shadow.aged(device_id, point, spec.stale_after)


ArgsT = TypeVar("ArgsT", bound=BaseModel)
"""Skill 的参数模型类型。子类把它固定成具体模型，`run()` 因此拿得到字段。"""


class Skill(ABC, Generic[ArgsT]):
    """所有 Skill 的基类。

    参数模型是类参数：`class SetSwitchSkill(Skill[SetSwitchArgs])`。
    这样 `run()` 收到的是具体参数类型，而不是 `BaseModel`——类型检查才能看见字段，
    同时 `args_model` 仍然是运行期校验（`model_validate`）的唯一依据。
    """

    #: 工具名，snake_case，全局唯一。
    name: ClassVar[str]
    #: 进模型工具列表的描述。写**何时调用**，不要写实现。
    description: ClassVar[str]
    #: 风险声明。实际判定由策略决定；两者冲突时取更严格的。
    risk: ClassVar[RiskLevel] = RiskLevel.LOW
    #: 参数模型。用于生成 strict JSON Schema。
    args_model: ClassVar[type[ArgsT]]
    #: 是否暴露给模型。`emergency_stop` 是唯一为 False 的。
    exposed: ClassVar[bool] = True

    # -- 工具 schema ------------------------------------------------------- #

    def tool_schema(self) -> dict[str, Any]:
        """导出为 Anthropic 工具定义。

        `strict: True` 要求 `additionalProperties: false` 且所有属性都在
        `required` 里——所以这里把带默认值的字段也补进 required。
        骨架阶段不支持嵌套模型（`$defs` 会被拒），参数一律用扁平标量。
        """
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        schema.pop("$defs", None)
        properties = schema.get("properties", {})
        schema["required"] = list(properties)
        schema["additionalProperties"] = False
        return {
            "name": self.name,
            "description": self.description,
            "strict": True,
            "input_schema": schema,
        }

    # -- 执行 -------------------------------------------------------------- #

    @abstractmethod
    async def run(self, args: ArgsT, ctx: SkillContext) -> SkillResult:
        """执行技能。参数已通过 schema 校验。"""

    # -- 辅助 -------------------------------------------------------------- #

    def require_args(self, args: BaseModel) -> ArgsT:
        """把基类泛化的 args 收窄回具体类型。

        正常情况下 `run()` 已经拿到具体类型，这里只防直接调用（CLI/HTTP 侧构造参数）。
        """
        if not isinstance(args, self.args_model):  # pragma: no cover - 防御性
            raise TypeError(
                f"{self.name} 期望 {self.args_model.__name__}，收到 {type(args).__name__}"
            )
        return args

    def __repr__(self) -> str:
        return f"<Skill {self.name} risk={self.risk.name}>"

    def __str__(self) -> str:
        return self.name


__all__ = ["Skill", "SkillContext"]
