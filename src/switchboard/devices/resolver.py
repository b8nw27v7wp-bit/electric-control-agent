"""信号别名层。

模型说「客厅主灯」，系统说 `relay_board_1.relay_1`，总线说线圈地址 0。
这一层负责翻译。

为什么需要它（`CLAUDE.md` 约束 2）：
- **可替换性**：同一个信号换到另一块板子上，模型与提示词都不用改。
- **可读性**：审计日志里出现的是「客厅主灯」，不是 `relay_1`。
- **防越权**：模型只能说出别名表里有的名字，说不出一个它猜的地址。

别名表是**白名单**，不是索引。表里没有的名字，一律拒绝。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, model_validator

from switchboard.devices.device import Device
from switchboard.devices.profile import PointSpec
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import ProfileError, SignalError


class SignalBinding(BaseModel):
    """一个信号名到 `(设备, 点)` 的绑定。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = ""
    device: str
    point: str
    label: str | None = None
    #: 同义词。用户可能说「客厅灯」也可能说「主灯」。
    aliases: tuple[str, ...] = ()


class SignalConfig(BaseModel):
    """`config/signals.yaml` 的模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    signals: dict[str, SignalBinding] = {}

    @model_validator(mode="before")
    @classmethod
    def _inject_names(cls, data: Any) -> Any:
        """信号名既作字典键也写进绑定，避免两边不一致。"""
        if isinstance(data, dict):
            signals = data.get("signals")
            if isinstance(signals, dict):
                for name, binding in signals.items():
                    if isinstance(binding, dict):
                        binding.setdefault("name", name)
        return data

    @model_validator(mode="after")
    def _unique(self) -> Self:
        # 键与 name 是同一个东西（上面的 before 校验器注入的），
        # 所以每个绑定只贡献「name + aliases」这一组候选。
        seen: set[str] = set()
        for key, binding in self.signals.items():
            if binding.name != key:
                raise ValueError(
                    f"信号键 {key!r} 与 name {binding.name!r} 不一致；"
                    "信号名以字典键为准，不要在绑定里另写 name"
                )
            # 用元组而不是集合：同一绑定的重复别名、别名等于自身名都必须
            # 在装载期拒绝，集合会把这些重复静默折叠掉。
            for name in (binding.name or key, *binding.aliases):
                if name in seen:
                    raise ValueError(f"信号名重复: {name}")
                seen.add(name)
        return self


class DeviceResolver:
    """别名 → `(Device, PointSpec)`。

    构造时**急切校验**：别名表里出现不存在的设备或点，装载期就报错，
    而不是等模型第一次调用才发现。
    """

    def __init__(
        self,
        config: SignalConfig,
        registry: DeviceRegistry,
    ) -> None:
        self._registry = registry
        self._config = config
        self._by_name: dict[str, SignalBinding] = {}

        for key, binding in config.signals.items():
            self._validate(binding, source=key)
            # 防御未走 pydantic 校验的构造路径（如 model_construct）：同一
            # 名字（含别名）只能绑定一次，不能静默覆盖。
            for name in (binding.name or key, *binding.aliases):
                if name in self._by_name:
                    raise SignalError(f"信号名重复: {name}")
                self._by_name[name] = binding

    # -- 校验 -------------------------------------------------------------- #

    def _validate(self, binding: SignalBinding, *, source: str) -> None:
        try:
            device = self._registry.get(binding.device)
        except ProfileError as exc:
            raise SignalError(f"信号 {source!r} 指向了不存在的设备: {exc}") from None
        try:
            device.spec(binding.point)
        except ProfileError as exc:
            raise SignalError(f"信号 {source!r} 指向了不存在的点: {exc}") from None

    # -- 解析 -------------------------------------------------------------- #

    def resolve(self, name: str) -> tuple[Device, PointSpec]:
        """把信号名解析成设备与点定义。

        失败抛 `SignalError`，并列出可用名字——模型据此能自我纠正。
        """
        try:
            binding = self._by_name[name]
        except KeyError:
            raise self._unknown(name) from None
        device = self._registry.get(binding.device)
        return device, device.spec(binding.point)

    def binding(self, name: str) -> SignalBinding:
        try:
            return self._by_name[name]
        except KeyError:
            raise self._unknown(name) from None

    def _unknown(self, name: str) -> SignalError:
        available = "、".join(self.names()) or "（信号表为空）"
        return SignalError(f"没有叫 {name!r} 的信号；可用信号: {available}")

    # -- 枚举 -------------------------------------------------------------- #

    def names(self) -> list[str]:
        """规范化名字（不含别名），按字母序。"""
        return sorted(self._config.signals)

    def bindings(self) -> list[SignalBinding]:
        return [self._config.signals[k] for k in self.names()]

    def for_device(self, device_id: str) -> list[SignalBinding]:
        return [b for b in self.bindings() if b.device == device_id]

    def __contains__(self, name: object) -> bool:
        return name in self._by_name

    def __len__(self) -> int:
        return len(self._config.signals)

    def __iter__(self) -> Iterator[SignalBinding]:
        return iter(self.bindings())

    # -- 给模型看的描述 ---------------------------------------------------- #

    def catalog(self) -> str:
        """进系统提示的信号清单。"""
        if not self._by_name:
            return "（未配置信号别名表）"
        lines = []
        for binding in self.bindings():
            try:
                _, spec = self.resolve(binding.name)
            except (SignalError, ProfileError):
                continue
            scope = "可写" if spec.effective_writable else "只读"
            unit = f" {spec.unit}" if spec.unit else ""
            label = binding.label or spec.label or binding.point
            alias_hint = (
                f"，也叫 {'/'.join(binding.aliases)}" if binding.aliases else ""
            )
            lines.append(
                f"- {binding.name}（{label}{alias_hint}）：{scope}{unit}"
            )
        return "\n".join(lines)


def empty_resolver(registry: DeviceRegistry) -> DeviceResolver:
    """没有信号表时的空解析器。写类 Skill 会明确报错，而不是静默失败。"""
    return DeviceResolver(SignalConfig(), registry)


__all__ = [
    "DeviceResolver",
    "SignalBinding",
    "SignalConfig",
    "empty_resolver",
]
