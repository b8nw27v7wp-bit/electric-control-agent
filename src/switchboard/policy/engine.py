"""策略引擎。

**纯函数**：`(command, context) → PolicyDecision`。
不起 IO、不产生副作用、不改状态。这样才能单测、回放、以及在事故后复现判定。

判定顺序见 `docs/policy-spec.md`，短路求值：命中即停。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import secrets
import string as _string
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import ProfileError
from switchboard.models import (
    DeviceCommand,
    PointReading,
    PointValue,
    PolicyDecision,
    Quality,
    RiskLevel,
    utcnow,
)

PointKey = tuple[str, str]


@dataclass(frozen=True)
class TokenInfo:
    """已签名确认 token 的载荷。`issued` 为签发时刻的 Unix 秒（微秒精度）。"""

    rule_id: str
    risk: RiskLevel
    issued: float
    expires: float
    #: 签发时命中的**全部**确认规则 id。确认复核跳过它们，但任何新增的
    #: 确认规则仍会让旧 token 失效。
    rule_ids: tuple[str, ...] = ()

    @property
    def confirmed_rule_ids(self) -> tuple[str, ...]:
        return self.rule_ids or (self.rule_id,)

# ---- 规则 ------------------------------------------------------------------ #


#: 网关/策略内部使用的判定 rule_id。策略规则不得与之重名，否则审计无法区分
#: 「命中了配置的规则」与「被内建检查拒绝」。
_RESERVED_RULE_IDS = frozenset(
    {
        "static",
        "range",
        "device_state",
        "estop_latch",
        "estop_abort",
        "batch_size",
        "min_interval",
        "risk_threshold",
        "duplicate_point",
        "confirm_token",
    }
)


def _parse_risk(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return RiskLevel[value.strip().upper()]
        except KeyError:
            valid = "、".join(level.name.lower() for level in RiskLevel)
            raise ValueError(f"未知风险等级 {value!r}；可选: {valid}") from None
    return value


def _require_finite_float(value: float, label: str) -> float:
    """配置里的阈值/时长必须是有限数值：NaN/Inf 会让比较恒 False（fail-open）。"""
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{label} 必须是有限数值，收到 {value!r}")
    return numeric


class RuleBase(BaseModel):
    #: extra="forbid"：`risk_at_leat` 之类拼错的安全字段不能静默失效。
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(description="规则 id，进审计日志与确认 token；不得含 '.'")
    reason: str = ""

    @field_validator("id")
    @classmethod
    def _no_dots(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("规则 id 不能为空")
        if value != value.strip():
            raise ValueError("规则 id 不能包含首尾空白")
        if "." in value or "|" in value:
            raise ValueError("规则 id 不得包含 '.' 或 '|'（会破坏确认 token 编码）")
        if value in _RESERVED_RULE_IDS:
            raise ValueError(f"规则 id {value!r} 是内建判定保留名，请换一个 id")
        return value


class ScopedRule(RuleBase):
    """作用于「设备 + 点集合」的规则。两者都留空表示全局。"""

    device: str | None = None
    points: list[str] = Field(default_factory=list)

    def applies(self, device_id: str, point: str) -> bool:
        if self.device is not None and self.device != device_id:
            return False
        return not self.points or point in self.points


class RangeRule(ScopedRule):
    type: Literal["range"] = "range"
    min: float | None = None
    max: float | None = None

    @field_validator("min", "max")
    @classmethod
    def _finite_bounds(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return _require_finite_float(value, "量程阈值")

    @model_validator(mode="after")
    def _ordered_bounds(self) -> Self:
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(
                f"range 规则 {self.id!r}: min({self.min}) 不能大于 max({self.max})"
            )
        return self


class InterlockCondition(BaseModel):
    """互锁的触发条件：`当 <device>.<point> 满足 <比较> 时`。"""

    model_config = ConfigDict(frozen=True, populate_by_name=True, extra="forbid")

    device: str
    point: str

    equals: PointValue | None = None
    above: float | None = None
    below: float | None = None
    in_: tuple[PointValue, ...] | None = Field(default=None, alias="in")

    @field_validator("above", "below")
    @classmethod
    def _finite_thresholds(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return _require_finite_float(value, "互锁阈值")

    @field_validator("equals")
    @classmethod
    def _finite_equals(cls, value: PointValue | None) -> PointValue | None:
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"互锁条件 equals 必须是有限数值，收到 {value!r}")
        return value

    @field_validator("in_")
    @classmethod
    def _finite_in(
        cls, value: tuple[PointValue, ...] | None
    ) -> tuple[PointValue, ...] | None:
        if value is None:
            return None
        for item in value:
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError(f"互锁条件 in 含非有限数值 {item!r}")
        return value

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        given = [
            self.equals is not None,
            self.above is not None,
            self.below is not None,
            self.in_ is not None,
        ]
        if sum(given) != 1:
            raise ValueError(
                f"互锁条件 {self.device}.{self.point} 必须且只能指定 "
                "equals / above / below / in 之一"
            )
        return self

    def matches(self, reading: PointReading | None) -> bool:
        """条件是否成立。

        **fail-closed**：读不到、或读数 stale/error，一律视为条件成立。
        读不到总闸状态时，不能假设它是安全的。
        """
        if reading is None or reading.quality is not Quality.GOOD:
            return True
        value = reading.value
        if not isinstance(value, bool):
            try:
                if not math.isfinite(float(value)):
                    # NaN/Inf 与任何阈值比较都是 False（above/below 会 fail-open）。
                    # 不可信的读数按"条件成立"处理。
                    return True
            except (TypeError, ValueError, OverflowError):
                return True
        try:
            if self.equals is not None:
                return value == self.equals
            if self.above is not None:
                return float(value) > self.above
            if self.below is not None:
                return float(value) < self.below
            if self.in_ is not None:
                return value in self.in_
        except (TypeError, ValueError, OverflowError):
            return True  # 类型对不上，按成立处理
        return False


class InterlockTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    device: str
    points: list[str] = Field(default_factory=list)

    def covers(self, device_id: str, point: str) -> bool:
        return self.device == device_id and (not self.points or point in self.points)


class InterlockRule(RuleBase):
    type: Literal["interlock"] = "interlock"
    when: InterlockCondition
    deny: InterlockTarget


class MinIntervalRule(ScopedRule):
    type: Literal["min_interval"] = "min_interval"
    seconds: float = Field(default=0.5, gt=0)

    @field_validator("seconds", mode="before")
    @classmethod
    def _coerce_duration(cls, value: Any) -> Any:
        if isinstance(value, str):
            from switchboard.devices.profile import parse_duration

            return parse_duration(value).total_seconds()
        return value

    @field_validator("seconds")
    @classmethod
    def _finite_seconds(cls, value: float) -> float:
        numeric = _require_finite_float(value, "min_interval.seconds")
        if numeric > 86400 * 365:
            raise ValueError(
                f"min_interval.seconds 过大（{numeric}），最多一年（31536000s）"
            )
        return numeric

    @property
    def interval(self) -> timedelta:
        return timedelta(seconds=self.seconds)


class RequireConfirmRule(ScopedRule):
    type: Literal["require_confirm"] = "require_confirm"
    risk_at_least: RiskLevel = RiskLevel.HIGH

    @field_validator("risk_at_least", mode="before")
    @classmethod
    def _risk(cls, value: Any) -> Any:
        return _parse_risk(value)


PolicyRule = Annotated[
    RangeRule | InterlockRule | MinIntervalRule | RequireConfirmRule,
    Field(discriminator="type"),
]


class PolicyConfig(BaseModel):
    """`config/policy.yaml` 的模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    confirm_threshold: RiskLevel = RiskLevel.HIGH
    max_points_per_command: int = Field(
        default=12,
        ge=1,
        description="单次 Skill 操作最多影响多少个点；场景类操作集中在这里设上限",
    )
    confirm_ttl_s: float = Field(default=120.0, gt=0)
    rules: list[PolicyRule] = Field(default_factory=list)

    @field_validator("confirm_threshold", mode="before")
    @classmethod
    def _threshold(cls, value: Any) -> Any:
        return _parse_risk(value)

    @field_validator("confirm_ttl_s")
    @classmethod
    def _finite_ttl(cls, value: float) -> float:
        numeric = _require_finite_float(value, "confirm_ttl_s")
        if numeric > 86400 * 365:
            raise ValueError(
                f"confirm_ttl_s 过大（{numeric}），最多一年（31536000s）"
            )
        return numeric

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        seen: set[str] = set()
        for rule in self.rules:
            if rule.id in seen:
                raise ValueError(f"策略规则 id 重复: {rule.id}")
            seen.add(rule.id)
        return self


# ---- 上下文 ---------------------------------------------------------------- #


@dataclass(frozen=True)
class PolicyContext:
    """一次判定的全部输入。冻结它，保证一次批量判定看到的是同一个世界。

    `last_writes` 与 `now` 都是**单调时钟秒**（`time.monotonic()` 口径）：
    墙钟回拨不能让一次刚发生的写入看起来"很久以前"，从而绕过频率保护。
    """

    snapshot: Mapping[PointKey, PointReading]
    last_writes: Mapping[PointKey, float] = field(default_factory=dict)
    risk: RiskLevel = RiskLevel.LOW
    batch_size: int = 1
    now: float = field(default_factory=time.monotonic)
    #: 急停路径。只由 `CommandGateway.emergency_stop()` 置位；
    #: 它不是 `DeviceCommand` 的字段，普通调用方无法伪造。
    emergency: bool = False


# ---- 引擎 ------------------------------------------------------------------ #


class PolicyEngine:
    def __init__(
        self,
        config: PolicyConfig,
        registry: DeviceRegistry,
        *,
        secret: bytes | None = None,
    ) -> None:
        self._config = config
        self._registry = registry
        #: 确认 token 的签名密钥。进程重启后旧 token 自动失效——这是刻意的。
        self._secret = secret or secrets.token_bytes(32)

    @property
    def config(self) -> PolicyConfig:
        return self._config

    def reload(self, config: PolicyConfig) -> None:
        """原子替换策略配置。

        契约：调用方必须先完成解析与引用校验（见 `config.load_policy`），
        本方法只做替换。`evaluate*` 是同步纯函数，事件循环内不会有 await
        插入，因此替换对正在进行的判定不可见——一次判定永远使用同一份配置。

        确认 token 的签名密钥**不**随之更换：已签发 token 在过期前仍可
        通过签名校验，但 `CommandGateway.confirm()` 会按新配置重新复核。
        """
        self._config = config

    def watch_points(self) -> frozenset[PointKey]:
        """互锁条件点。

        后台刷新至少覆盖这些点，否则互锁会在空闲时读到 stale 状态并 fail-closed。
        返回 `(device_id, point)` 集合，去重。
        """
        return frozenset(
            (rule.when.device, rule.when.point) for rule in self._rules(InterlockRule)
        )

    # -- 公共入口 ---------------------------------------------------------- #

    def evaluate(
        self,
        command: DeviceCommand,
        ctx: PolicyContext,
        *,
        ignore_confirm_rule: str | None = None,
        ignore_confirm_rules: Collection[str] | None = None,
        skip_confirm: bool = False,
        preview: bool = False,
    ) -> PolicyDecision:
        """单条判定。

        `ignore_confirm_rules` 仅供确认复核使用：跳过签发该 token 时命中的
        **全部**确认规则，让确认后的复核仍能看见其它规则（包括热更新新加的
        确认规则）。`ignore_confirm_rule` 保留为单条规则的兼容入口。

        `skip_confirm` 只由网关在核验了有效的无人值守任务授权后传入。它跳过确认
        环节，其余规则（量程、互锁、设备状态、写入间隔等）照常执行。

        `preview=True` 时签发的确认 token 标记为不可执行：只供 `--dry-run`
        展示，`verify_token_details()` / `confirm()` 一律拒绝。
        """
        return self._evaluate(
            command,
            ctx,
            batch_size=ctx.batch_size,
            ignore_confirm_rule=ignore_confirm_rule,
            ignore_confirm_rules=ignore_confirm_rules,
            skip_confirm=skip_confirm,
            token_purpose="preview" if preview else "confirm",
        )

    def evaluate_batch(
        self,
        commands: Sequence[DeviceCommand],
        ctx: PolicyContext,
        *,
        skip_confirm: bool = False,
    ) -> list[PolicyDecision]:
        """批量判定。

        整批共享同一个快照与批量大小——场景操作里"这批一共动 9 个点"
        是一个整体属性，不能按单条命令逐条判断。
        """
        if len(commands) > self._config.max_points_per_command and not ctx.emergency:
            reason = (
                f"单次操作影响 {len(commands)} 个点，超过上限 "
                f"{self._config.max_points_per_command}"
            )
            return [
                PolicyDecision.deny("batch_size", reason) for _ in commands
            ]
        return [
            self._evaluate(
                command, ctx, batch_size=len(commands), skip_confirm=skip_confirm
            )
            for command in commands
        ]

    def confirm_policy_fingerprint(self) -> str:
        """当前确认相关策略的稳定摘要。

        无人值守任务批准时记录该摘要；执行时摘要变化说明确认规则或全局阈值
        被改过，原授权自动失效，不能拿旧批准放行新规则。量程/互锁/频率规则
        不在此摘要内——它们本来就每次重新判定。
        """
        rules = []
        for rule in self._config.rules:
            if isinstance(rule, RequireConfirmRule):
                rules.append(
                    {
                        "id": rule.id,
                        "device": rule.device,
                        "points": rule.points,
                        "risk_at_least": int(rule.risk_at_least),
                    }
                )
        payload = {
            "confirm_threshold": int(self._config.confirm_threshold),
            "rules": sorted(rules, key=lambda item: str(item["id"])),
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    # -- 判定主流程 -------------------------------------------------------- #

    def _evaluate(
        self,
        command: DeviceCommand,
        ctx: PolicyContext,
        *,
        batch_size: int,
        ignore_confirm_rule: str | None = None,
        ignore_confirm_rules: Collection[str] | None = None,
        skip_confirm: bool = False,
        token_purpose: str = "confirm",
    ) -> PolicyDecision:
        ignored_confirm: set[str] = set(ignore_confirm_rules or ())
        if ignore_confirm_rule:
            ignored_confirm.add(ignore_confirm_rule)
        # 1. 静态检查：设备/点存在、可写、值类型正确
        try:
            device = self._registry.get(command.device_id)
            spec = device.spec(command.point)
        except ProfileError as exc:
            return PolicyDecision.deny("static", str(exc))

        if not spec.effective_writable:
            return PolicyDecision.deny(
                "static", f"{command.device_id}.{command.point} 是只读点"
            )
        if spec.kind.is_bit != isinstance(command.value, bool):
            kind_hint = "bool" if spec.kind.is_bit else "数值"
            return PolicyDecision.deny(
                "static", f"{command.point} 需要 {kind_hint} 值，收到 {command.value!r}"
            )

        # 2. 量程：档案量程与策略量程取交集，先到先拒
        if not isinstance(command.value, bool):
            # 非有限值不是可下发的工程值。编码层也会拒绝，这里在策略层
            # 先给出静态判定，避免它走到量程比较（NaN 的比较恒 False）。
            # 超大整数转 float 会 OverflowError：同样按静态拒绝，不能穿出异常。
            try:
                numeric = float(command.value)
            except (OverflowError, TypeError, ValueError):
                return PolicyDecision.deny(
                    "static",
                    f"{command.point} 的值超出可表示范围，收到 {command.value!r}",
                )
            if not math.isfinite(numeric):
                return PolicyDecision.deny(
                    "static", f"{command.point} 的值必须是有限数值，收到 {command.value!r}"
                )
            try:
                spec.check_range(numeric)
            except ProfileError as exc:
                return PolicyDecision.deny("range", str(exc))
            for rule in self._rules(RangeRule):
                if not rule.applies(command.device_id, command.point):
                    continue
                if rule.min is not None and numeric < rule.min:
                    return PolicyDecision.deny(
                        rule.id, f"{rule.reason or ''} 值 {numeric} 低于下限 {rule.min}".strip()
                    )
                if rule.max is not None and numeric > rule.max:
                    return PolicyDecision.deny(
                        rule.id, f"{rule.reason or ''} 值 {numeric} 高于上限 {rule.max}".strip()
                    )

        # 3. 急停：只保留静态与量程检查，跳过设备状态、互锁、频率、确认。
        #    设备离线或读数异常时不在这里拒绝——急停应当尽力下发，
        #    由执行层如实返回 failed，而不是连尝试都不做。
        #    量程仍保留：越界的值不可能是合法的断开命令。
        if ctx.emergency:
            return PolicyDecision.allow("急停路径")

        # 4. 设备状态：离线或该点读数 error 时拒绝
        if not device.connected:
            return PolicyDecision.deny(
                "device_state", f"设备 {command.device_id} 未连接"
            )
        current = ctx.snapshot.get((command.device_id, command.point))
        if current is not None and current.quality is Quality.ERROR:
            return PolicyDecision.deny(
                "device_state",
                f"{command.device_id}.{command.point} 上次读数异常，拒绝在不可信状态下写入",
            )

        # 5. 互锁（fail-closed）
        for rule in self._rules(InterlockRule):
            if not rule.deny.covers(command.device_id, command.point):
                continue
            trigger = ctx.snapshot.get((rule.when.device, rule.when.point))
            if rule.when.matches(trigger):
                state = "读不到或不可信" if trigger is None else repr(trigger.value)
                return PolicyDecision.deny(
                    rule.id,
                    f"{rule.reason or '互锁'}（{rule.when.device}.{rule.when.point}={state}）",
                )

        # 6. 频率：档案 min_interval 与策略规则取更严格者。
        #    命中策略规则时，rule_id 用配置里的 id（审计才能回答是哪条频率规则）；
        #    只有档案层兜底时才用 "min_interval"。
        last = ctx.last_writes.get((command.device_id, command.point))
        if last is not None:
            elapsed_s = ctx.now - last
            floor = spec.min_interval
            floor_rule = "min_interval"
            for rule in self._rules(MinIntervalRule):
                if rule.applies(command.device_id, command.point) and rule.interval >= floor:
                    floor = rule.interval
                    floor_rule = rule.id
            if elapsed_s < floor.total_seconds():
                remaining = floor.total_seconds() - elapsed_s
                return PolicyDecision.deny(
                    floor_rule,
                    f"{command.device_id}.{command.point} 变位过快，"
                    f"需再等 {remaining:.2f}s（保护继电器机械寿命）",
                )

        # 7. 批量规模（单条命令也走一遍，保持判定顺序一致）
        if batch_size > self._config.max_points_per_command:
            return PolicyDecision.deny(
                "batch_size",
                f"单次操作影响 {batch_size} 个点，超过上限 "
                f"{self._config.max_points_per_command}",
            )

        # 8. 确认。一次签发绑定**所有**命中的确认规则 id；确认复核跳过这组 id，
        #    这样重叠的确认规则可以一次确认完成，而热更新新增的确认规则不在
        #    旧 token 绑定的集合里，仍然会拒绝旧 token（不能绕过新规则）。
        #    无人值守任务授权（已核验指纹/代次/有效期）可以跳过整个确认环节。
        if skip_confirm:
            return PolicyDecision.allow()
        confirm_ids: list[str] = []
        first_reason = ""
        if (
            ctx.risk >= self._config.confirm_threshold
            and "risk_threshold" not in ignored_confirm
        ):
            confirm_ids.append("risk_threshold")
            first_reason = f"{ctx.risk.label}操作需要二次确认"
        for rule in self._rules(RequireConfirmRule):
            if rule.id in ignored_confirm:
                continue
            if rule.applies(command.device_id, command.point) and (
                ctx.risk >= rule.risk_at_least
            ):
                confirm_ids.append(rule.id)
                if not first_reason:
                    first_reason = rule.reason or f"{ctx.risk.label}操作需要二次确认"
        if confirm_ids:
            primary = confirm_ids[0]
            return PolicyDecision.confirm(
                primary,
                first_reason,
                self.make_token(
                    command,
                    primary,
                    rule_ids=tuple(confirm_ids),
                    risk=ctx.risk,
                    purpose=token_purpose,
                    alt_reason=f"人工确认：{first_reason}",
                ),
            )

        return PolicyDecision.allow()

    # -- 确认 token -------------------------------------------------------- #

    @staticmethod
    def _actor_digest(command: DeviceCommand) -> str:
        return hashlib.sha256(command.actor.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _reason_digest(command: DeviceCommand) -> str:
        return hashlib.sha256(command.reason.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _encode_rule_ids(rule_ids: Sequence[str]) -> str:
        raw = json.dumps(list(rule_ids), ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_rule_ids(encoded: str) -> tuple[str, ...] | None:
        try:
            padded = encoded + "=" * (-len(encoded) % 4)
            raw = base64.urlsafe_b64decode(padded.encode("ascii"))
            items = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, TypeError):
            return None
        if not isinstance(items, list) or not items:
            return None
        if not all(isinstance(item, str) and item for item in items):
            return None
        return tuple(items)

    def make_token(
        self,
        command: DeviceCommand,
        rule_id: str,
        *,
        rule_ids: Sequence[str] | None = None,
        risk: RiskLevel = RiskLevel.LOW,
        purpose: str = "confirm",
        alt_reason: str | None = None,
    ) -> str:
        """签发确认 token。

        载荷绑定 `设备/点/值`（JSON 无歧义指纹）、命中的全部确认规则 id、
        签发/过期时刻（微秒精度）、风险等级、actor/reason 摘要与用途，
        任一变化即失效。签发时刻、原始风险等级、actor/reason 摘要显式签名保存：
        确认复核必须按签发时的风险等级重新判定（否则热更新新增的
        `risk_at_least >= medium` 确认规则会被以 LOW 复核的旧 token 绕过），
        急停前 token 的判定也不能依赖当前 `confirm_ttl_s`（热更新改 TTL 会让
        旧 token 复活），且同一 `设备|点|值` 的 token 不能换个 actor/reason 重放。
        `alt_reason` 只由策略引擎填入 Agent 待确认通道的改写说明
        （`人工确认：<原规则说明>`），并按摘要签名绑定；校验时只接受这两个
        确切 reason，不再放行任意以「人工确认：」开头伪造的审计理由。
        过期时刻按微秒计算，亚秒级 TTL 不会被向上取整到下一秒。
        `purpose="preview"` 用于写前预演：签名有效但任何校验入口都拒绝。
        """
        if purpose not in {"confirm", "preview"}:
            raise ValueError(f"未知 token 用途: {purpose!r}")
        ids = tuple(rule_ids) if rule_ids else (rule_id,)
        if rule_id not in ids:
            ids = (rule_id, *ids)
        created = utcnow().timestamp()
        issued_us = int(created * 1_000_000)
        ttl_us = max(int(round(self._config.confirm_ttl_s * 1_000_000)), 1)
        expires_us = issued_us + ttl_us
        encoded_rules = self._encode_rule_ids(ids)
        actor_digest = self._actor_digest(command)
        reason_digest = self._reason_digest(command)
        alt_digest = (
            hashlib.sha256(alt_reason.encode("utf-8")).hexdigest()[:16]
            if alt_reason is not None
            else ""
        )
        payload = (
            f"{command.fingerprint()}|{encoded_rules}|{expires_us}|{issued_us}|{int(risk)}"
            f"|{actor_digest}|{reason_digest}|{alt_digest}|{purpose}"
        )
        sig = hmac.new(self._secret, payload.encode(), hashlib.sha256).hexdigest()[:32]
        return (
            f"{rule_id}.{expires_us}.{issued_us}.{int(risk)}"
            f".{actor_digest}.{reason_digest}.{alt_digest}"
            f".{purpose}.{encoded_rules}.{sig}"
        )

    def verify_token_details(
        self, token: str, command: DeviceCommand
    ) -> TokenInfo | None:
        """校验 token 并还原签名保护的全部载荷；失败返回 None。

        过期边界为 `now_us >= expires_us` 即拒绝（微秒精度，无取整窗口）。
        签名必须是 32 位十六进制——`hmac.compare_digest` 对非 ASCII 字符串
        会抛 `TypeError`，任意客户端传一个含中文的 token 不应该变成 500。
        旧格式一律按无效处理。预演 token（`purpose=preview`）签名可验但一律
        拒绝，不能用于确认执行。actor 必须与签发时一致；reason 必须等于
        签发时的 reason，或等于签发时签名绑定的 Agent 待确认改写说明
        （`人工确认：<规则说明>`）；任意其它以「人工确认：」开头的伪造理由拒绝。
        """
        parts = token.split(".")
        if len(parts) != 10:
            return None
        (
            rule_id,
            expires_raw,
            issued_raw,
            risk_raw,
            actor_digest,
            reason_digest,
            alt_reason_digest,
            purpose,
            encoded_rules,
            sig,
        ) = parts
        if purpose != "confirm":
            return None
        try:
            expires_us = int(expires_raw)
            issued_us = int(issued_raw)
            risk = RiskLevel(int(risk_raw))
        except ValueError:
            return None
        rule_ids = self._decode_rule_ids(encoded_rules)
        if rule_ids is None or rule_id not in rule_ids:
            return None
        if not rule_id or int(utcnow().timestamp() * 1_000_000) >= expires_us:
            return None
        if len(sig) != 32 or any(char not in _string.hexdigits for char in sig):
            return None
        payload = (
            f"{command.fingerprint()}|{encoded_rules}|{expires_us}|{issued_us}|{int(risk)}"
            f"|{actor_digest}|{reason_digest}|{alt_reason_digest}|{purpose}"
        )
        expected = hmac.new(self._secret, payload.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return None
        if actor_digest != self._actor_digest(command):
            return None
        current_reason_digest = self._reason_digest(command)
        if current_reason_digest != reason_digest and (
            not alt_reason_digest or current_reason_digest != alt_reason_digest
        ):
            return None
        return TokenInfo(
            rule_id=rule_id,
            risk=risk,
            issued=issued_us / 1_000_000,
            expires=expires_us / 1_000_000,
            rule_ids=rule_ids,
        )

    def verify_token(self, token: str, command: DeviceCommand) -> str | None:
        """校验 token。通过返回 rule_id，失败返回 None（兼容旧调用方）。"""
        details = self.verify_token_details(token, command)
        return details.rule_id if details is not None else None

    # -- 内部 -------------------------------------------------------------- #

    def _rules(self, kind: type[Any]) -> list[Any]:
        return [rule for rule in self._config.rules if isinstance(rule, kind)]
