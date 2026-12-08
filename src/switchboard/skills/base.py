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

from abc import ABC, abstractmethod
from typing import Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel

from switchboard.devices.device import Device
from switchboard.devices.profile import PointSpec
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver
from switchboard.gateway import CommandGateway
from switchboard.models import PointReading, RiskLevel, SceneConfig, SkillResult
from switchboard.state.shadow import ShadowState


class SkillContext:
    """Skill 能触达的能力面。

    刻意**不**提供 `Transport` 或裸 `Device.write_point`——
    Skill 拿不到绕过 gateway 的手段，这是结构性的，不是靠自觉。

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
    ) -> None:
        self.gateway = gateway
        self.shadow = shadow
        self.registry = registry
        self.resolver = resolver
        self.scenes = scenes or SceneConfig()
        self.session_id = session_id

    @property
    def actor(self) -> str:
        return f"agent:{self.session_id}"

    def resolve(self, signal: str) -> tuple[Device, PointSpec]:
        """信号名 → `(设备, 点定义)`。未定义时抛 `SignalError` 并附可用名字。"""
        return self.resolver.resolve(signal)

    def label(self, signal: str) -> str:
        """信号的人话名字：别名表的 label → 点档案的 label → 信号名本身。"""
        binding = self.resolver.binding(signal)
        _, spec = self.resolver.resolve(signal)
        return binding.label or spec.label or signal

    def device(self, device_id: str) -> Device:
        return self.registry.get(device_id)

    async def read(self, device_id: str, point: str) -> PointReading:
        """读取并刷新影子状态。"""
        return await self.gateway.read(device_id, point)

    def cached(self, device_id: str, point: str) -> PointReading | None:
        device = self.registry.get(device_id)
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
