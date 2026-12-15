"""CommandGateway —— 唯一写入口。

所有写到硬件的路径都必须经过这里。它把五件事绑成一个不可分割的动作：

    策略判定 → 下发 → 回读 → 校验 → 入账

任何一层被省略的"捷径"都是事故伏笔。特别是回读：
工业现场最常见的事故形态是"命令发出去了，设备没动"，
而不是"命令发不出去"。

并发与急停
----------

判定、下发、回读三步在**同一把全局写锁**内完成：两个并发场景不会都拿旧快照
通过 `min_interval`，也不会交错写同一批点。

只加锁不够——若急停排在普通批次后面，普通批次仍会在急停之后执行。所以急停
同时推进一个**代次**（epoch）并置上**停机闩锁**（halted）：

- 普通批次在锁内快照代次，并在每个点下发前复核；代次变化即中止剩余命令；
- `halted` 未复位前，普通写入与确认一律拒绝；
- 急停自行调用内部 `_write_many(..., emergency=True)`，不受闩锁与代次中止影响。
  `emergency` 不是 `DeviceCommand` 的字段：它是 gateway 内部的授权，
  Skill/第三方代码无法通过构造命令伪造急停路径。

这样"急停已执行"之后不会再有普通写入落到硬件上，除非显式 `reset_estop()`。
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from switchboard.devices.device import Device
from switchboard.devices.profile import PointSpec
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import ProfileError, TransportError, TransportTimeout
from switchboard.models import (
    CommandReceipt,
    DataType,
    DeviceCommand,
    PointReading,
    PointValue,
    PolicyDecision,
    PolicyVerdict,
    Quality,
    ReceiptStatus,
    RiskLevel,
    WriteGrant,
    utcnow,
)
from switchboard.policy.audit import AuditLog
from switchboard.policy.engine import PolicyContext, PolicyEngine
from switchboard.state.shadow import ShadowState

PointKey = tuple[str, str]

#: 已用 token 在过期后仍保留多久。与 verify_token 的过期边界一起，
#: 堵住"过期时刻刚过、used 表已清理、签名仍有效"的重放窗口。
_USED_TOKEN_GRACE_S = 300.0


def _values_match(spec: PointSpec, expected: PointValue, actual: PointValue) -> bool:
    """回读比对。

    整型经过量化步长（scale），用半个 LSB 作容差；float32 没有量化步长，
    半个 scale 的容差会把明显错误的读数当成成功，因此用相对容差。
    非有限值永远不算匹配。
    """
    if isinstance(expected, bool) or isinstance(actual, bool):
        return bool(expected) == bool(actual)
    exp, act = float(expected), float(actual)
    if not (math.isfinite(exp) and math.isfinite(act)):
        return False
    if spec.dtype is DataType.FLOAT32:
        return math.isclose(exp, act, rel_tol=1e-6, abs_tol=1e-9)
    tolerance = max(abs(spec.scale) * 0.51, 1e-6)
    return abs(exp - act) <= tolerance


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
        #: 变位时刻用单调时钟秒：墙钟回拨不能让刚发生的写入绕过 min_interval。
        self._last_writes: dict[PointKey, float] = {}
        self._used_tokens: dict[str, float] = {}
        #: 覆盖"判定 → 下发 → 回读"的全局写锁。读（轮询）不参与。
        self._write_lock = asyncio.Lock()
        #: 急停代次。急停递增；批次在锁内快照并在每个点前复核。
        self._estop_epoch = 0
        #: 停机闩锁。为 True 时普通写入/确认一律拒绝，直到 `reset_estop()`。
        self._halted = False
        #: 最近一次急停时刻。早于它签发的确认 token 一律作废。
        self._estop_at: datetime | None = None
        #: 无人值守任务授权查询器。只由运行时注入；Skill/模型无法设置。
        self._grant_verifier: Callable[[str], WriteGrant | None] | None = None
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
    def policy(self) -> PolicyEngine:
        return self._policy

    @property
    def audit(self) -> AuditLog:
        return self._audit

    @property
    def staleness(self) -> dict[PointKey, timedelta]:
        """每个点的陈旧阈值。给上下文装配与 Web 展示用：状态永远要判陈旧再给人看。"""
        return dict(self._staleness)

    @property
    def halted(self) -> bool:
        """急停闩锁是否生效。普通写入在复位前一律拒绝。"""
        return self._halted

    @property
    def estop_generation(self) -> int:
        """急停代次。任务授权绑定批准时的代次；急停后旧授权自动失效。"""
        return self._estop_epoch

    def set_grant_verifier(self, verifier: Callable[[str], WriteGrant | None] | None) -> None:
        """注入无人值守任务授权查询器（运行时装配阶段调用）。

        查询器接收 grant_id 返回服务端保存的授权快照，并负责按**跨进程共享的**
        急停代次/撤销状态返回 `None`；网关再核对当前确认策略指纹与有效期。
        传入 `None` 可关闭。
        """
        self._grant_verifier = verifier

    def _valid_grant(self, grant_id: str | None) -> WriteGrant | None:
        if not grant_id or self._grant_verifier is None:
            return None
        try:
            grant = self._grant_verifier(grant_id)
        except Exception:  # noqa: BLE001 - 授权查询异常按"无授权"处理，绝不自动放行
            return None
        if grant is None or grant.revoked:
            return None
        if grant.expires_at is not None and utcnow() >= grant.expires_at:
            return None
        if grant.confirm_policy_hash != self._policy.confirm_policy_fingerprint():
            return None
        return grant

    async def read(self, device_id: str, point: str) -> PointReading:
        """读取一个点并刷新影子状态。

        总线故障**不抛错**——返回一条 `quality=ERROR` 的读数，
        保留上一次的值与**读取时刻**以便排查（不要把旧读数伪装成刚读到）。
        读不到和读到错值是两件事，用 quality 区分。
        """
        device = self._registry.get(device_id)
        spec = device.spec(point)  # 点位不存在是编程错误，直接抛
        last = self._shadow.get(device_id, point)
        try:
            reading = await device.read_point(point)
        except TransportError as exc:
            reading = PointReading(
                device_id=device_id,
                point=point,
                value=last.value if last is not None else (False if spec.kind.is_bit else 0),
                unit=spec.unit,
                # 读失败保留上一次的读取时刻：旧值不能被伪装成"刚读到"。
                read_at=last.read_at if last is not None else utcnow(),
                read_mono=last.read_mono if last is not None else None,
                quality=Quality.ERROR,
                error=type(exc).__name__,
            )
        self._shadow.update(reading)
        return reading

    async def refresh(self, device_id: str | None = None) -> dict[PointKey, PointReading]:
        """把所有点（或指定设备的所有点）读一遍，预热影子状态。

        为什么必须有：互锁是 **fail-closed** 的——读不到条件点就按"条件成立"处理。
        如果不是每次都先预热，第一次写入会被所有互锁拦下，系统看起来是坏的，
        实际是在正确地拒绝在"状态未知"时动手。

        设备之间**并发**读取：串行会让一个慢设备把总时长拖成所有设备之和
        （拿不到总预算的启动会一直等下去）。同一设备内部仍串行，避免抢同一条总线。
        """
        targets = (
            [self._registry.get(device_id)] if device_id is not None else self._registry.all()
        )

        async def _one(device: Device) -> dict[PointKey, PointReading]:
            out: dict[PointKey, PointReading] = {}
            for spec in device.profile.points.values():
                out[(device.id, spec.name)] = await self.read(device.id, spec.name)
            return out

        merged: dict[PointKey, PointReading] = {}
        for part in await asyncio.gather(*(_one(device) for device in targets)):
            merged.update(part)
        return merged

    # -- 写入口 ------------------------------------------------------------ #

    async def preview(
        self,
        command: DeviceCommand,
        *,
        risk: RiskLevel = RiskLevel.LOW,
    ) -> PolicyDecision:
        """写前预演：用当前影子状态判定，但**不写硬件、不写审计**。

        与 `write()` 使用同一把写锁、同一份快照与同一条策略入口，因此
        "预演会放行"与"立刻执行会放行"在状态不变时一致（状态可能在这两步
        之间变化，预演不是承诺）。会刷新陈旧/缺失的互锁条件点——这只是读。

        用途：现场改策略/接线前先确认目标点会被哪条规则拦住；CLI
        `set --dry-run` 与脚本前置检查都走这里。急停闩锁生效时直接拒绝。
        """
        if self._halted:
            return PolicyDecision.deny(
                "estop_latch", "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume"
            )
        async with self._write_lock:
            if self._halted:
                return PolicyDecision.deny(
                    "estop_latch", "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume"
                )
            await self._refresh_interlock_points()
            # 刷新期间可能触发急停：预演也必须反映闩锁，而不是给出一份
            # 急停前的旧判定。
            if self._halted:
                return PolicyDecision.deny(
                    "estop_latch", "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume"
                )
            ctx = PolicyContext(
                snapshot=self._shadow.snapshot(self._staleness),
                last_writes=dict(self._last_writes),
                risk=risk,
                batch_size=1,
            )
            return self._policy.evaluate(command, ctx)

    async def write(
        self,
        command: DeviceCommand,
        *,
        risk: RiskLevel = RiskLevel.LOW,
        grant_id: str | None = None,
    ) -> CommandReceipt:
        """单点写入。返回回执，不抛业务异常。

        `grant_id` 只供调度器执行已批准任务时传入；网关向服务端授权存储核验，
        有效时只跳过确认环节，其余策略与回读校验不变。普通调用方不传即可。
        """
        receipts = await self._write_many(
            [command], risk=risk, emergency=False, grant_id=grant_id
        )
        return receipts[0]

    async def write_many(
        self,
        commands: Sequence[DeviceCommand],
        *,
        risk: RiskLevel = RiskLevel.LOW,
        grant_id: str | None = None,
    ) -> list[CommandReceipt]:
        """批量写入。

        整批共享同一个影子状态快照与批量规模——场景操作里
        "这批一共动 N 个点"是一个整体属性，不能逐条判断。
        执行是**串行**的：现场设备常有顺序依赖（先断负载再断主回路）。

        整批判定与执行在同一把写锁内；急停代次在锁内快照，
        每个点下发前复核——急停插进来时，剩余命令直接中止。

        `grant_id` 语义同 `write()`；任务授权不能绕过急停闩锁。

        急停路径**不**经过本方法：`emergency` 是内部参数，只有
        `emergency_stop()` 能置位。外部代码拿到 `DeviceCommand` 也伪造不了它。
        """
        return await self._write_many(
            commands, risk=risk, emergency=False, grant_id=grant_id
        )

    async def _write_many(
        self,
        commands: Sequence[DeviceCommand],
        *,
        risk: RiskLevel,
        emergency: bool,
        grant_id: str | None = None,
    ) -> list[CommandReceipt]:
        if not commands:
            return []

        if self._halted and not emergency:
            return [
                self._rejected(
                    command,
                    "estop_latch",
                    "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume",
                )
                for command in commands
            ]

        async with self._write_lock:
            if self._halted and not emergency:
                return [
                    self._rejected(
                        command,
                        "estop_latch",
                        "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume",
                    )
                    for command in commands
                ]
            epoch = self._estop_epoch
            if not emergency:
                await self._refresh_interlock_points()

            ctx = PolicyContext(
                snapshot=self._shadow.snapshot(self._staleness),
                last_writes=dict(self._last_writes),
                risk=risk,
                batch_size=len(commands),
                emergency=emergency,
            )
            decisions = self._policy.evaluate_batch(commands, ctx)
            # 无人值守任务授权：仅在核验了当前确认策略指纹、急停代次、有效期与
            # 撤销状态后，才跳过确认环节重新判定一次；量程/互锁/设备状态/频率
            # 等仍由策略重新计算，任何一个 DENY 都保持拒绝。
            if not emergency and any(d.verdict is PolicyVerdict.CONFIRM for d in decisions):
                grant = self._valid_grant(grant_id)
                if grant is not None:
                    approved = self._policy.evaluate_batch(commands, ctx, skip_confirm=True)
                    merged: list[PolicyDecision] = []
                    for original, checked in zip(decisions, approved, strict=True):
                        if original.verdict is PolicyVerdict.CONFIRM and checked.allowed:
                            merged.append(
                                PolicyDecision.allow(
                                    f"无人值守任务 {grant.task_id} 已授权"
                                    f"（原确认规则：{original.rule_id or 'confirm'}）"
                                )
                            )
                        else:
                            merged.append(checked)
                    decisions = merged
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

            receipts: list[CommandReceipt] = []
            for command, decision in zip(commands, final_decisions, strict=True):
                if not emergency and (self._halted or self._estop_epoch != epoch):
                    receipts.append(
                        self._rejected(
                            command,
                            "estop_abort",
                            "急停已触发，本批次剩余命令中止（未下发）",
                        )
                    )
                    continue
                receipts.append(
                    await self._execute(command, decision, emergency=emergency)
                )
            return receipts

    async def confirm(
        self,
        command: DeviceCommand,
        token: str,
    ) -> CommandReceipt:
        """带确认 token 重放一次被拦下的写入。

        token 绑定 `设备|点|值|规则|过期时刻`；任一变化即失效。
        token **单次使用**：确认成功后立即作废，重放返回 rejected。
        急停之后签发的旧 token 与停机闩锁都会让确认失败。
        """
        rejection = self._confirm_rejection(command, token)
        if rejection is not None:
            return rejection

        async with self._write_lock:
            rejection = self._confirm_rejection(command, token)
            if rejection is not None:
                return rejection

            # 复核：确认 token 只解除签发它的那条确认规则，其余规则仍按
            # **当前**状态判定。签发 token 之后世界可能变了（总闸闭合、设备
            # 掉线、值越界），不能拿旧判定当通行证。
            rule_id = self._policy.verify_token(token, command)
            if rule_id is None:  # _confirm_rejection 已挡过，防御并发/时钟边界
                return self._rejected(
                    command, "confirm_token", "确认 token 无效、已过期或已使用"
                )
            await self._refresh_interlock_points()
            ctx = PolicyContext(
                snapshot=self._shadow.snapshot(self._staleness),
                last_writes=dict(self._last_writes),
                risk=RiskLevel.LOW,
                batch_size=1,
            )
            recheck = self._policy.evaluate(
                command, ctx, ignore_confirm_rule=rule_id
            )
            # 复核结果不是 ALLOW 就不能执行：
            # - DENY：互锁/量程/设备状态在签发 token 后变了；
            # - CONFIRM：策略热更新又加了一条需要确认的规则。拿旧 token 当
            #   "已确认"会绕过新规则，必须让操作重新走一遍确认。
            if recheck.verdict is not PolicyVerdict.ALLOW:
                if recheck.verdict is PolicyVerdict.CONFIRM:
                    detail = (
                        "确认后复核又命中新的确认规则"
                        f"（{recheck.rule_id or 'confirm'}）：{recheck.reason}；"
                        "请重新发起操作"
                    )
                else:
                    detail = f"确认后复核未通过：{recheck.reason}"
                receipt = CommandReceipt(
                    command_id=command.command_id,
                    status=ReceiptStatus.REJECTED,
                    device_id=command.device_id,
                    point=command.point,
                    requested=command.value,
                    prev=self._shadow_value(command),
                    final=self._shadow_value(command),
                    decision=recheck,
                    transport=self._transport_desc(command.device_id),
                    detail=detail,
                )
                return self._record(command, receipt)

            self._mark_token_used(token)
            if self._halted:
                return self._rejected(
                    command, "estop_latch", "急停尚未复位，确认被拒绝"
                )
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
        devices: Sequence[str] | None = None,
        actor: str = "estop",
        reason: str = "急停：断开全部可写开关位点",
    ) -> list[CommandReceipt]:
        """急停。

        **确定性路径**：不经过 LLM、不排队、不要求确认。
        跳过互锁与变位频率限制；仍保留设备/点存在性与量程校验。

        `device_id` 只停一台；`devices` 只停给定集合（现场验收脚本按 `--device`
        过滤后使用）。两者都不给表示全部设备。

        先置闩锁与推进代次（同步完成），再排队拿写锁：在途普通批次会在
        下一个点前看到代次变化并中止，而急停自己的命令不受影响。
        """
        self._halted = True
        self._estop_at = utcnow()
        self._estop_epoch += 1

        if devices is not None:
            targets = [self._registry.get(item) for item in devices]
        elif device_id is not None:
            targets = [self._registry.get(device_id)]
        else:
            targets = self._registry.all()

        commands = [
            DeviceCommand(
                device_id=device.id,
                point=spec.name,
                value=spec.emergency_safe_value,
                actor=actor,
                reason=reason,
            )
            for device in targets
            for spec in device.profile.writable_points()
            if spec.emergency_stop
        ]
        if not commands:
            return []
        # 急停授权只存在于这一行：外部拿不到 emergency=True 的命令。
        return await self._write_many(commands, risk=RiskLevel.HIGH, emergency=True)

    def reset_estop(self) -> None:
        """复位急停闩锁。

        只解除"拒绝普通写入"这一条；急停已经发生的事实（审计、代次、
        旧 token 作废）不可撤销。复位前必须由人确认现场安全。
        """
        self._halted = False

    # -- 执行 -------------------------------------------------------------- #

    async def _execute(
        self,
        command: DeviceCommand,
        decision: PolicyDecision,
        *,
        emergency: bool = False,
    ) -> CommandReceipt:
        try:
            device = self._registry.get(command.device_id)
            spec = device.spec(command.point)
            transport_desc = device.profile.transport.describe()
        except ProfileError as exc:
            # 未知设备/点：判定层已给出 static DENY。这里不碰总线，
            # 也不把业务拒绝升级成异常——调用方永远拿得到回执。
            return self._record(
                command,
                CommandReceipt(
                    command_id=command.command_id,
                    status=ReceiptStatus.REJECTED,
                    device_id=command.device_id,
                    point=command.point,
                    requested=command.value,
                    prev=self._shadow_value(command),
                    final=self._shadow_value(command),
                    decision=decision,
                    transport="",
                    detail=decision.reason or str(exc),
                    emergency=emergency,
                ),
            )

        prev_reading = self._shadow.get(command.device_id, command.point)
        prev_value = prev_reading.value if prev_reading is not None else None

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
                emergency=emergency,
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
                emergency=emergency,
            )
            return self._record(command, receipt)

        # --- 放行：执行 --- #
        # 影子状态里没有这个点时，先读一次。
        # 审计必须能回答"改之前是什么"；读失败不阻断写入，但 prev 会留空。
        # 急停不做这一步：它要的是尽快下发，不是补全审计上下文。
        if prev_value is None and not emergency:
            try:
                pre = await device.read_point(command.point)
                self._shadow.update(pre)
                prev_value = pre.value
            except TransportError:
                prev_value = None

        if not device.connected:
            if not emergency:
                return self._failed(command, device, "设备未连接", decision)
            # 急停尽力下发：若连接还没建立，先补一次连接。
            try:
                await device.connect()
            except TransportError as exc:
                return self._failed(
                    command, device, f"设备未连接: {exc}", decision, emergency=emergency
                )

        try:
            await device._write_point(command.point, command.value)
        except TransportTimeout as exc:
            # 写帧可能已经发出，只是没等到回应。这里既不能断言失败（重试可能
            # 让物理动作执行两次），也不能断言成功。记下变位时刻以便频率保护
            # 继续有效，并如实标成 UNVERIFIED。
            self._last_writes[(command.device_id, command.point)] = time.monotonic()
            receipt = CommandReceipt(
                command_id=command.command_id,
                status=ReceiptStatus.UNVERIFIED,
                device_id=command.device_id,
                point=command.point,
                requested=command.value,
                prev=prev_value,
                final=None,
                verified=None,
                decision=decision,
                transport=transport_desc,
                detail=f"写入超时，设备可能未收到也可能已执行；不自动重放：{exc}",
                emergency=emergency,
            )
            return self._record(command, receipt)
        except (TransportError, ProfileError, ValueError, OverflowError) as exc:
            return self._failed(
                command, device, f"写入失败: {exc}", decision, emergency=emergency
            )

        # 无论后续回读成败，硬件已经收到命令——先记下变位时刻
        self._last_writes[(command.device_id, command.point)] = time.monotonic()

        final: PointValue | None = None
        verified: bool | None = None
        readback_failed = False
        untrusted_readback = False
        detail = ""
        warning = ""

        if self._verify_readback:
            try:
                readback = await device.read_point(command.point)
                self._shadow.update(readback)
                final = readback.value
                if readback.quality is not Quality.GOOD:
                    # 越界/NaN 等不可信读数不能当"写成功"的证据。
                    untrusted_readback = True
                    detail = (
                        f"回读质量不可信（{readback.quality.value}），"
                        "不能作为写入生效的证据。"
                    )
                else:
                    verified = _values_match(spec, command.value, final)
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
            # 跳过回读 = 没有证据。不要拿请求值伪造一条 GOOD 影子状态：
            # 后续互锁/策略会把虚构读数当成事实。保留原读数并标 STALE。
            final = None
            verified = None
            detail = "已跳过回读校验（--no-verify）；写入是否生效未知"
            current = self._shadow.get(command.device_id, command.point)
            if current is not None:
                # 保留原值，但不能继续标 GOOD：它可能是写前的读数。
                self._shadow.update(current.with_quality(Quality.STALE))

        if readback_failed or untrusted_readback or not self._verify_readback:
            # 写命令已经发出去了，但没有可信的回读证据——既不能算 applied，
            # 也不该算 failed。单列一个终态，让调用方/审计能区分。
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
            emergency=emergency,
        )
        return self._record(command, receipt)

    # -- 辅助 -------------------------------------------------------------- #

    async def _refresh_interlock_points(self) -> None:
        """写前刷新陈旧/缺失的互锁条件点。

        `state_refresh.mode=pull` 下没有后台轮询；不刷新的话，启动 `stale_after`
        之后互锁条件点永远过期，被互锁覆盖的点会被**永久**拒绝。
        只读缺失或过期的点，poll 模式下通常一次总线访问都不产生。
        """
        for device_id, point in self._policy.watch_points():
            try:
                device = self._registry.get(device_id)
                spec = device.spec(point)
            except ProfileError:  # 装载期已校验；防御装配期被替换的情况
                continue
            # 用影子状态的陈旧判定（单调时钟），不要拿墙钟自己算 age：
            # 墙钟回拨会让旧读数看起来"还新鲜"，互锁随后按 stale fail-closed 拒绝，
            # 系统就只能靠人重启恢复。
            reading = self._shadow.aged(device_id, point, spec.stale_after)
            if reading is None or reading.quality is not Quality.GOOD:
                try:
                    await self.read(device_id, point)
                except ProfileError:
                    # 解码层异常不应让写入直接抛出去；保持 fail-closed 语义。
                    continue

    def _confirm_rejection(
        self, command: DeviceCommand, token: str
    ) -> CommandReceipt | None:
        """确认前的廉价检查（不碰总线）。返回非 None 表示拒绝。"""
        if self._halted:
            return self._rejected(
                command, "estop_latch", "急停尚未复位，确认被拒绝"
            )
        self._prune_used_tokens()
        if self._token_issued_before_estop(token):
            return self._rejected(
                command,
                "confirm_token",
                "该确认 token 在最近一次急停之前签发，已作废，请重新发起操作",
            )
        if token in self._used_tokens or self._policy.verify_token(token, command) is None:
            return self._rejected(
                command,
                "confirm_token",
                "确认 token 无效、已过期或已使用，请重新发起操作",
            )
        return None

    def _token_issued_before_estop(self, token: str) -> bool:
        if self._estop_at is None:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        try:
            expires = float(parts[1])
        except ValueError:
            return False
        issued = expires - self._policy.config.confirm_ttl_s
        return issued < self._estop_at.timestamp()

    def _shadow_value(self, command: DeviceCommand) -> PointValue | None:
        reading = self._shadow.get(command.device_id, command.point)
        return reading.value if reading is not None else None

    def _transport_desc(self, device_id: str) -> str:
        try:
            return self._registry.get(device_id).profile.transport.describe()
        except ProfileError:
            return ""

    def _prune_used_tokens(self) -> None:
        now = utcnow().timestamp()
        for token in [
            token
            for token, expires in self._used_tokens.items()
            if expires + _USED_TOKEN_GRACE_S <= now
        ]:
            del self._used_tokens[token]

    def _mark_token_used(self, token: str) -> None:
        """记录 token 已用；过期时间从 token 自带的时间段解析。"""
        parts = token.split(".")
        try:
            expires = float(parts[1])
        except (IndexError, ValueError):
            expires = utcnow().timestamp() + self._policy.config.confirm_ttl_s
        self._used_tokens[token] = expires

    def _rejected(
        self,
        command: DeviceCommand,
        rule_id: str,
        detail: str,
        *,
        decision: PolicyDecision | None = None,
    ) -> CommandReceipt:
        receipt = CommandReceipt(
            command_id=command.command_id,
            status=ReceiptStatus.REJECTED,
            device_id=command.device_id,
            point=command.point,
            requested=command.value,
            prev=self._shadow_value(command),
            final=self._shadow_value(command),
            decision=decision or PolicyDecision.deny(rule_id, detail),
            transport=self._transport_desc(command.device_id),
            detail=detail,
        )
        return self._record(command, receipt)

    def _failed(
        self,
        command: DeviceCommand,
        device: Device,
        detail: str,
        decision: PolicyDecision,
        *,
        emergency: bool = False,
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
            emergency=emergency,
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
