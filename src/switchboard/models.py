"""核心领域模型。

这里定义的是跨层共享的数据契约。任何一层新增的"东西"如果是别的层也要看见的，
就应该在这里有一个模型，而不是散在各自的模块里。
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from enum import IntEnum, StrEnum
from typing import Any, Final
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: 设备点的工程值。bool 用于位点，int/float 用于寄存器点。
PointValue = bool | int | float


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def finite_or_none(value: PointValue | None) -> PointValue | None:
    """JSON 安全化：NaN/Inf 不能进入响应或审计 JSON。

    严格 JSON（`allow_nan=False`）遇到 NaN 会直接抛错；而 Python 的
    `json.dumps` 会写出非法字面量 `NaN`。两者都不可接受——读数不可信时
    用 `None` 表示"没有可用数值"，quality/detail 负责说明原因。
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


# --------------------------------------------------------------------------- #
# 设备与点
# --------------------------------------------------------------------------- #


class PointKind(StrEnum):
    """Modbus 的四类数据区。"""

    COIL = "coil"
    DISCRETE_INPUT = "discrete_input"
    HOLDING_REGISTER = "holding_register"
    INPUT_REGISTER = "input_register"

    @property
    def is_bit(self) -> bool:
        return self in (PointKind.COIL, PointKind.DISCRETE_INPUT)

    @property
    def default_writable(self) -> bool:
        """协议层面默认可写性。只读区不允许被档案改成可写。"""
        return self in (PointKind.COIL, PointKind.HOLDING_REGISTER)


class DataType(StrEnum):
    """寄存器字如何解释成 Python 值。"""

    BOOL = "bool"
    INT16 = "int16"
    UINT16 = "uint16"
    INT32 = "int32"
    UINT32 = "uint32"
    FLOAT32 = "float32"

    @property
    def register_count(self) -> int:
        """该类型占用多少个 16 位寄存器。位点固定按 1 计。"""
        return 2 if self in (DataType.INT32, DataType.UINT32, DataType.FLOAT32) else 1


class WordOrder(StrEnum):
    """32 位值在两个字里的排列顺序。

    Modbus 每个寄存器内部永远是高字节在前（big-endian），厂家分歧只在于
    **哪个字是高字**。`big` 是多数设备与 Modbus 规范示例的顺序；
    `little` 用于高低字互换的设备。方向写错的表现是读数差几个数量级，
    而不是通信失败——所以它必须能在档案里显式声明，不能靠猜。
    """

    BIG = "big"
    LITTLE = "little"


class TransportKind(StrEnum):
    MODBUS_TCP = "modbus_tcp"
    MODBUS_RTU = "modbus_rtu"
    MOCK = "mock"


class Quality(StrEnum):
    """读数的可信度。进 LLM 上下文的每个数值都必须带它。"""

    GOOD = "good"
    STALE = "stale"
    ERROR = "error"


# --------------------------------------------------------------------------- #
# 风险等级
# --------------------------------------------------------------------------- #


class RiskLevel(IntEnum):
    """操作风险。数值可直接比较，便于策略里写 `>=`。"""

    READ = 0
    LOW = 1
    MEDIUM = 2
    HIGH = 3

    @property
    def label(self) -> str:
        return {
            RiskLevel.READ: "只读",
            RiskLevel.LOW: "低风险",
            RiskLevel.MEDIUM: "中风险",
            RiskLevel.HIGH: "高风险",
        }[self]


# --------------------------------------------------------------------------- #
# 读数
# --------------------------------------------------------------------------- #


class PointReading(BaseModel):
    """某设备某点的一次读数。"""

    model_config = ConfigDict(frozen=True)

    device_id: str
    point: str
    value: PointValue
    unit: str | None = None
    read_at: datetime = Field(default_factory=utcnow)
    #: 单调时钟读数时刻（`time.monotonic()`），只在本进程内使用，不序列化。
    #: 陈旧判定用它：墙钟（`read_at`）会被 NTP 步进/VM 快照恢复拉回过去或未来，
    #: 让旧读数看起来"刚刚读到"或"永远新鲜"。`read_at` 仍然是给人/审计看的时间。
    read_mono: float | None = Field(default=None, exclude=True)
    quality: Quality = Quality.GOOD
    raw: list[int] | None = Field(default=None, description="原始寄存器字，排查用")
    error: str | None = Field(
        default=None,
        description=(
            "quality=error 时的异常类型名（如 ProtocolError）。后台刷新据此区分"
            "点级确定性错误（不整设备退避）与链路级错误"
        ),
    )

    def age(self, now: datetime | None = None) -> timedelta:
        return (now or utcnow()) - self.read_at

    def with_quality(self, quality: Quality) -> PointReading:
        return self.model_copy(update={"quality": quality})


# --------------------------------------------------------------------------- #
# 命令与回执
# --------------------------------------------------------------------------- #


class DeviceCommand(BaseModel):
    """一次单点写入意图。

    这是 agent → 硬件的**唯一**表达形式。构造后不可变：
    命令在流水线上被改写会让审计日志和确认 token 失去意义。

    **急停不是命令的属性。** 跳过互锁/频率/确认是一种授权，不是数据；
    把它放在命令里，任何能构造 `DeviceCommand` 的代码都能伪造。
    急停路径由 `CommandGateway.emergency_stop()` 内部标记（`PolicyContext.
    emergency`），Skill 与第三方代码无法通过这个模型获得它。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: str = Field(default_factory=lambda: new_id("cmd"))
    device_id: str
    point: str
    value: PointValue
    actor: str = Field(description="谁发起的，如 agent:session-7f2a / cli / estop")
    reason: str = Field(default="", description="人类可读的操作理由，进审计日志")
    requested_at: datetime = Field(default_factory=utcnow)

    @field_validator("value", mode="before")
    @classmethod
    def _reject_string_coercion(cls, value: Any) -> Any:
        """拒绝字符串/字节被宽松联合静默转成 bool/int/float。

        `"on"`/`"50"` 这类值从配置或界面漏进来时，必须在构造期报错，
        不能悄悄变成 `True`/`50` 写到硬件上。
        """
        if isinstance(value, (str, bytes, bytearray)):
            raise ValueError(f"value 必须是 bool/int/float，不接受字符串 {value!r}")
        return value

    @field_validator("value")
    @classmethod
    def _finite_value(cls, value: PointValue) -> PointValue:
        """NaN/Inf 与无法表示为有限浮点的大整数都不是可下发的工程值。

        让它进入编码层会在整数点变成 `ValueError`、在 float32 点被原样写进
        寄存器（`0x7FC00000`），两种结果都不可接受。在构造期拒绝。
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"value 必须是有限数值，收到 {value!r}")
            return value
        if isinstance(value, int):
            try:
                numeric = float(value)
            except OverflowError:
                raise ValueError(
                    f"value 超出可表示范围，收到 {value!r}"
                ) from None
            if not math.isfinite(numeric):
                raise ValueError(f"value 超出可表示范围，收到 {value!r}")
            return value
        return value

    def fingerprint(self) -> str:
        """确认 token 的绑定内容。设备、点、值任一变化则 token 失效。

        用 JSON 数组做长度无关的无歧义编码：设备/点名里即使含 `|` 也不会
        与另一组不同名字拼出相同的指纹。
        """
        return json.dumps(
            [self.device_id, self.point, self.value],
            ensure_ascii=False,
            separators=(",", ":"),
        )


class WriteGrant(BaseModel):
    """无人值守任务的写入授权快照（只由网关向调度存储查询）。

    授权只覆盖确认环节：量程、互锁、设备状态、写入间隔仍由策略照常判定。
    确认策略指纹、有效期任一不匹配，网关就按普通写入处理，该确认的操作回到
    `confirm_pending`，绝不自动放行。跨进程的急停代次与撤销状态由签发查询器
    （调度存储）核验——急停代次不匹配时查询器直接不返回授权。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    grant_id: str
    task_id: str
    confirm_policy_hash: str
    estop_generation: int = Field(ge=0)
    expires_at: datetime | None = None
    revoked: bool = False


class PolicyVerdict(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    CONFIRM = "confirm"


class PolicyDecision(BaseModel):
    """策略引擎的判定结果。纯数据，可序列化、可回放。"""

    model_config = ConfigDict(frozen=True)

    verdict: PolicyVerdict
    rule_id: str | None = Field(default=None, description="命中的规则 id")
    reason: str = Field(default="", description="人类可读；同时进审计与 tool_result")
    confirm_token: str | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict is PolicyVerdict.ALLOW

    @classmethod
    def allow(cls, reason: str = "") -> PolicyDecision:
        return cls(verdict=PolicyVerdict.ALLOW, reason=reason)

    @classmethod
    def deny(cls, rule_id: str, reason: str) -> PolicyDecision:
        return cls(verdict=PolicyVerdict.DENY, rule_id=rule_id, reason=reason)

    @classmethod
    def confirm(cls, rule_id: str, reason: str, token: str) -> PolicyDecision:
        return cls(
            verdict=PolicyVerdict.CONFIRM,
            rule_id=rule_id,
            reason=reason,
            confirm_token=token,
        )


class ReceiptStatus(StrEnum):
    """一次写操作的终态。

    `EVENT` 只用于审计里的系统事件（策略重载等），不会出现在
    `CommandReceipt` 中——事件不是一次硬件写操作。
    """

    APPLIED = "applied"
    REJECTED = "rejected"
    CONFIRM_PENDING = "confirm_pending"
    VERIFY_MISMATCH = "verify_mismatch"
    UNVERIFIED = "unverified"
    FAILED = "failed"
    EVENT = "event"


class CommandReceipt(BaseModel):
    """写操作回执。无论成功失败都返回它，不抛异常。"""

    model_config = ConfigDict(frozen=True)

    command_id: str
    status: ReceiptStatus
    device_id: str
    point: str
    requested: PointValue
    prev: PointValue | None = None
    final: PointValue | None = None
    verified: bool | None = None
    decision: PolicyDecision | None = None
    transport: str = Field(default="", description="命中的传输层描述，排查用")
    detail: str = ""
    warning: str = Field(
        default="",
        description=(
            "非致命告警，例如非独占设备上的回读不一致（可能有其他主站并发写入）。"
            "与 detail 分开：告警不改变回执状态，只说明原因可能不在本系统一侧"
        ),
    )
    audit_ok: bool = Field(
        default=True,
        description="审计是否被落盘端接受；False 表示已降级（内存记录仍在）",
    )
    emergency: bool = Field(
        default=False,
        description="是否急停路径；只由 gateway 内部设置，用于审计区分",
    )

    @property
    def ok(self) -> bool:
        return self.status is ReceiptStatus.APPLIED


# --------------------------------------------------------------------------- #
# Skill
# --------------------------------------------------------------------------- #


class SkillResult(BaseModel):
    """Skill 执行结果。

    `summary` 是给模型看的一句话，必须包含回读确认与部分失败信息。
    """

    ok: bool
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    receipts: list[CommandReceipt] = Field(default_factory=list)

    @classmethod
    def success(
        cls,
        summary: str,
        *,
        data: dict[str, Any] | None = None,
        receipts: list[CommandReceipt] | None = None,
    ) -> SkillResult:
        return cls(ok=True, summary=summary, data=data or {}, receipts=receipts or [])

    @classmethod
    def failure(cls, summary: str, *, data: dict[str, Any] | None = None) -> SkillResult:
        return cls(ok=False, summary=summary, data=data or {})


#: 判定顺序里用到的常量，供文档与实现保持一致。
POLICY_ORDER: Final[tuple[str, ...]] = (
    "static",
    "range",
    "device_state",
    "interlock",
    "min_interval",
    "batch_size",
    "confirm",
)


# --------------------------------------------------------------------------- #
# 场景
# --------------------------------------------------------------------------- #


class SceneStep(BaseModel):
    """场景里的一步：按信号名设置开关状态或百分比。

    只认信号名，不认设备地址；`(device, point)` 由 `DeviceResolver` 翻译。
    字段用 `state` 而不是 `on`：YAML 1.1 会把裸 `on` 解析成布尔键。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    signal: str
    state: bool | None = None
    percent: float | None = Field(default=None, ge=0, le=100)

    @model_validator(mode="after")
    def _exactly_one(self) -> SceneStep:
        if (self.state is None) == (self.percent is None):
            raise ValueError(
                f"场景步骤 {self.signal!r} 必须且只能指定 state 或 percent 之一"
            )
        return self


class Scene(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = ""
    description: str = ""
    steps: list[SceneStep] = Field(min_length=1)


class SceneConfig(BaseModel):
    """`config/scenes.yaml` 的模型。缺文件时为空。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scenes: dict[str, Scene] = Field(default_factory=dict)

    def names(self) -> list[str]:
        return sorted(self.scenes)

    def get(self, name: str) -> Scene | None:
        return self.scenes.get(name)


# --------------------------------------------------------------------------- #
# 待确认操作
# --------------------------------------------------------------------------- #


class PendingConfirmation(BaseModel):
    """一次等待人工确认的操作。

    **只在服务端/人工界面流转，不进入 tool_result**。
    token 绑定 `设备|点|值`，确认时必须拿同一组值重放。
    """

    model_config = ConfigDict(frozen=True)

    token: str
    command: DeviceCommand
    rule_id: str | None = None
    reason: str = ""

