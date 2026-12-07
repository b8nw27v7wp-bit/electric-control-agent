"""传输层契约。

这一层的边界极其明确：**只认 16 位寄存器的读写**。
不知道"三号回路"是什么，不知道 kW，不知道量程。
换协议（Modbus → OPC UA / KNX）只替换这一层，上面的所有代码不动。
"""

from __future__ import annotations

from typing import Protocol, Self, runtime_checkable

from pydantic import BaseModel, Field, model_validator

from switchboard.models import PointKind, PointValue, TransportKind


class TransportConfig(BaseModel):
    """设备档案里 `transport:` 段的模型。

    一个模型承载三种传输形态的字段，因为它们在 YAML 里是同一块；
    装载期按 `kind` 校验必填项。
    """

    model_config = {"frozen": True}

    kind: TransportKind

    # --- Modbus TCP ---
    host: str | None = None
    port: int | None = None

    # --- Modbus RTU ---
    serial_port: str | None = Field(
        default=None,
        description="串口，如 COM3 或 /dev/ttyUSB0。YAML 里写 `port`，装载时映射过来。",
    )
    baudrate: int = 9600
    bytesize: int = 8
    parity: str = "N"
    stopbits: int = 1

    # --- 公共 ---
    unit_id: int = 1
    timeout_s: float = 1.0
    retries: int = Field(default=1, ge=0, le=3, description="仅传输层重试，不重放业务命令")

    # --- Mock ---
    initial: dict[str, PointValue] = Field(
        default_factory=dict,
        description="仅 mock：点名 → 开机初值",
    )

    @model_validator(mode="after")
    def _check_required(self) -> Self:
        if self.kind is TransportKind.MODBUS_TCP and not (self.host and self.port):
            raise ValueError("modbus_tcp 必须提供 host 与 port")
        if self.kind is TransportKind.MODBUS_RTU and not self.serial_port:
            raise ValueError("modbus_rtu 必须提供串口（YAML 里的 port）")
        return self

    def describe(self) -> str:
        """一行人类可读描述，进审计日志。"""
        if self.kind is TransportKind.MODBUS_TCP:
            return f"modbus_tcp {self.host}:{self.port} unit={self.unit_id}"
        if self.kind is TransportKind.MODBUS_RTU:
            return (
                f"modbus_rtu {self.serial_port}@{self.baudrate}"
                f" {self.bytesize}{self.parity}{self.stopbits} unit={self.unit_id}"
            )
        return "mock"


@runtime_checkable
class Transport(Protocol):
    """总线读写。所有方法都是异步的，实现内部不得阻塞事件循环。"""

    @property
    def config(self) -> TransportConfig: ...

    @property
    def connected(self) -> bool: ...

    async def connect(self) -> None:
        """建立连接。已连接时应幂等返回。失败抛 `TransportUnavailable`。"""
        ...

    async def close(self) -> None:
        """关闭连接。未连接时应幂等返回。"""
        ...

    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        """读 `count` 个单元，返回原始 16 位字。

        - 位区（coil / discrete_input）：返回 `[0]` 或 `[1]` 这样的 0/1 列表，
          `count` 为位数量。
        - 寄存器区：返回 `count` 个 0..65535 的整数。

        失败抛 `TransportError` 的子类。**不要返回空列表或默认值**——
        读失败必须是显式的。
        """
        ...

    async def write(self, kind: PointKind, address: int, values: list[int]) -> None:
        """写入原始值。

        只写区调用视为编程错误（抛 `ValueError`）。
        传输失败抛 `TransportError`；从站异常码抛 `ProtocolError`。
        """
        ...


class TransportFactory(Protocol):
    """按配置构造传输层。测试里可以整体替换成 mock。"""

    def __call__(self, config: TransportConfig) -> Transport: ...


@runtime_checkable
class Seedable(Protocol):
    """可预置初值的传输层（目前只有 mock）。

    设备档案里的 `transport.initial` 通过它生效。
    真实硬件不需要这个——上电状态由现场决定，不是我们说了算。
    """

    def seed_words(self, kind: PointKind, address: int, words: list[int]) -> None: ...
