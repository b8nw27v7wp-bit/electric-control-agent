"""配置装载与运行时装配。

一份 `config/` 目录 → 一个可以直接用的 `Runtime`。
测试可以把 `factory` 换成 mock，整个装配链路不需要任何硬件。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver, SignalConfig, empty_resolver
from switchboard.errors import PolicyConfigError, ProfileError, SettingsError, SignalError
from switchboard.estop_state import SqliteEstopState
from switchboard.gateway import CommandGateway
from switchboard.history import HistoryError, HistoryStore
from switchboard.models import SceneConfig, TransportKind
from switchboard.policy.audit import AuditLog, JsonlSink
from switchboard.policy.engine import (
    InterlockRule,
    PolicyConfig,
    PolicyEngine,
    RangeRule,
    RuleBase,
    ScopedRule,
)
from switchboard.scheduling.store import ScheduleStore
from switchboard.settings import RuntimeSettings, load_runtime_settings
from switchboard.skills.base import Skill
from switchboard.skills.builtin.emergency import EmergencyStopSkill
from switchboard.skills.builtin.history_data import QueryHistorySkill, UpdateHistorySkill
from switchboard.skills.builtin.meter import ListDevicesSkill, ReadMeterSkill
from switchboard.skills.builtin.scene import SetSceneSkill
from switchboard.skills.builtin.schedule import (
    CancelScheduleSkill,
    CreateScheduleSkill,
    ListSchedulesSkill,
    PlanWeatherScheduleSkill,
)
from switchboard.skills.builtin.switch import (
    SetLevelSkill,
    SetSwitchesSkill,
    SetSwitchSkill,
    SetValueSkill,
)
from switchboard.skills.builtin.temperature import (
    ApplyWeatherSetpointSkill,
    GetWeatherSkill,
    SetTemperatureSkill,
)
from switchboard.skills.registry import SkillRegistry
from switchboard.state.poller import StatePoller
from switchboard.state.shadow import ShadowState
from switchboard.transport.base import Transport, TransportConfig, TransportFactory
from switchboard.transport.mock import MockTransport
from switchboard.weather.service import WeatherService, build_weather_service

DEVICES_DIRNAME = "devices"
POLICY_FILENAME = "policy.yaml"
SIGNALS_FILENAME = "signals.yaml"
SCENES_FILENAME = "scenes.yaml"

#: 确认 token 的签名密钥环境变量。设置后，同一密钥的多个进程（CLI `set` 与
#: `set --confirm`）可以互相校验 token；不设置则每个进程随机生成，进程退出即失效。
# Bandit B105 误报：这是环境变量名，不是口令。
CONFIRM_SECRET_ENV = "SWITCHBOARD_CONFIRM_SECRET"  # nosec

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
    #: 天气服务（config/weather.yaml）；未配置时为 None。
    weather: WeatherService | None = None
    #: 定时任务存储；调度器未启用或初始化失败时为 None。
    scheduler_store: ScheduleStore | None = None
    _started: bool = field(default=False, repr=False)
    _prewarmed: bool = field(default=False, repr=False)
    _start_results: dict[str, str | None] = field(default_factory=dict, repr=False)
    _start_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    #: 串行化策略热更新的"应用"阶段：保证 seq 比较与替换原子。
    _reload_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    #: 递增的重载请求序号与已应用序号：慢加载的旧快照不得覆盖新快照。
    _reload_seq: int = field(default=0, repr=False)
    _reload_applied_seq: int = field(default=0, repr=False)

    async def start(self, *, prewarm: bool = True) -> dict[str, str | None]:
        """连接全部设备并预热影子状态。可重复调用（HTTP 生命周期与测试共用）。

        预热不是可选项：互锁 fail-closed，没有初始读数会拒绝一切写入。
        `state_refresh.mode == "poll"` 时在预热后启动后台刷新。

        `prewarm=False` 是**急停专用**启动路径：只连接设备，不读全部点、
        不起后台轮询。总线慢或有设备离线时，全量预热能让 `switchboard stop`
        等几十秒才发出第一条断开命令，与"急停不排队"冲突。之后若同一
        Runtime 再以 `prewarm=True` 调用 `start()`，会补做预热并启动 poller，
        而不是因为已连接过就直接跳过。

        契约：启动过程中任一阶段抛错或被取消时，回滚已连接的传输层、审计
        writer 与 poller，不把半启动状态的资源留给调用方；`stop()` 随后调用
        仍安全。
        """
        async with self._start_lock:
            if self._started:
                if prewarm and not self._prewarmed:
                    results = dict(self._start_results)
                    await self._prewarm(results)
                    if self.poller is not None:
                        await self.poller.start()
                    self._prewarmed = True
                return dict(self._start_results)
            try:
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
                self._prewarmed = prewarm
                self._start_results = dict(results)
                return results
            except BaseException:
                # 失败/取消也要释放已打开的资源：不能因为 _started 还没置 True
                # 让调用方的 stop() 变成空操作。
                self._started = False
                self._prewarmed = False
                if self.poller is not None:
                    with contextlib.suppress(Exception):
                        await self.poller.stop()
                with contextlib.suppress(Exception):
                    await self.audit.stop()
                with contextlib.suppress(Exception):
                    await self.registry.close_all()
                raise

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
            self._prewarmed = False
            if self.poller is not None:
                await self.poller.stop()
            await self.audit.stop()
            await self.registry.close_all()

    def reset_estop(self) -> None:
        """复位急停闩锁；调用前必须由人确认现场安全。"""
        self.gateway.reset_estop()

    # -- 策略热更新 -------------------------------------------------------- #

    def policy_summary(self) -> dict[str, Any]:
        """当前策略的只读摘要。用于 `/api/health` 与重载回执，确认新配置已生效。"""
        config = self.policy.config
        return {
            "rules": len(config.rules),
            "rule_ids": [rule.id for rule in config.rules],
            "confirm_threshold": config.confirm_threshold.name.lower(),
            "max_points_per_command": config.max_points_per_command,
            "confirm_ttl_s": config.confirm_ttl_s,
        }

    def reload_policy(self, *, actor: str = "system:policy-reload") -> PolicyConfig:
        """同步重载 `policy.yaml`。

        契约：解析或引用校验失败时抛 `PolicyConfigError`，**旧策略保持不变**，
        并记一条 `policy_reload_failed` 系统事件；成功后记 `policy_reload`。
        只替换策略对象，不重连设备、不动影子状态、不重置确认密钥。
        阻塞文件 IO；异步调用方应使用 `reload_policy_async()`。

        文件缺失、或装载后一条规则都没有而当前策略非空时，同样按失败处理：
        启动时容忍"没有策略文件"是为了离线配置，但运行中的热更新不能把
        互锁/确认规则**静默清空**（fail-open）。
        """
        try:
            config = self._load_policy_for_reload()
        except PolicyConfigError as exc:
            self._record_policy_reload_failed(actor, exc)
            raise
        return self._apply_policy(config, actor)

    async def reload_policy_async(
        self, *, actor: str = "system:policy-reload"
    ) -> PolicyConfig:
        """在事件循环外读文件、在循环内原子替换，避免阻塞异步服务。

        审计与安全语义与 `reload_policy()` 一致（含空策略拒绝）；
        审计事件本身只入队，不阻塞策略替换。

        并发与文件变化防护：每次重载领取递增序号并记录文件读写前后的摘要。
        慢加载期间如果更新的重载已完成应用（或文件在装载期间被改写），
        本次旧快照**不会**被应用；前者记一条 `policy_reload_failed` 并返回
        当前已生效的新策略，后者抛 `PolicyConfigError` 让调用方重试。
        """
        self._reload_seq += 1
        seq = self._reload_seq
        path = self.config_dir / POLICY_FILENAME
        try:
            before_digest = await asyncio.to_thread(_file_digest, path)
            config = await asyncio.to_thread(self._load_policy_for_reload)
        except PolicyConfigError as exc:
            self._record_policy_reload_failed(actor, exc)
            raise
        async with self._reload_lock:
            if seq < self._reload_applied_seq:
                superseded = PolicyConfigError(
                    "策略重载已被更新的重载取代，本次旧快照未应用"
                )
                self._record_policy_reload_failed(actor, superseded)
                return self.policy.config
            after_digest = await asyncio.to_thread(_file_digest, path)
            if before_digest != after_digest:
                changed = PolicyConfigError(
                    f"{POLICY_FILENAME} 在装载期间被修改，旧快照未应用；请重试"
                )
                self._record_policy_reload_failed(actor, changed)
                raise changed
            self._reload_applied_seq = seq
            return self._apply_policy(config, actor)

    def _load_policy_for_reload(self) -> PolicyConfig:
        """装载并做热更新特有的安全检查。失败抛 `PolicyConfigError`。"""
        path = self.config_dir / POLICY_FILENAME
        if not path.exists():
            # `load_policy` 对缺失文件返回空策略（启动时的离线语义）；
            # 热更新把"文件不见了"当成事故，不当作"清空规则"。
            raise PolicyConfigError(
                f"{POLICY_FILENAME} 不存在（{path}）；拒绝用空策略替换，原策略继续生效"
            )
        config = load_policy(path, self.registry)
        current = self.policy.config
        if not config.rules and current.rules:
            raise PolicyConfigError(
                f"{POLICY_FILENAME} 装载后没有任何规则，而当前生效 {len(current.rules)} 条；"
                "拒绝用空策略替换（会静默丢掉全部互锁/确认），原策略继续生效。"
                "确实要清空规则请改文件后重启进程"
            )
        return config

    def _apply_policy(self, config: PolicyConfig, actor: str) -> PolicyConfig:
        self.policy.reload(config)
        summary = self.policy_summary()
        self.audit.record_event(
            "policy_reload",
            actor=actor,
            detail=f"策略热更新：{summary['rules']} 条规则",
            data=summary,
        )
        logger.info(
            "策略已热更新：%s 条规则，确认阈值 %s",
            len(config.rules),
            config.confirm_threshold.name.lower(),
        )
        return config

    def _record_policy_reload_failed(
        self, actor: str, error: PolicyConfigError
    ) -> None:
        message = str(error)
        self.audit.record_event(
            "policy_reload_failed",
            actor=actor,
            detail=message,
            data={"error": message},
        )
        logger.warning("策略热更新失败，继续使用旧策略：%s", message)

    def pause_refresh(self) -> None:
        """急停前暂停后台刷新；在途读帧仍会完成，最多等一帧。"""
        if self.poller is not None:
            self.poller.pause()

    def resume_refresh(self) -> None:
        if self.poller is not None:
            self.poller.resume()


def _file_digest(path: Path) -> str | None:
    """策略文件内容摘要；不存在返回 None（顺序比较用）。"""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


# --------------------------------------------------------------------------- #
# YAML
# --------------------------------------------------------------------------- #


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProfileError(f"配置文件不存在: {path}") from None
    except UnicodeDecodeError as exc:
        # 被截断/混入二进制的内容不是合法 UTF-8：同样是配置问题，
        # 热更新接口按 PolicyConfigError 映射为 400，不能漏成 500。
        raise ProfileError(f"配置文件不是合法 UTF-8: {path}: {exc}") from exc
    except OSError as exc:
        # 权限不足、路径是目录等：与"文件不存在"一样是配置问题，
        # 不能让热更新接口把它漏成 500。
        raise ProfileError(f"配置文件无法读取: {path}: {exc}") from exc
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
    try:
        raw = _read_yaml(path)
    except ProfileError as exc:
        # 策略文件读不了/不是映射，和「规则非法」是同一类配置错误：
        # 热更新接口按 PolicyConfigError 映射为 400，不能漏成 500。
        raise PolicyConfigError(f"{path.name} 策略文件无法读取: {exc}") from exc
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
            if isinstance(rule, RangeRule):
                _check_range_targets_numeric(rule, registry)
        elif isinstance(rule, RuleBase):  # pragma: no cover - 当前类型已穷尽
            raise PolicyConfigError(f"未知策略规则类型: {type(rule).__name__}")


def _check_range_targets_numeric(rule: RangeRule, registry: DeviceRegistry) -> None:
    """range 规则只作用于数值点：位点没有大小比较，静默忽略等于保护失效。"""
    bit_targets: list[str] = []
    if rule.device is not None:
        device = registry.get(rule.device)
        names = rule.points or list(device.profile.points)
        for name in names:
            if device.spec(name).kind.is_bit:
                bit_targets.append(f"{device.id}.{name}")
    else:
        for device in registry.all():
            for name, spec in device.profile.points.items():
                if (not rule.points or name in rule.points) and spec.kind.is_bit:
                    bit_targets.append(f"{device.id}.{name}")
    if bit_targets:
        preview = "、".join(sorted(bit_targets)[:5])
        raise PolicyConfigError(
            f"策略规则 {rule.id!r} 是 range 规则，但指向了位点 {preview}；"
            "位点只有开/关，不支持数值量程规则"
        )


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
        SetSwitchesSkill(),
        SetLevelSkill(),
        SetValueSkill(),
        SetSceneSkill(),
        SetTemperatureSkill(),
        GetWeatherSkill(),
        ApplyWeatherSetpointSkill(),
        CreateScheduleSkill(),
        ListSchedulesSkill(),
        CancelScheduleSkill(),
        PlanWeatherScheduleSkill(),
        QueryHistorySkill(),
        UpdateHistorySkill(),
        EmergencyStopSkill(),
    ]


def _estop_hook(store: ScheduleStore) -> Callable[[str, str], None]:
    """急停时推进调度库共享代次并作废所有已批准任务（从任何入口）。"""

    def hook(actor: str, reason: str) -> None:
        store.register_estop(
            actor=actor, reason=reason or "急停触发，任务授权已失效"
        )

    return hook


def _schedule_estop_generation_reader(
    path: Path,
) -> Callable[[], int | None]:
    """读取调度库里的当前共享急停代次；查询失败返回 None（fail-closed）。"""

    def read() -> int | None:
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT value FROM schedule_meta WHERE key = 'estop_generation'"
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return None

    return read


def build_runtime(
    config_dir: str | Path = "config",
    *,
    factory: TransportFactory | None = None,
    verify_readback: bool = True,
    skills: list[Skill[Any]] | None = None,
    settings: RuntimeSettings | None = None,
    include_scheduler: bool = True,
) -> Runtime:
    """从配置目录装配一套运行时。**不连接设备**——调用方负责 `await rt.start()`。

    `include_scheduler=False` 时跳过 `ScheduleStore` 的同步 SQLite 初始化与急停钩子，
    用于 `switchboard stop`：急停与共享急停代次仍独立于调度库生效（调度任务的旧
    授权会因共享代次不匹配被拒绝/标记重批），但置位硬件急停前不再等待调度库锁。
    """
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

    weather = build_weather_service(root)

    scheduler_store: ScheduleStore | None = None
    scheduler_settings = runtime_settings.scheduler
    schedule_path = Path(scheduler_settings.path)
    if not schedule_path.is_absolute():
        # 与审计/历史一致：相对路径以项目根（配置目录的上一级）为基准。
        schedule_path = root.resolve().parent / schedule_path

    # 急停闩锁/代次跨进程共享：CLI `stop` 与运行中的 serve 必须读写同一份状态，
    # 因此它**独立于** scheduler.enabled 与调度库是否可用。默认落在调度库同目录。
    # 显式注入 RuntimeSettings 的调用方（测试/嵌入/`selftest`）若未指定
    # `estop_state` 且调度器关闭，则不接入共享文件，避免自检把生产闩锁留在置位。
    estop_settings = runtime_settings.estop_state
    explicit_settings = settings is not None
    estop_shared_enabled = estop_settings.enabled and (
        not explicit_settings
        or "estop_state" in runtime_settings.model_fields_set
        or scheduler_settings.enabled
    )
    estop_state_path = schedule_path.parent / "estop_state.db"
    if estop_settings.path:
        custom = Path(estop_settings.path)
        estop_state_path = custom if custom.is_absolute() else root.resolve().parent / custom
    if estop_shared_enabled:
        try:
            gateway.set_estop_state(SqliteEstopState(estop_state_path))
        except Exception as exc:  # noqa: BLE001 - 共享急停不可用时至少保留本地闩锁
            logger.error(
                "跨进程共享急停状态初始化失败（%s），仅进程内闩锁生效：%s",
                estop_state_path,
                exc,
            )

    if scheduler_settings.enabled and include_scheduler:
        try:
            scheduler_store = ScheduleStore(
                schedule_path,
                timezone=scheduler_settings.timezone,
                approval_ttl_days=scheduler_settings.approval_ttl_days,
                default_catch_up_grace_s=scheduler_settings.default_catch_up_grace_s,
                estop_state_path=estop_state_path if estop_shared_enabled else None,
            )
            gateway.set_estop_hook(_estop_hook(scheduler_store))
            gateway.set_grant_verifier(scheduler_store.get_write_grant)
            gateway.set_grant_generation_provider(
                _schedule_estop_generation_reader(schedule_path)
            )
        except Exception as exc:  # noqa: BLE001 - 调度存储故障不能拖垮设备读写
            logger.warning("定时任务存储不可用，已降级为关闭：%s", exc)
            scheduler_store = None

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
        weather=weather,
        scheduler_store=scheduler_store,
    )
