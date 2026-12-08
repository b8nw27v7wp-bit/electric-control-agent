"""设备档案：把声明式点表变成可用的编解码器。

这一层是"寄存器字"和"物理世界"的分界线。它负责三件事：
1. 解析点定义（地址、类型、缩放、量程、陈旧阈值）
2. `raw words → 工程值`（decode）
3. `工程值 → raw words`（encode），并在编码**前**做量程检查

为什么不等到硬件拒绝再报错：越界的写入会产生真实的副作用（比如把调光值
写到 200% 会撞上限位），而不只是返回一个错误码。校验必须发生在总线上之前。
"""

from __future__ import annotations

import re
import struct
from datetime import timedelta
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from switchboard.errors import ProfileError
from switchboard.models import DataType, PointKind, PointValue, WordOrder
from switchboard.transport.base import TransportConfig

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}

#: 继电器机械寿命保护的硬下限。低于这个值的 min_interval 在装载期就被拒绝。
MIN_INTERVAL_FLOOR = timedelta(milliseconds=100)


def parse_duration(value: Any) -> timedelta:
    """解析 `'500ms'` / `'5s'` / `'2m'` / `2.5`（秒）。"""
    if isinstance(value, timedelta):
        return value
    if isinstance(value, bool):
        raise ValueError(f"非法时长: {value!r}")
    if isinstance(value, (int, float)):
        return timedelta(seconds=float(value))
    match = _DURATION_RE.match(str(value))
    if not match:
        raise ValueError(f"无法解析时长: {value!r}（示例: '500ms' / '5s' / '2m'）")
    number, unit = match.groups()
    return timedelta(seconds=float(number) * _UNIT_SECONDS[unit or "s"])


def _to_signed(word: int, bits: int) -> int:
    word &= (1 << bits) - 1
    return word - (1 << bits) if word >= (1 << (bits - 1)) else word


def _order_words(first: int, second: int, order: WordOrder) -> tuple[int, int]:
    """把总线上的两个字规范成 `(高字, 低字)`。"""
    return (first, second) if order is WordOrder.BIG else (second, first)


class PointSpec(BaseModel):
    """一个设备点的完整定义。"""

    model_config = ConfigDict(frozen=True)

    name: str = ""
    kind: PointKind
    address: int = Field(ge=0)

    dtype: DataType = DataType.BOOL
    label: str | None = None
    unit: str | None = None

    writable: bool | None = Field(
        default=None,
        description="None 表示按 kind 的协议默认可写性；只读区不允许设 true",
    )

    scale: float = 1.0
    offset: float = 0.0

    min_value: float | None = None
    max_value: float | None = None

    emergency_value: PointValue | None = Field(
        default=None,
        description=(
            "急停时写入的目标值。留空按类型取安全值：开关点 False，"
            "模拟量取 min_value（未配置则 0）"
        ),
    )
    emergency_stop: bool = Field(
        default=True,
        description="是否纳入急停范围。false 表示急停不碰这个点（如保持型设定值）",
    )

    stale_after: timedelta = Field(default=timedelta(seconds=5))
    min_interval: timedelta = Field(
        default=MIN_INTERVAL_FLOOR,
        description="同点两次写入的最小间隔，保护继电器与执行机构",
    )

    # -- 解析与校验 -------------------------------------------------------- #

    @field_validator("stale_after", "min_interval", mode="before")
    @classmethod
    def _coerce_duration(cls, value: Any) -> Any:
        return parse_duration(value) if isinstance(value, (str, int, float)) else value

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        if self.kind.is_bit and self.dtype is not DataType.BOOL:
            raise ValueError(f"{self.name}: 位区点必须使用 dtype=bool，收到 {self.dtype}")
        if not self.kind.is_bit and self.dtype is DataType.BOOL:
            raise ValueError(f"{self.name}: 寄存器点不能用 dtype=bool，请指定 int16/uint16/...")
        if not self.kind.default_writable and self.writable:
            raise ValueError(
                f"{self.name}: {self.kind} 是只读区，writable 不能设为 true"
            )
        if self.scale == 0:
            raise ValueError(f"{self.name}: scale 不能为 0")
        if (
            self.min_value is not None
            and self.max_value is not None
            and self.min_value >= self.max_value
        ):
            raise ValueError(
                f"{self.name}: min_value({self.min_value}) 必须小于 max_value({self.max_value})"
            )
        if self.min_interval < MIN_INTERVAL_FLOOR:
            raise ValueError(
                f"{self.name}: min_interval 不得低于 {MIN_INTERVAL_FLOOR}（继电器机械寿命保护下限）"
            )
        if self.kind.is_bit and (self.min_value is not None or self.max_value is not None):
            # 位点的量程就是 {False, True}，显式量程只会造成困惑
            raise ValueError(f"{self.name}: 位区点不支持 min_value / max_value")
        if self.emergency_value is not None:
            if self.kind.is_bit != isinstance(self.emergency_value, bool):
                expected = "bool" if self.kind.is_bit else "数值"
                raise ValueError(
                    f"{self.name}: emergency_value 必须是 {expected}，"
                    f"收到 {self.emergency_value!r}"
                )
            if not self.kind.is_bit:
                numeric = float(self.emergency_value)
                if self.min_value is not None and numeric < self.min_value:
                    raise ValueError(
                        f"{self.name}: emergency_value({numeric}) 低于下限 {self.min_value}"
                    )
                if self.max_value is not None and numeric > self.max_value:
                    raise ValueError(
                        f"{self.name}: emergency_value({numeric}) 高于上限 {self.max_value}"
                    )
        if not self.emergency_stop and self.emergency_value is not None:
            raise ValueError(
                f"{self.name}: emergency_stop=false 时不应配置 emergency_value"
            )
        return self

    # -- 派生属性 ---------------------------------------------------------- #

    @property
    def register_count(self) -> int:
        """总线读写单元数。位区按位算，寄存器区按字算。"""
        return 1 if self.kind.is_bit else self.dtype.register_count

    @property
    def effective_writable(self) -> bool:
        if self.writable is None:
            return self.kind.default_writable
        return self.writable

    @property
    def emergency_safe_value(self) -> PointValue:
        """急停时该点应写入的值。

        优先级：显式 `emergency_value` > 开关点 False > 模拟量 `min_value` > 0。
        取 `min_value` 而不是 0，是为了避免把"下限非 0"的设定值写成越界值。
        """
        if self.emergency_value is not None:
            return self.emergency_value
        if self.kind.is_bit:
            return False
        return self.min_value if self.min_value is not None else 0

    @property
    def occupied(self) -> tuple[int, int]:
        """该点占用的地址区间 `[start, end)`。"""
        return self.address, self.address + self.register_count

    # -- 编解码 ------------------------------------------------------------ #

    def decode(
        self, words: list[int], *, word_order: WordOrder = WordOrder.BIG
    ) -> PointValue:
        """原始字 → 工程值。

        `word_order` 只影响 32 位类型（int32/uint32/float32）的高低字排列；
        每个字内部始终按 Modbus 规定的高字节在前解释。

        越界**不抛错**：现场传感器偶发越界远多于写入越界，
        让整条读取链路崩掉不值得。调用方把 quality 标成 error 即可。
        """
        if len(words) < self.register_count:
            raise ProfileError(
                f"{self.name}: 期望 {self.register_count} 个单元，只读到 {len(words)} 个"
            )
        if self.dtype is DataType.BOOL:
            return bool(words[0] & 0x1)

        high, low = _order_words(words[0], words[1] if len(words) > 1 else 0, word_order)
        if self.dtype is DataType.INT16:
            raw: float = _to_signed(words[0], 16)
        elif self.dtype is DataType.UINT16:
            raw = words[0] & 0xFFFF
        elif self.dtype is DataType.INT32:
            raw = _to_signed((high << 16) | low, 32)
        elif self.dtype is DataType.UINT32:
            raw = ((high & 0xFFFF) << 16) | (low & 0xFFFF)
        elif self.dtype is DataType.FLOAT32:
            raw = struct.unpack(">f", struct.pack(">HH", high & 0xFFFF, low & 0xFFFF))[0]
        else:  # pragma: no cover - 枚举已穷尽
            raise ProfileError(f"{self.name}: 不支持的 dtype {self.dtype}")

        value = raw * self.scale + self.offset
        if self.dtype is not DataType.FLOAT32 and self.scale == 1.0 and self.offset == 0.0:
            return int(value)
        return value

    def encode(
        self, value: PointValue, *, word_order: WordOrder = WordOrder.BIG
    ) -> list[int]:
        """工程值 → 原始字。越界抛 `ProfileError`（编码前，不产生总线流量）。

        `word_order=little` 时返回 `[低字, 高字]`；字内字节序不变。
        """
        if self.dtype is DataType.BOOL:
            return [1 if value else 0]

        if isinstance(value, bool):
            raise ProfileError(f"{self.name}: 期望数值，收到 bool {value}")

        numeric = float(value)
        self.check_range(numeric)

        raw = (numeric - self.offset) / self.scale

        if self.dtype is DataType.FLOAT32:
            high, low = struct.unpack(">HH", struct.pack(">f", raw))
            return [high, low] if word_order is WordOrder.BIG else [low, high]
        if self.dtype is DataType.INT32:
            word32 = int(round(raw)) & 0xFFFFFFFF
            words = [(word32 >> 16) & 0xFFFF, word32 & 0xFFFF]
            return words if word_order is WordOrder.BIG else words[::-1]
        if self.dtype is DataType.UINT32:
            word32 = int(round(raw)) & 0xFFFFFFFF
            words = [(word32 >> 16) & 0xFFFF, word32 & 0xFFFF]
            return words if word_order is WordOrder.BIG else words[::-1]
        if self.dtype is DataType.INT16:
            return [int(round(raw)) & 0xFFFF]
        if self.dtype is DataType.UINT16:
            return [int(round(raw)) & 0xFFFF]
        raise ProfileError(f"{self.name}: 不支持的 dtype {self.dtype}")  # pragma: no cover

    def check_range(self, value: float) -> None:
        if self.min_value is not None and value < self.min_value:
            raise ProfileError(
                f"{self.name}: {value}{self.unit or ''} 低于下限 {self.min_value}"
            )
        if self.max_value is not None and value > self.max_value:
            raise ProfileError(
                f"{self.name}: {value}{self.unit or ''} 高于上限 {self.max_value}"
            )

    def out_of_range(self, value: PointValue) -> bool:
        """解码后的值是否越界。用于把读数标成 quality=error。"""
        if isinstance(value, bool):
            return False
        if self.min_value is not None and float(value) < self.min_value:
            return True
        return self.max_value is not None and float(value) > self.max_value

    def display(self) -> str:
        """进 LLM 上下文的一行描述。"""
        parts = [f"{self.name}"]
        if self.label:
            parts.append(f"({self.label})")
        if self.unit:
            parts.append(f"[{self.unit}]")
        scope = []
        if self.min_value is not None or self.max_value is not None:
            scope.append(f"范围 {self.min_value}..{self.max_value}")
        if not self.effective_writable:
            scope.append("只读")
        if scope:
            parts.append("· " + "，".join(scope))
        return " ".join(parts)


class DeviceProfile(BaseModel):
    """一台设备的完整档案。"""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str = ""
    transport: TransportConfig
    points: dict[str, PointSpec]

    word_order: WordOrder = Field(
        default=WordOrder.BIG,
        description=(
            "32 位点的高低字顺序。只影响 int32/uint32/float32；"
            "不同厂家不一致，现场用已知值核对后再定"
        ),
    )
    exclusive_write: bool = Field(
        default=True,
        description=(
            "本系统是否是这批寄存器的唯一写入方。false 表示 PLC 等其他主站"
            "也可能写同一批点：回读不一致降级为告警，不判定为设备故障"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _inject_point_names(cls, data: Any) -> Any:
        """点名既作字典键也写进 PointSpec，避免两边不一致。"""
        if isinstance(data, dict):
            points = data.get("points")
            if isinstance(points, dict):
                for name, spec in points.items():
                    if isinstance(spec, dict):
                        spec.setdefault("name", name)
        return data

    @model_validator(mode="after")
    def _check_layout(self) -> Self:
        if not self.points:
            raise ValueError(f"{self.id}: 至少需要一个点定义")

        # 同 kind 内地址不得重叠
        for kind in PointKind:
            spans = sorted(
                (spec.occupied, name)
                for name, spec in self.points.items()
                if spec.kind is kind
            )
            for (start_a, end_a), name_a in spans:
                for (start_b, end_b), name_b in spans:
                    if name_a >= name_b:
                        continue
                    if start_a < end_b and start_b < end_a:
                        raise ValueError(
                            f"{self.id}: 点 {name_a}{list((start_a, end_a))} 与 "
                            f"{name_b}{list((start_b, end_b))} 在 {kind} 区地址重叠"
                        )
        return self

    # -- 查询 -------------------------------------------------------------- #

    def spec(self, point: str) -> PointSpec:
        try:
            return self.points[point]
        except KeyError:
            known = "、".join(sorted(self.points)) or "（无）"
            raise ProfileError(
                f"设备 {self.id} 没有点 {point!r}；可用点: {known}"
            ) from None

    def writable_points(self) -> list[PointSpec]:
        return [p for p in self.points.values() if p.effective_writable]

    def describe(self) -> str:
        flags = []
        if self.word_order is not WordOrder.BIG:
            flags.append(f"word_order={self.word_order.value}")
        if not self.exclusive_write:
            flags.append("非独占写入（多主站）")
        suffix = f"  {'，'.join(flags)}" if flags else ""
        lines = [f"{self.id}  {self.name}  [{self.transport.describe()}]{suffix}"]
        lines.extend(f"  - {spec.display()}" for spec in self.points.values())
        return "\n".join(lines)
