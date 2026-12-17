"""设备档案：把声明式点表变成可用的编解码器。

这一层是"寄存器字"和"物理世界"的分界线。它负责三件事：
1. 解析点定义（地址、类型、缩放、量程、陈旧阈值）
2. `raw words → 工程值`（decode）
3. `工程值 → raw words`（encode），并在编码**前**做量程检查

为什么不等到硬件拒绝再报错：越界的写入会产生真实的副作用（比如把调光值
写到 200% 会撞上限位），而不只是返回一个错误码。校验必须发生在总线上之前。
"""

from __future__ import annotations

import math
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
        try:
            seconds = float(value)
        except OverflowError as exc:
            raise ValueError(f"时长超出可表示范围: {value!r}") from exc
        if not math.isfinite(seconds):
            raise ValueError(f"时长必须是有限数值，收到 {value!r}")
        try:
            return timedelta(seconds=seconds)
        except OverflowError as exc:
            raise ValueError(f"时长超出可表示范围: {value!r}") from exc
    match = _DURATION_RE.match(str(value))
    if not match:
        raise ValueError(f"无法解析时长: {value!r}（示例: '500ms' / '5s' / '2m'）")
    number, unit = match.groups()
    # 正则带 IGNORECASE，单位表是小写键：先归一化，别让 "500MS" 抛 KeyError。
    seconds = float(number) * _UNIT_SECONDS[(unit or "s").lower()]
    if not math.isfinite(seconds):
        raise ValueError(f"时长必须是有限数值，收到 {value!r}")
    try:
        return timedelta(seconds=seconds)
    except OverflowError as exc:
        raise ValueError(f"时长超出可表示范围: {value!r}") from exc


def _to_signed(word: int, bits: int) -> int:
    word &= (1 << bits) - 1
    return word - (1 << bits) if word >= (1 << (bits - 1)) else word


def _order_words(first: int, second: int, order: WordOrder) -> tuple[int, int]:
    """把总线上的两个字规范成 `(高字, 低字)`。"""
    return (first, second) if order is WordOrder.BIG else (second, first)


class PointSpec(BaseModel):
    """一个设备点的完整定义。"""

    #: extra="forbid"：`max_vlaue` 这类拼写错误必须装载期报错。
    #: 静默忽略等于"看起来配了保护，实际全没生效"。
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = ""
    kind: PointKind
    address: int = Field(ge=0, le=65535)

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
            "模拟量取 min_value（未配置时仅负量程取 max_value，否则 0）"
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
        if not math.isfinite(self.scale) or not math.isfinite(self.offset):
            raise ValueError(f"{self.name}: scale / offset 必须是有限数值")
        if self.kind.is_bit and (self.scale != 1.0 or self.offset != 0.0):
            raise ValueError(
                f"{self.name}: 位区点不支持 scale / offset（编码时会被忽略）"
            )
        if self.stale_after <= timedelta(0):
            raise ValueError(
                f"{self.name}: stale_after 必须大于 0，收到 {self.stale_after}"
            )
        if self.address + self.register_count > 65536:
            raise ValueError(
                f"{self.name}: 地址 {self.address} + {self.register_count} 个单元"
                "超出 Modbus 16 位地址空间（0..65535）"
            )
        for label, bound in (("min_value", self.min_value), ("max_value", self.max_value)):
            if bound is not None and not math.isfinite(bound):
                raise ValueError(f"{self.name}: {label} 必须是有限数值，收到 {bound!r}")
            if bound is not None:
                # 装载期就检查：工程值映射回 raw 后必须能被 dtype 表示。
                # 否则写入会在编码层静默回绕，把完全不同的值送上总线。
                self._check_raw_representable(
                    (float(bound) - self.offset) / self.scale,
                    what=f"{label}({bound})",
                )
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
                if not math.isfinite(numeric):
                    raise ValueError(
                        f"{self.name}: emergency_value 必须是有限数值，"
                        f"收到 {self.emergency_value!r}"
                    )
                if self.min_value is not None and numeric < self.min_value:
                    raise ValueError(
                        f"{self.name}: emergency_value({numeric}) 低于下限 {self.min_value}"
                    )
                if self.max_value is not None and numeric > self.max_value:
                    raise ValueError(
                        f"{self.name}: emergency_value({numeric}) 高于上限 {self.max_value}"
                    )
                # 急停值必须能编码进目标寄存器：否则真正急停时该点才会
                # 在 encode 阶段失败，等于没有安全目标值。
                try:
                    self._check_raw_representable(
                        (numeric - self.offset) / self.scale,
                        what=f"emergency_value({numeric})",
                    )
                except ProfileError as exc:
                    raise ValueError(str(exc)) from None
        if not self.emergency_stop and self.emergency_value is not None:
            raise ValueError(
                f"{self.name}: emergency_stop=false 时不应配置 emergency_value"
            )
        if (
            self.emergency_value is None
            and self.emergency_stop
            and not self.kind.is_bit
            and self.effective_writable
        ):
            # 隐式急停安全值（min_value / 仅负量程时的 max_value / 0）
            # 也必须是量程内且能编码进目标寄存器的值：否则真正急停时
            # 要么被策略量程检查拒绝，要么在 encode 阶段失败，等于没有安全目标。
            fallback = float(self.emergency_safe_value)
            try:
                self.check_range(fallback)
                self._check_raw_representable(
                    (fallback - self.offset) / self.scale,
                    what=f"隐式急停安全值 {fallback:g}",
                )
            except ProfileError as exc:
                raise ValueError(
                    f"{exc}；请配置 emergency_value 或调整量程/偏移"
                ) from None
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

        优先级：显式 `emergency_value` > 开关点 False > 模拟量 `min_value`
        > 仅负量程时的 `max_value` > 0。取 `min_value` 而不是 0，是为了避免
        把"下限非 0"的设定值写成越界值；没有 `min_value` 但上限为负的点
        （如 `max_value: -5`）取上限，保证安全值落在量程内。
        """
        if self.emergency_value is not None:
            return self.emergency_value
        if self.kind.is_bit:
            return False
        if self.min_value is not None:
            return self.min_value
        if self.max_value is not None and self.max_value < 0:
            return self.max_value
        return 0

    @property
    def occupied(self) -> tuple[int, int]:
        """该点占用的地址区间 `[start, end)`。"""
        return self.address, self.address + self.register_count

    def _raw_bounds(self) -> tuple[int, int] | None:
        """dtype 的整型表示范围。浮点/位返回 None（由 struct/布尔本身约束）。"""
        return {
            DataType.INT16: (-(1 << 15), (1 << 15) - 1),
            DataType.UINT16: (0, (1 << 16) - 1),
            DataType.INT32: (-(1 << 31), (1 << 31) - 1),
            DataType.UINT32: (0, (1 << 32) - 1),
        }.get(self.dtype)

    def _check_raw_representable(self, raw: float, *, what: str = "值") -> None:
        """校验 raw 能被 dtype 表示。

        整数类型必须在位宽范围内：`& 0xFFFF` 式的静默回绕会把
        70000 写成 4464、把 -1 写成 65535——错误值已经落在总线上。
        float32 则检查是否超出 IEEE754 单精度范围。
        """
        if not math.isfinite(raw):
            raise ProfileError(f"{self.name}: {what} 映射到非有限原始值 {raw!r}")
        bounds = self._raw_bounds()
        if bounds is not None:
            low, high = bounds
            rounded = int(round(raw))
            if not low <= rounded <= high:
                raise ProfileError(
                    f"{self.name}: {what} 映射到 {rounded}，超出 {self.dtype.value} "
                    f"可表示范围 {low}..{high}"
                )
        elif self.dtype is DataType.FLOAT32:
            try:
                struct.pack(">f", raw)
            except (OverflowError, struct.error) as exc:
                raise ProfileError(
                    f"{self.name}: {what} 映射到 {raw!r}，超出 float32 可表示范围"
                ) from exc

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
            if not isinstance(value, bool):
                raise ProfileError(
                    f"{self.name}: 位区点只接受 bool 值，收到 {value!r}"
                )
            return [1 if value else 0]

        if isinstance(value, bool):
            raise ProfileError(f"{self.name}: 期望数值，收到 bool {value}")

        numeric = float(value)
        if not math.isfinite(numeric):
            raise ProfileError(f"{self.name}: 拒绝写入非有限值 {numeric!r}（NaN/Inf）")
        self.check_range(numeric)

        raw = (numeric - self.offset) / self.scale
        self._check_raw_representable(raw, what=f"工程值 {numeric}")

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
        if not math.isfinite(value):
            raise ProfileError(f"{self.name}: 拒绝非有限值 {value!r}（NaN/Inf）")
        if self.min_value is not None and value < self.min_value:
            raise ProfileError(
                f"{self.name}: {value}{self.unit or ''} 低于下限 {self.min_value}"
            )
        if self.max_value is not None and value > self.max_value:
            raise ProfileError(
                f"{self.name}: {value}{self.unit or ''} 高于上限 {self.max_value}"
            )

    def out_of_range(self, value: PointValue) -> bool:
        """解码后的值是否越界/不可信。用于把读数标成 quality=error。

        非有限值（float32 的 NaN/Inf，常见于 `0x7FC00000` 这类"无效"编码）
        一律视为不可信：NaN 与任何阈值比较都是 False，按普通比较会 fail-open。
        """
        if isinstance(value, bool):
            return False
        numeric = float(value)
        if not math.isfinite(numeric):
            return True
        if self.min_value is not None and numeric < self.min_value:
            return True
        return self.max_value is not None and numeric > self.max_value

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

    #: extra="forbid"：档案里拼错的保护字段（`exclusive_wirte` 之类）必须报错。
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str = ""
    transport: TransportConfig
    points: dict[str, PointSpec]

    groups: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "设备分组：组键 → 显示名。点名以 `<组键>_<序号>_<角色>` 或 "
            "`<组键>_<角色>` 命名；页面按组汇总台数与运行/故障数量。"
        ),
    )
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

        # 分组信息：每个点名必须落在某个组键前缀下（<组键>_...），避免页面归属错乱。
        if self.groups:
            for key, label in self.groups.items():
                if not key or not label:
                    raise ValueError(f"{self.id}: 分组键与显示名不能为空")
            for name in self.points:
                if not any(name.startswith(f"{key}_") for key in self.groups):
                    raise ValueError(
                        f"{self.id}: 点 {name!r} 不属于任何分组（{sorted(self.groups)}）"
                    )

        # 点名的唯一真源是字典键。YAML 里显式写一个不同的 `name:` 会让
        # 下游按 spec.name 寻址、`Device.spec()` 按键寻址，出现"没有点 X"。
        for key, spec in self.points.items():
            if spec.name != key:
                raise ValueError(
                    f"{self.id}: 点位键 {key!r} 与 name {spec.name!r} 不一致；"
                    "点名以字典键为准，不要在点定义里另写 name"
                )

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

    def describe(self, *, include_transport: bool = True) -> str:
        """人类可读档案摘要。

        `include_transport=False` 给**进 LLM 上下文**的场景用：
        主机地址、端口、串口号、从站号不该发给第三方模型。CLI/Web/审计
        仍用默认值，排查时需要这些信息。
        """
        flags = []
        if self.word_order is not WordOrder.BIG:
            flags.append(f"word_order={self.word_order.value}")
        if not self.exclusive_write:
            flags.append("非独占写入（多主站）")
        suffix = f"  {'，'.join(flags)}" if flags else ""
        transport = f"  [{self.transport.describe()}]" if include_transport else ""
        lines = [f"{self.id}  {self.name}{transport}{suffix}"]
        lines.extend(f"  - {spec.display()}" for spec in self.points.values())
        return "\n".join(lines)
