"""CommandGateway —— 唯一写入口。

所有写到硬件的路径都必须经过这里。它把五件事绑成一个不可分割的动作：

    策略判定 → 下发 → 回读 → 校验 → 入账

任何一层被省略的"捷径"都是事故伏笔。特别是回读：
工业现场最常见的事故形态是"命令发出去了，设备没动"，
而不是"命令发不出去"。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from switchboard.devices.device import Device
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import ProfileError, TransportError
from switchboard.models import (
    CommandReceipt,
    DeviceCommand,
    PointReading,
    PointValue,
    PolicyDecision,
    PolicyVerdict,
    Quality,
    ReceiptStatus,
    RiskLevel,
    utcnow,
)
from switchboard.policy.audit import AuditLog
from switchboard.policy.engine import PolicyContext, PolicyEngine
from switchboard.state.shadow import ShadowState

PointKey = tuple[str, str]


def _values_match(spec_scale: float, expected: PointValue, actual: PointValue) -> bool:
    """回读比对。

    浮点与缩放会引入量化误差，所以按量级容差比较，不做精确相等。
    """
    if isinstance(expected, bool) or isinstance(actual, bool):
        return bool(expected) == bool(actual)
    tolerance = max(abs(spec_scale) * 0.51, 1e-6)
    return abs(float(expected) - float(actual)) <= tolerance


class CommandGateway:
    def __init__(
        self,
        registry: DeviceRegistry,
        policy: PolicyEngine,
        shadow: ShadowState,
        audit: AuditLog | None = None,
        *,
        verify_readback: bool = True,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._shadow = shadow
        # 注意用 is None 判断：AuditLog 定义了 __len__，空实例是 falsy
        self._audit = audit if audit is not None else AuditLog()
        self._verify_readback = verify_readback
        self._last_writes: dict[PointKey, datetime] = {}
        self._used_tokens: dict[str, float] = {}
        self._staleness: dict[PointKey, timedelta] = {
            (device.id, spec.name): spec.stale_after
            for device in registry.all()
            for spec in device.profile.points.values()
        }

    # -- 只读入口 ---------------------------------------------------------- #

    @property
    def shadow(self) -> ShadowState:
        return self._shadow

    @property
    def registry(self) -> DeviceRegistry:
        return self._registry

    @property
    def policy(self) -> PolicyEngine:
        return self._policy

    @property
    def audit(self) -> AuditLog:
        return self._audit

    @property
    def staleness(self) -> dict[PointKey, timedelta]:
        """每个点的陈旧阈值。给上下文装配与 Web 展示用：状态永远要判陈旧再给人看。"""
        return dict(self._staleness)

    async def read(self, device_id: str, point: str) -> PointReading:
        """读取一个点并刷新影子状态。

        总线故障**不抛错**——返回一条 `quality=ERROR` 的读数，
        保留上一次的值以便排查。读不到和读到错值是两件事，用 quality 区分。
        """
        device = self._registry.get(device_id)
        spec = device.spec(point)  # 点位不存在是编程错误，直接抛
        try:
            reading = await device.read_point(point)
        except TransportError:
            last = self._shadow.get(device_id, point)
            reading = PointReading(
                device_id=device_id,
                point=point,
                value=last.value if last is not None else (False if spec.kind.is_bit else 0),
                unit=spec.unit,
                quality=Quality.ERROR,
            )
        self._shadow.update(reading)
        return reading

    async def refresh(self, device_id: str | None = None) -> dict[PointKey, PointReading]:
        """把所有点（或指定设备的所有点）读一遍，预热影子状态。

        为什么必须有：互锁是 **fail-closed** 的——读不到条件点就按"条件成立"处理。
        如果不预热，启动后第一次写入会被所有互锁拦下，系统看起来是坏的，
        实际是在正确地拒绝在"状态未知"时动手。

        串行读取。点数超过几百时应改成后台轮询 + 变更事件（见 docs/architecture.md）。
        """
        targets = [self._registry.get(device_id)] if device_id is not None else self._registry.all()
        result: dict[PointKey, PointReading] = {}
        for device in targets:
            for spec in device.profile.points.values():
                result[(device.id, spec.name)] = await self.read(device.id, spec.name)
        return result

    # -- 写入口 ------------------------------------------------------------ #

    async def write(
        self,
        command: DeviceCommand,
        *,
        risk: RiskLevel = RiskLevel.LOW,
    ) -> CommandReceipt:
        """单点写入。返回回执，不抛业务异常。"""
        receipts = await self.write_many([command], risk=risk)
        return receipts[0]

    async def write_many(
        self,
        commands: Sequence[DeviceCommand],
        *,
        risk: RiskLevel = RiskLevel.LOW,
    ) -> list[CommandReceipt]:
        """批量写入。

        整批共享同一个影子状态快照与批量规模——场景操作里
        "这批一共动 N 个点"是一个整体属性，不能逐条判断。
        执行是**串行**的：现场设备常有顺序依赖（先断负载再断主回路）。
        """
        if not commands:
            return []

        ctx = PolicyContext(
            snapshot=self._shadow.snapshot(self._staleness),
            last_writes=dict(self._last_writes),
            risk=risk,
            batch_size=len(commands),
        )
        decisions = self._policy.evaluate_batch(commands, ctx)
        # 同一批次里重复写同一个点时，后续命令没有独立的目标状态可判定
        # （快照是写前的，频率检查也看不到同批前面的写入）。直接拒绝，
        # 而不是让第二条靠共享快照绕过 min_interval。
        seen: set[PointKey] = set()
        final_decisions: list[PolicyDecision] = []
        for command, decision in zip(commands, decisions, strict=True):
            key = (command.device_id, command.point)
            if key in seen:
                final_decisions.append(
                    PolicyDecision.deny(
                        "duplicate_point",
                        f"同一批次里重复写 {command.device_id}.{command.point}；"
                        "一次操作对一个点只能有一个目标值",
                    )
                )
                continue
            seen.add(key)
            final_decisions.append(decision)
        return [
            await self._execute(command, decision)
            for command, decision in zip(commands, final_decisions, strict=True)
        ]

    async def confirm(
        self,
        command: DeviceCommand,
        token: str,
    ) -> CommandReceipt:
        """带确认 token 重放一次被拦下的写入。

        token 绑定 `设备|点|值|规则|过期时刻`；任一变化即失效。
        token **单次使用**：确认成功后立即作废，重放返回 rejected。
        """
        self._prune_used_tokens()
        rule_id = None if token in self._used_tokens else self._policy.verify_token(token, command)
        if rule_id is None:
            receipt = CommandReceipt(
                command_id=command.command_id,
                status=ReceiptStatus.REJECTED,
                device_id=command.device_id,
                point=command.point,
                requested=command.value,
                prev=self._shadow_value(command),
                final=self._shadow_value(command),
                decision=PolicyDecision.deny(
                    "confirm_token", "确认 token 无效、已过期或已使用，请重新发起操作"
                ),
                detail="确认 token 校验失败",
            )
            return self._record(command, receipt)

        # 复核：确认只解除「需要二次确认」这一条，其余规则仍按**当前**状态判定。
        # 签发 token 之后世界可能变了（总闸闭合、设备掉线、值越界），
        # 不能拿旧判定当通行证。风险按 LOW 传入，避免复核时再次要求确认。
        ctx = PolicyContext(
            snapshot=self._shadow.snapshot(self._staleness),
            last_writes=dict(self._last_writes),
            risk=RiskLevel.LOW,
            batch_size=1,
        )
        recheck = self._policy.evaluate(command, ctx)
        if recheck.verdict is PolicyVerdict.DENY:
            receipt = CommandReceipt(
                command_id=command.command_id,
                status=ReceiptStatus.REJECTED,
                device_id=command.device_id,
                point=command.point,
                requested=command.value,
                prev=self._shadow_value(command),
                final=self._shadow_value(command),
                decision=recheck,
                detail=f"确认后复核未通过：{recheck.reason}",
            )
            return self._record(command, receipt)

        self._mark_token_used(token)
        return await self._execute(
            command,
            PolicyDecision(
                verdict=PolicyVerdict.ALLOW,
                rule_id=rule_id,
                reason=f"已确认（{rule_id}）",
            ),
        )

    async def emergency_stop(
        self,
        *,
        device_id: str | None = None,
        actor: str = "estop",
        reason: str = "急停：断开全部可写开关位点",
    ) -> list[CommandReceipt]:
        """急停。

        **确定性路径**：不经过 LLM、不排队、不要求确认。
        跳过互锁与变位频率限制；仍保留设备/点存在性与量程校验。
        """
        targets = [self._registry.get(device_id)] if device_id is not None else self._registry.all()
        commands = [
            DeviceCommand(
                device_id=device.id,
                point=spec.name,
                value=spec.emergency_safe_value,
                actor=actor,
                reason=reason,
                emergency=True,
            )
            for device in targets
            for spec in device.profile.writable_points()
            if spec.emergency_stop
        ]
        if not commands:
            return []
        return await self.write_many(commands, risk=RiskLevel.HIGH)

    # -- 执行 -------------------------------------------------------------- #

    async def _execute(
        self,
        command: DeviceCommand,
        decision: PolicyDecision,
    ) -> CommandReceipt:
        device = self._registry.get(command.device_id)
        transport_desc = device.profile.transport.describe()
        prev_value = self._shadow_value(command)

        # 影子状态里没有这个点时，先读一次。
        # 审计必须能回答"改之前是什么"；读失败不阻断写入，但 prev 会留空。
        if prev_value is None:
            try:
                pre = await device.read_point(command.point)
                self._shadow.update(pre)
                prev_value = pre.value
            except TransportError:
                prev_value = None

        # --- 拒绝 --- #
        if decision.verdict is PolicyVerdict.DENY:
            receipt = CommandReceipt(
                command_id=command.command_id,
                status=ReceiptStatus.REJECTED,
                device_id=command.device_id,
                point=command.point,
                requested=command.value,
                prev=prev_value,
                final=prev_value,
                decision=decision,
                transport=transport_desc,
                detail=decision.reason,
            )
            return self._record(command, receipt)

        # --- 待确认 --- #
        if decision.verdict is PolicyVerdict.CONFIRM:
            receipt = CommandReceipt(
                command_id=command.command_id,
                status=ReceiptStatus.CONFIRM_PENDING,
                device_id=command.device_id,
                point=command.point,
                requested=command.value,
                prev=prev_value,
                final=prev_value,
                decision=decision,
                transport=transport_desc,
                detail=decision.reason,
            )
            return self._record(command, receipt)

        # --- 放行：执行 --- #
        if not device.connected:
            receipt = self._failed(command, device, "设备未连接", decision)
            return receipt

        try:
            await device.write_point(command.point, command.value)
        except (TransportError, ProfileError) as exc:
            return self._failed(command, device, f"写入失败: {exc}", decision)

        # 无论后续回读成败，硬件已经收到命令——先记下变位时刻
        self._last_writes[(command.device_id, command.point)] = utcnow()

        spec = device.spec(command.point)
        final: PointValue | None = None
        verified: bool | None = None
        readback_failed = False
        detail = ""
        warning = ""

        if self._verify_readback:
            try:
                readback = await device.read_point(command.point)
                self._shadow.update(readback)
                final = readback.value
                verified = _values_match(spec.scale, command.value, final)
                if not verified:
                    detail = f"回读不一致：期望 {command.value!r}，实际 {final!r}。"
                    if device.profile.exclusive_write:
                        detail += "设备可能未执行或存在总线干扰。"
                    else:
                        # 非独占设备上，另一个主站可能在本系统写完之后又写了同一个点。
                        # 这种情况无法从回读单独区分，只能如实标成告警，不能当成设备故障。
                        warning = (
                            "设备标记为非独占写入，另一主站可能同时写入了该点；"
                            "按告警处理，不判定为设备故障"
                        )
            except TransportError as exc:
                final = None
                verified = None
                readback_failed = True
                detail = f"写入成功但回读失败：{exc}"
        else:
            final = command.value
            detail = "已跳过回读校验（verify_readback=False）"

        # 推进影子状态，让下一个决策看到真实世界。
        # 回读成功时上面已用真实读数更新过（保留其 quality）；
        # 跳过回读时用请求值补一条，但**不能标成 good**——没有证据证明设备动了。
        # 标 stale 让互锁 fail-closed、页面显示不可信；随后 poller 读到真实值
        # 会自然恢复 good。回读失败则保持原读数，同样不伪装成 good。
        if final is not None and not self._verify_readback:
            self._shadow.update(
                PointReading(
                    device_id=command.device_id,
                    point=command.point,
                    value=final,
                    unit=spec.unit,
                    quality=Quality.STALE,
                )
            )

        if readback_failed:
            # 写命令已经发出去了，但没有回读证据——既不能算 applied，
            # 也不该算 failed。单列一个终态，让调用方/审计能区分。
            status = ReceiptStatus.UNVERIFIED
        elif not self._verify_readback:
            # 主动跳过回读同样是「没有证据证明设备动了」。
            # 不能因为值是按请求写下去的就当成 applied——那等于把假设当事实。
            status = ReceiptStatus.UNVERIFIED
        elif verified is False:
            status = ReceiptStatus.VERIFY_MISMATCH
        else:
            status = ReceiptStatus.APPLIED
        receipt = CommandReceipt(
            command_id=command.command_id,
            status=status,
            device_id=command.device_id,
            point=command.point,
            requested=command.value,
            prev=prev_value,
            final=final,
            verified=verified,
            decision=decision,
            transport=transport_desc,
            detail=detail,
            warning=warning,
        )
        return self._record(command, receipt)

    # -- 辅助 -------------------------------------------------------------- #

    def _shadow_value(self, command: DeviceCommand) -> PointValue | None:
        reading = self._shadow.get(command.device_id, command.point)
        return reading.value if reading is not None else None

    def _prune_used_tokens(self) -> None:
        now = utcnow().timestamp()
        for token in [t for t, expires in self._used_tokens.items() if expires <= now]:
            del self._used_tokens[token]

    def _mark_token_used(self, token: str) -> None:
        """记录 token 已用；过期时间从 token 自带的时间段解析。"""
        parts = token.split(".")
        try:
            expires = float(parts[1])
        except (IndexError, ValueError):
            expires = utcnow().timestamp() + self._policy.config.confirm_ttl_s
        self._used_tokens[token] = expires

    def _failed(
        self,
        command: DeviceCommand,
        device: Device,
        detail: str,
        decision: PolicyDecision,
    ) -> CommandReceipt:
        receipt = CommandReceipt(
            command_id=command.command_id,
            status=ReceiptStatus.FAILED,
            device_id=command.device_id,
            point=command.point,
            requested=command.value,
            prev=self._shadow_value(command),
            final=self._shadow_value(command),
            decision=decision,
            transport=device.profile.transport.describe(),
            detail=detail,
        )
        return self._record(command, receipt)

    def _record(self, command: DeviceCommand, receipt: CommandReceipt) -> CommandReceipt:
        """记审计；落盘端降级时把回执标出来，但不改变已发生的硬件动作。"""
        if self._audit.record(command, receipt):
            return receipt
        return receipt.model_copy(
            update={
                "audit_ok": False,
                "detail": (receipt.detail + "；审计降级").lstrip("；"),
            }
        )
