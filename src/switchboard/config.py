"""配置装载与运行时装配。

一份 `config/` 目录 → 一个可以直接用的 `Runtime`。
测试可以把 `factory` 换成 mock，整个装配链路不需要任何硬件。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver, SignalConfig, empty_resolver
from switchboard.errors import PolicyConfigError, ProfileError, SignalError
from switchboard.gateway import CommandGateway
from switchboard.models import TransportKind
from switchboard.policy.audit import AuditLog, JsonlSink
from switchboard.policy.engine import PolicyConfig, PolicyEngine
from switchboard.settings import RuntimeSettings, load_runtime_settings
from switchboard.skills.base import Skill
from switchboard.skills.builtin.emergency import EmergencyStopSkill
from switchboard.skills.builtin.meter import ListDevicesSkill, ReadMeterSkill
from switchboard.skills.builtin.switch import SetLevelSkill, SetSwitchSkill
from switchboard.skills.registry import SkillRegistry
from switchboard.state.poller import StatePoller
from switchboard.state.shadow import ShadowState
from switchboard.transport.base import Transport, TransportConfig, TransportFactory
from switchboard.transport.mock import MockTransport

DEVICES_DIRNAME = "devices"
POLICY_FILENAME = "policy.yaml"
SIGNALS_FILENAME = "signals.yaml"

logger = logging.getLogger(__name__)


@dataclass
class Runtime:
    """装配好的一套系统。CLI、HTTP、测试都从这里取组件。"""

    registry: DeviceRegistry
    resolver: DeviceResolver
    policy: PolicyEngine
    gateway: CommandGateway
    shadow: ShadowState
    audit: AuditLog
    skills: SkillRegistry
    config_dir: Path
    settings: RuntimeSettings
    poller: StatePoller | None = None

    async def start(self) -> dict[str, str | None]:
        """连接全部设备并预热影子状态。

        预热不是可选项：互锁 fail-closed，没有初始读数会拒绝一切写入。
        `state_refresh.mode == "poll"` 时在预热后启动后台刷新。
        """
        results = await self.registry.connect_all()
        await self.audit.start()
        await self.gateway.refresh()
        if self.poller is not None:
            await self.poller.start()
        return results

    async def stop(self) -> None:
        if self.poller is not None:
            await self.poller.stop()
        await self.audit.stop()
        await self.registry.close_all()


# --------------------------------------------------------------------------- #
# YAML
# --------------------------------------------------------------------------- #


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProfileError(f"配置文件不存在: {path}") from None
    except yaml.YAMLError as exc:
        raise ProfileError(f"{path} YAML 解析失败: {exc}") from exc
    if not isinstance(raw, dict):
        raise ProfileError(f"{path} 顶层必须是映射（mapping）")
    return raw


def normalize_transport(raw: dict[str, Any]) -> dict[str, Any]:
    """把 YAML 的 `transport:` 段规范成 `TransportConfig` 能吃的形状。

    RTU 在 YAML 里用 `port: COM3`（和 TCP 写法对称），
    模型里存成 `serial_port` 以区分 TCP 的整数端口。
    """
    data = dict(raw)
    if data.get("kind") == TransportKind.MODBUS_RTU and "port" in data:
        data.setdefault("serial_port", data.pop("port"))
    return data


def load_device_profile(path: Path) -> DeviceProfile:
    raw = _read_yaml(path)
    if "transport" in raw and isinstance(raw["transport"], dict):
        raw["transport"] = normalize_transport(raw["transport"])
    try:
        return DeviceProfile.model_validate(raw)
    except Exception as exc:
        raise ProfileError(f"{path.name} 档案非法: {exc}") from exc


def load_devices(directory: Path) -> dict[str, DeviceProfile]:
    if not directory.is_dir():
        raise ProfileError(f"设备目录不存在: {directory}")
    profiles: dict[str, DeviceProfile] = {}
    for path in sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")]):
        profile = load_device_profile(path)
        if profile.id in profiles:
            raise ProfileError(f"设备 id 重复: {profile.id}（来自 {path.name}）")
        profiles[profile.id] = profile
    if not profiles:
        raise ProfileError(f"{directory} 下没有任何设备档案")
    return profiles


def load_signals(path: Path, registry: DeviceRegistry) -> DeviceResolver:
    """装载信号别名表。

    文件缺失时返回空解析器——此时写类 Skill 会明确报错「没有叫 X 的信号」，
    而不是静默退化成用点位名，那样等于绕过了别名层。
    """
    if not path.exists():
        return empty_resolver(registry)
    raw = _read_yaml(path)
    try:
        config = SignalConfig.model_validate(raw)
    except Exception as exc:
        raise SignalError(f"{path.name} 信号表非法: {exc}") from exc
    return DeviceResolver(config, registry)


def load_policy(path: Path) -> PolicyConfig:
    if not path.exists():
        return PolicyConfig()
    raw = _read_yaml(path)
    try:
        return PolicyConfig.model_validate(raw)
    except Exception as exc:
        raise PolicyConfigError(f"{path.name} 策略非法: {exc}") from exc


# --------------------------------------------------------------------------- #
# 传输层
# --------------------------------------------------------------------------- #


def default_transport_factory(config: TransportConfig) -> Transport:
    """按 `kind` 构造真实传输层。测试可整体替换。"""
    if config.kind is TransportKind.MOCK:
        return MockTransport(config)
    if config.kind is TransportKind.MODBUS_TCP:
        from switchboard.transport.modbus_tcp import ModbusTcpTransport

        return ModbusTcpTransport(config)
    if config.kind is TransportKind.MODBUS_RTU:
        from switchboard.transport.modbus_rtu import ModbusRtuTransport

        return ModbusRtuTransport(config)
    raise ProfileError(f"未知传输类型: {config.kind}")


# --------------------------------------------------------------------------- #
# 装配
# --------------------------------------------------------------------------- #


def default_skills() -> list[Skill]:
    return [
        ListDevicesSkill(),
        ReadMeterSkill(),
        SetSwitchSkill(),
        SetLevelSkill(),
        EmergencyStopSkill(),
    ]


def build_runtime(
    config_dir: str | Path = "config",
    *,
    factory: TransportFactory | None = None,
    verify_readback: bool = True,
    skills: list[Skill] | None = None,
    settings: RuntimeSettings | None = None,
) -> Runtime:
    """从配置目录装配一套运行时。**不连接设备**——调用方负责 `await rt.start()`。"""
    root = Path(config_dir)
    profiles = load_devices(root / DEVICES_DIRNAME)
    policy_config = load_policy(root / POLICY_FILENAME)
    runtime_settings = settings if settings is not None else load_runtime_settings(root)

    registry = DeviceRegistry.build(profiles, factory or default_transport_factory)
    resolver = load_signals(root / SIGNALS_FILENAME, registry)
    policy = PolicyEngine(policy_config, registry)
    shadow = ShadowState()

    audit_settings = runtime_settings.audit
    audit_sink: JsonlSink | None = None
    if audit_settings.enabled:
        audit_path = Path(audit_settings.path)
        if not audit_path.is_absolute():
            # 相对路径以配置目录的上一级（项目根）为基准，避免产物落进 config/
            audit_path = root.resolve().parent / audit_path
        audit_sink = JsonlSink(
            audit_path,
            rotate_bytes=int(audit_settings.rotate_mb * 1024 * 1024),
            keep=audit_settings.keep,
        )
    audit = AuditLog(sink=audit_sink)
    gateway = CommandGateway(
        registry, policy, shadow, audit, verify_readback=verify_readback
    )
    skill_registry = SkillRegistry(skills if skills is not None else default_skills())

    poller: StatePoller | None = None
    refresh = runtime_settings.state_refresh
    if refresh.mode == "poll":
        points = [
            (device.id, spec.name)
            for device in registry.all()
            for spec in device.profile.points.values()
        ]
        if len(points) > 200:
            logger.warning(
                "点数为 %s，超过 200；后台轮询会明显增加总线负载，"
                "建议在 runtime.yaml 改回 pull 或缩小轮询范围",
                len(points),
            )
        poller = StatePoller(
            gateway,
            points,
            interval_s=refresh.interval_s,
            max_consecutive_errors=refresh.max_consecutive_errors,
        )

    return Runtime(
        registry=registry,
        resolver=resolver,
        policy=policy,
        gateway=gateway,
        shadow=shadow,
        audit=audit,
        skills=skill_registry,
        config_dir=root,
        settings=runtime_settings,
        poller=poller,
    )
