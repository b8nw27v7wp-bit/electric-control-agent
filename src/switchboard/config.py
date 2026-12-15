"""配置装载与运行时装配。

一份 `config/` 目录 → 一个可以直接用的 `Runtime`。
测试可以把 `factory` 换成 mock，整个装配链路不需要任何硬件。
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver, SignalConfig, empty_resolver
from switchboard.errors import PolicyConfigError, ProfileError, SettingsError, SignalError
from switchboard.gateway import CommandGateway
from switchboard.history import HistoryError, HistoryStore
from switchboard.models import SceneConfig, TransportKind
from switchboard.policy.audit import AuditLog, JsonlSink
from switchboard.policy.engine import (
    InterlockRule,
    PolicyConfig,
    PolicyEngine,
    RuleBase,
    ScopedRule,
)
from switchboard.settings import RuntimeSettings, load_runtime_settings
from switchboard.skills.base import Skill
from switchboard.skills.builtin.emergency import EmergencyStopSkill
from switchboard.skills.builtin.history_data import QueryHistorySkill, UpdateHistorySkill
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

#: 确认密钥的最小长度（字节）。短密钥可被离线爆破，伪造任意确认 token。
MIN_CONFIRM_SECRET_BYTES = 32

#: 启动预热的**总**预算（秒）。超过后剩余设备交给后台刷新，HTTP 不无限等待。
PREWARM_BUDGET_S = 15.0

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
    #: 对话记录与用电历史。未启用时为 None，Web 接口返回 `enabled=false`。
    history: HistoryStore | None = None
    _started: bool = field(default=False, repr=False)
    _start_results: dict[str, str | None] = field(default_factory=dict, repr=False)
    _start_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def start(self, *, prewarm: bool = True) -> dict[str, str | None]:
        """连接全部设备并预热影子状态。可重复调用（HTTP 生命周期与测试共用）。

        预热不是可选项：互锁 fail-closed，没有初始读数会拒绝一切写入。
        `state_refresh.mode == "poll"` 时在预热后启动后台刷新。

        `prewarm=False` 是**急停专用**启动路径：只连接设备，不读全部点、
        不起后台轮询。总线慢或有设备离线时，全量预热能让 `switchboard stop`
        等几十秒才发出第一条断开命令，与"急停不排队"冲突。
        """
        async with self._start_lock:
            if self._started:
                return dict(self._start_results)
            results = await self.registry.connect_all()
            for device_id, error in results.items():
                if error:
                    # 连不上的设备不保留上次进程的读数：那些值已经无法核对。
                    self.shadow.forget(device_id)
            await self.audit.start()
            if prewarm:
                await self._prewarm(results)
                if self.poller is not None:
                    await self.poller.start()
            self._started = True
            self._start_results = dict(results)
            return results

    async def _prewarm(self, connect: dict[str, str | None]) -> None:
        """并发预热各设备；先 probe 一次，连不通的设备不必等全部点超时。"""

        async def _one(device: Any) -> None:
            if connect.get(device.id):
                return
            try:
                if not await device.probe():
                    logger.warning(
                        "设备 %s 探测失败，跳过初始预热（互锁将 fail-closed）", device.id
                    )
                    return
                await self.gateway.refresh(device.id)
            except Exception as exc:  # noqa: BLE001 - 单设备预热失败不能击穿启动
                logger.warning("预热设备 %s 失败：%s", device.id, exc)

        try:
            await asyncio.wait_for(
                asyncio.gather(*(_one(device) for device in self.registry.all())),
                timeout=PREWARM_BUDGET_S,
            )
        except TimeoutError:
            logger.warning(
                "初始预热超过 %ss 预算，未完成的设备由后台刷新继续补齐", PREWARM_BUDGET_S
            )

    async def stop(self) -> None:
        async with self._start_lock:
            if not self._started:
                return
            self._started = False
            if self.poller is not None:
                await self.poller.stop()
            await self.audit.stop()
            await self.registry.close_all()

    def reset_estop(self) -> None:
        """复位急停闩锁；调用前必须由人确认现场安全。"""
        self.gateway.reset_estop()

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


def load_policy(path: Path, registry: DeviceRegistry | None = None) -> PolicyConfig:
    """装载策略。给了 registry 时，装载期校验规则引用的设备/点都存在。

    引用校验不能省：`deny.device` 拼一个字母，互锁**永远不命中**（fail-open）；
    `when.device` 拼错，目标点被永久拒绝。两种都要在启动时炸，而不是现场才发现。
    """
    if not path.exists():
        logger.warning(
            "策略文件不存在：%s。站点互锁/确认规则为空"
            "（档案级量程与 min_interval 仍然生效）",
            path,
        )
        return PolicyConfig()
    raw = _read_yaml(path)
    try:
        config = PolicyConfig.model_validate(raw)
    except Exception as exc:
        raise PolicyConfigError(f"{path.name} 策略非法: {exc}") from exc
    if registry is not None:
        validate_policy(config, registry)
    return config


def _check_device(registry: DeviceRegistry, device_id: str, rule_id: str) -> None:
    if device_id not in registry:
        known = "、".join(registry.ids()) or "（无）"
        raise PolicyConfigError(
            f"策略规则 {rule_id!r} 引用了不存在的设备 {device_id!r}；已注册: {known}"
        )


def _check_point(registry: DeviceRegistry, device_id: str, point: str, rule_id: str) -> None:
    try:
        registry.get(device_id).spec(point)
    except ProfileError as exc:
        raise PolicyConfigError(f"策略规则 {rule_id!r} 引用了不存在的点: {exc}") from None


def _check_scope(rule: ScopedRule, registry: DeviceRegistry) -> None:
    """校验 `device` / `points`。device 为空时，point 至少要存在于某台设备。"""
    if rule.device is not None:
        _check_device(registry, rule.device, rule.id)
        for point in rule.points:
            _check_point(registry, rule.device, point, rule.id)
        return
    for point in rule.points:
        if not any(point in device.profile.points for device in registry.all()):
            raise PolicyConfigError(
                f"策略规则 {rule.id!r} 引用的点 {point!r} 不存在于任何设备"
            )


def validate_policy(config: PolicyConfig, registry: DeviceRegistry) -> None:
    """装载期校验每条规则引用的设备与点。"""
    for rule in config.rules:
        if isinstance(rule, InterlockRule):
            _check_device(registry, rule.when.device, rule.id)
            _check_point(registry, rule.when.device, rule.when.point, rule.id)
            _check_device(registry, rule.deny.device, rule.id)
            for point in rule.deny.points:
                _check_point(registry, rule.deny.device, point, rule.id)
        elif isinstance(rule, ScopedRule):
            _check_scope(rule, registry)
        elif isinstance(rule, RuleBase):  # pragma: no cover - 当前类型已穷尽
            raise PolicyConfigError(f"未知策略规则类型: {type(rule).__name__}")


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


def _confirm_secret() -> bytes | None:
    """读取跨进程确认密钥。弱密钥直接拒绝：拿到一个已签发 token 的人
    可以用短密钥离线爆破，伪造任意 `设备|点|值` 的确认 token。"""
    secret_text = os.environ.get(CONFIRM_SECRET_ENV)
    if not secret_text:
        return None
    secret = secret_text.encode("utf-8")
    if len(secret) < MIN_CONFIRM_SECRET_BYTES:
        raise SettingsError(
            f"{CONFIRM_SECRET_ENV} 至少需要 {MIN_CONFIRM_SECRET_BYTES} 字节，"
            f"当前 {len(secret)} 字节；弱密钥可被离线爆破"
        )
    return secret


def default_skills() -> list[Skill[Any]]:
    return [
        ListDevicesSkill(),
        ReadMeterSkill(),
        SetSwitchSkill(),
        SetLevelSkill(),
        SetSceneSkill(),
        QueryHistorySkill(),
        UpdateHistorySkill(),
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
    runtime_settings = settings if settings is not None else load_runtime_settings(root)

    # 设备先于策略：策略规则引用的设备/点要在装载期拿 registry 校验。
    registry = DeviceRegistry.build(profiles, factory or default_transport_factory)
    policy_config = load_policy(root / POLICY_FILENAME, registry)
    resolver = load_signals(root / SIGNALS_FILENAME, registry)
    scenes = load_scenes(root / SCENES_FILENAME)
    validate_scenes(scenes, resolver)
    secret = _confirm_secret()
    policy = PolicyEngine(policy_config, registry, secret=secret)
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

    history: HistoryStore | None = None
    history_settings = runtime_settings.history
    if history_settings.enabled:
        history_root = Path(history_settings.dir)
        if not history_root.is_absolute():
            # 与审计一致：相对路径以项目根（配置目录的上一级）为基准。
            history_root = root.resolve().parent / history_root
        try:
            history = HistoryStore(
                history_root,
                chat_keep=history_settings.chat_keep,
                sample_interval_s=history_settings.sample_interval_s,
                retention_days=history_settings.retention_days,
            )
        except HistoryError as exc:
            # 历史库打不开不能拖垮 Runtime：`switchboard stop` 也必须能启动。
            logger.warning("使用历史不可用，已降级为关闭：%s", exc)
            history = None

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
        scenes=scenes,
        config_dir=root,
        settings=runtime_settings,
        poller=poller,
        history=history,
    )
