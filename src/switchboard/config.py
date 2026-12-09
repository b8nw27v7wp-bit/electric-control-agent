"""配置装载与运行时装配。

一份 `config/` 目录 → 一个可以直接用的 `Runtime`。
测试可以把 `factory` 换成 mock，整个装配链路不需要任何硬件。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver, SignalConfig, empty_resolver
from switchboard.errors import PolicyConfigError, ProfileError, SignalError
from switchboard.gateway import CommandGateway
from switchboard.models import SceneConfig, TransportKind
from switchboard.policy.audit import AuditLog, JsonlSink
from switchboard.policy.engine import PolicyConfig, PolicyEngine
from switchboard.settings import RuntimeSettings, load_runtime_settings
from switchboard.skills.base import Skill
from switchboard.skills.builtin.emergency import EmergencyStopSkill
from switchboard.skills.builtin.meter import ListDevicesSkill, ReadMeterSkill
from switchboard.skills.builtin.scene import SetSceneSkill
from switchboard.skills.builtin.switch import SetLevelSkill, SetSwitchSkill
from switchboard.skills.registry import SkillRegistry
from switchboard.state.poller import StatePoller
from switchboard.state.shadow import ShadowState
from switchboard.transport.base import Transport, TransportConfig, TransportFactory
from switchboard.transport.mock import MockTransport

DEVICES_DIRNAME = "devices"
POLICY_FILENAME = "policy.yaml"
SIGNALS_FILENAME = "signals.yaml"
SCENES_FILENAME = "scenes.yaml"

#: 确认 token 的签名密钥环境变量。设置后，同一密钥的多个进程（CLI `set` 与
#: `set --confirm`）可以互相校验 token；不设置则每个进程随机生成，进程退出即失效。
CONFIRM_SECRET_ENV = "SWITCHBOARD_CONFIRM_SECRET"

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
    scenes: SceneConfig
    config_dir: Path
    settings: RuntimeSettings
    poller: StatePoller | None = None
    _started: bool = field(default=False, repr=False)
    _start_results: dict[str, str | None] = field(default_factory=dict, repr=False)

    async def start(self) -> dict[str, str | None]:
        """连接全部设备并预热影子状态。可重复调用（HTTP 生命周期与测试共用）。

        预热不是可选项：互锁 fail-closed，没有初始读数会拒绝一切写入。
        `state_refresh.mode == "poll"` 时在预热后启动后台刷新。
        """
        if self._started:
            return dict(self._start_results)
        results = await self.registry.connect_all()
        await self.audit.start()
        await self.gateway.refresh()
        if self.poller is not None:
            await self.poller.start()
        self._started = True
        self._start_results = dict(results)
        return results

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        if self.poller is not None:
            await self.poller.stop()
        await self.audit.stop()
        await self.registry.close_all()
        # 设备已关闭，其读数不再可信：清掉影子状态，避免下次启动/复用 Runtime
        # 时把上一次会话的读数当成当前状态（互锁会 fail-closed，但页面会显示旧值）。
        for device in self.registry.all():
            self.shadow.forget(device.id)

    def pause_refresh(self) -> None:
        """急停前暂停后台刷新；在途读帧仍会完成，最多等一帧。"""
        if self.poller is not None:
            self.poller.pause()

    def resume_refresh(self) -> None:
        if self.poller is not None:
            self.poller.resume()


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


def load_scenes(path: Path) -> SceneConfig:
    """装载场景表。文件缺失时返回空配置（模型只会看到没有场景）。"""
    if not path.exists():
        return SceneConfig()
    raw = _read_yaml(path)
    try:
        return SceneConfig.model_validate(raw)
    except Exception as exc:
        raise ProfileError(f"{path.name} 场景非法: {exc}") from exc


def validate_scenes(config: SceneConfig, resolver: DeviceResolver) -> None:
    """装载期校验场景引用的信号都存在。

    不做这一步的话，模型第一次调用 set_scene 才会发现拼错的信号名。
    """
    for name, scene in config.scenes.items():
        for step in scene.steps:
            try:
                resolver.resolve(step.signal)
            except SignalError as exc:
                raise ProfileError(f"场景 {name!r}：{exc}") from exc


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


def default_skills() -> list[Skill[Any]]:
    return [
        ListDevicesSkill(),
        ReadMeterSkill(),
        SetSwitchSkill(),
        SetLevelSkill(),
        SetSceneSkill(),
        EmergencyStopSkill(),
    ]


def build_runtime(
    config_dir: str | Path = "config",
    *,
    factory: TransportFactory | None = None,
    verify_readback: bool = True,
    skills: list[Skill[Any]] | None = None,
    settings: RuntimeSettings | None = None,
) -> Runtime:
    """从配置目录装配一套运行时。**不连接设备**——调用方负责 `await rt.start()`。"""
    root = Path(config_dir)
    profiles = load_devices(root / DEVICES_DIRNAME)
    policy_config = load_policy(root / POLICY_FILENAME)
    runtime_settings = settings if settings is not None else load_runtime_settings(root)

    registry = DeviceRegistry.build(profiles, factory or default_transport_factory)
    resolver = load_signals(root / SIGNALS_FILENAME, registry)
    scenes = load_scenes(root / SCENES_FILENAME)
    validate_scenes(scenes, resolver)
    secret_text = os.environ.get(CONFIRM_SECRET_ENV)
    policy = PolicyEngine(
        policy_config,
        registry,
        secret=secret_text.encode("utf-8") if secret_text else None,
    )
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
    gateway = CommandGateway(registry, policy, shadow, audit, verify_readback=verify_readback)
    skill_registry = SkillRegistry(skills if skills is not None else default_skills())

    poller: StatePoller | None = None
    refresh = runtime_settings.state_refresh
    if refresh.mode == "poll":
        points = [
            (device.id, spec.name)
            for device in registry.all()
            for spec in device.profile.points.values()
        ]
        if len(points) > refresh.max_full_poll_points:
            # 全量轮询在点很多时会把总线打满、拖慢写入。缩到「互锁条件点 +
            # 可写点」：前者是 fail-closed 判定必须新鲜的，后者是人/模型会动的。
            # 只读观测点不再刷新，由 stale_after 自然判陈旧（aged/snapshot），
            # 而不是主动改写成 stale——刚写入/刚读到的好读数不该被打回旧值。
            watched = policy.watch_points()
            narrowed = [
                (device.id, spec.name)
                for device in registry.all()
                for spec in device.profile.points.values()
                if (device.id, spec.name) in watched or spec.effective_writable
            ]
            logger.warning(
                "点数为 %s，超过 max_full_poll_points=%s；后台轮询缩小到 %s 个"
                "（互锁条件点 + 可写点），其余点按 stale_after 判陈旧",
                len(points),
                refresh.max_full_poll_points,
                len(narrowed),
            )
            points = narrowed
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
        scenes=scenes,
        config_dir=root,
        settings=runtime_settings,
        poller=poller,
    )
