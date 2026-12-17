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
import contextlib
import logging
import math
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from switchboard.devices.device import Device
from switchboard.devices.profile import PointSpec
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import ProfileError, TransportTimeout
from switchboard.estop_state import EstopSnapshot, EstopState, InMemoryEstopState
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
    new_id,
    utcnow,
)
from switchboard.policy.audit import AuditLog
from switchboard.policy.engine import PolicyContext, PolicyEngine
from switchboard.state.shadow import ShadowState

PointKey = tuple[str, str]

logger = logging.getLogger(__name__)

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
        estop_state: EstopState | None = None,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._shadow = shadow
        # 注意用 is None 判断：AuditLog 定义了 __len__，空实例是 falsy
        self._audit = audit if audit is not None else AuditLog()
        self._verify_readback = verify_readback
        #: 变位时刻用单调时钟秒：墙钟回拨不能让刚发生的写入绕过 min_interval。
        self._last_writes: dict[PointKey, float] = {}
        #: 已用确认 token → (单调时钟截止, 墙钟截止)。两者都过期才允许清理：
        #: token 校验看墙钟，单看单调时钟会在墙钟回拨后留下可重放窗口。
        self._used_tokens: dict[str, tuple[float, float]] = {}
        #: 覆盖"判定 → 下发 → 回读"的全局写锁。读（轮询）不参与。
        self._write_lock = asyncio.Lock()
        #: 串行化急停批次（不与普通批次抢全局写锁，避免被在途批次/回读阻塞）。
        self._emergency_lock = asyncio.Lock()
        #: 只包住单次硬件写：普通写在锁内复核急停代次，急停最多等当前一次写操作，
        #: 不会排在整批命令与回读之后。
        self._hardware_lock = asyncio.Lock()
        #: 跨进程共享急停状态（可注入）；本地状态始终也参与合并，共享存储故障时
        #: 仍能在本进程置位闩锁。
        self._shared_estop = estop_state
        self._local_estop = InMemoryEstopState()
        #: 共享状态写失败时的进程内兜底闩锁（共享健康时以共享状态为准）。
        self._local_fallback_halted = False
        #: 无人值守任务授权查询器。只由运行时注入；Skill/模型无法设置。
        self._grant_verifier: Callable[[str], WriteGrant | None] | None = None
        #: 当前调度库的共享急停代次；注入后 `_valid_grant` 会核对授权代次。
        self._grant_generation_provider: Callable[[], int | None] | None = None
        #: 急停副作用钩子（推进调度库代次/作废授权）。只由运行时注入。
        self._estop_hook: Callable[[str, str], None] | None = None
        #: 钩子失败后置位：授权可能没有作废，`_valid_grant` 必须一律返回 None，
        #: 直到复位时重试钩子成功。
        self._grants_must_reapprove = False
        #: 尚未成功执行的急停钩子参数（复位时重试）。
        self._pending_estop_hook: tuple[str, str] | None = None
        #: 后台等待的钩子任务（避免被 GC；同时防止循环阻塞）。
        self._hook_tasks: set[asyncio.Task[None]] = set()
        #: 在途急停批次计数；大于 0 时 reset_estop 不得解除闩锁（并发急停时
        #: 先完成的一批不能把仍在执行的那批的闩锁放掉）。
        self._emergency_in_progress = 0
        self._staleness: dict[PointKey, timedelta] = {
            (device.id, spec.name): spec.stale_after
            for device in registry.all()
            for spec in device.profile.points.values()
        }
        # 互锁条件点与档案登记点不能被影子容量淘汰：缺了条件点会 fail-closed，
        # 后续写入被永久拒绝。提供器动态读取，策略热更新后新增条件点同样受保护；
        # 未知/动态点仍受 capacity 限制。
        self._shadow.protect(self._protected_points())
        self._shadow.set_protected_provider(self._protected_points)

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
        """急停闩锁是否生效（跨进程共享时动态读取）。普通写入在复位前一律拒绝。"""
        return self._estop_snapshot().halted

    @property
    def estop_generation(self) -> int:
        """急停代次。急停递增；任务授权绑定批准时的代次，急停后旧授权自动失效。"""
        return self._estop_snapshot().generation

    def _estop_snapshot(self) -> EstopSnapshot:
        """合并共享状态与本地状态；共享存储读失败按"已闩锁" fail-closed。"""
        local = self._local_estop.snapshot()
        if self._shared_estop is None:
            return local
        try:
            shared = self._shared_estop.snapshot()
        except Exception:  # noqa: BLE001 - 状态不可读时绝不能放行普通写入
            logger.exception("读取共享急停状态失败，按已闩锁处理")
            return EstopSnapshot(
                halted=True,
                generation=local.generation,
                estop_at=local.estop_at,
            )
        estop_at = local.estop_at
        if shared.estop_at is not None and (
            estop_at is None or shared.estop_at > estop_at
        ):
            estop_at = shared.estop_at
        # 本地代次领先共享代次 = 本地闩锁还没落到共享状态（写共享期间或被取消）：
        # 这期间必须以本地闩锁为准，否则新普通写入能绕过。代次相等后共享状态是
        # 权威——别的进程 reset 后本进程的旧本地闩锁不能再把系统锁死。
        local_pending = local.generation > shared.generation
        return EstopSnapshot(
            halted=(local.halted and local_pending)
            or shared.halted
            or self._local_fallback_halted,
            generation=max(local.generation, shared.generation),
            estop_at=estop_at,
        )

    async def _estop_snapshot_async(self) -> EstopSnapshot:
        """异步路径读取急停快照：共享存储是同步 SQLite，放到线程里读。

        没有共享状态时（纯内存）直接返回，不产生线程调度开销。
        """
        if self._shared_estop is None:
            return self._estop_snapshot()
        return await asyncio.to_thread(self._estop_snapshot)

    def set_estop_state(self, state: EstopState | None) -> None:
        """注入跨进程共享急停状态；传入 None 退回进程内状态（装配阶段调用）。"""
        self._shared_estop = state

    def set_estop_hook(self, hook: Callable[[str, str], None] | None) -> None:
        """注入急停副作用钩子（函数签名 `(actor, reason)`）。仅运行时装配阶段调用。"""
        self._estop_hook = hook

    def set_grant_generation_provider(
        self, provider: Callable[[], int | None] | None
    ) -> None:
        """注入当前共享急停代次读取器，用于 `_valid_grant` 核对授权代次。"""
        self._grant_generation_provider = provider

    def set_grant_verifier(self, verifier: Callable[[str], WriteGrant | None] | None) -> None:
        """注入无人值守任务授权查询器（运行时装配阶段调用）。

        查询器接收 grant_id 返回服务端保存的授权快照，并负责按**跨进程共享的**
        急停代次/撤销状态返回 `None`；网关再核对授权记录里的急停代次、当前
        确认策略指纹与有效期。传入 `None` 可关闭。
        """
        self._grant_verifier = verifier

    def _grant_static_ok(self, grant: WriteGrant | None) -> bool:
        if grant is None or grant.revoked:
            return False
        try:
            if grant.expires_at is not None and utcnow() >= grant.expires_at:
                return False
        except TypeError:  # naive/aware 混用按不可信处理
            return False
        return grant.confirm_policy_hash == self._policy.confirm_policy_fingerprint()

    def _valid_grant(self, grant_id: str | None) -> WriteGrant | None:
        if not grant_id or self._grant_verifier is None:
            return None
        if self._grants_must_reapprove:
            # 急停钩子失败过：授权表可能没作废，任何旧授权都不能再用。
            return None
        try:
            grant = self._grant_verifier(grant_id)
        except Exception:  # noqa: BLE001 - 授权查询异常按"无授权"处理，绝不自动放行
            return None
        if not self._grant_static_ok(grant):
            return None
        assert grant is not None
        # 共享急停代次是安全事实来源：任何情况下都必须与授权代次一致。
        try:
            shared_generation = self.estop_generation
        except Exception:  # noqa: BLE001 - 状态不可读绝不自动放行
            return None
        if grant.estop_generation != shared_generation:
            return None
        if self._grant_generation_provider is not None:
            try:
                current_generation = self._grant_generation_provider()
            except Exception:  # noqa: BLE001 - 读取失败绝不自动放行
                return None
            if current_generation is None or grant.estop_generation != current_generation:
                return None
        return grant

    async def _valid_grant_async(self, grant_id: str | None) -> WriteGrant | None:
        """异步授权核验：SQLite/查询器与共享快照都放到线程里，不阻塞事件循环。"""
        if not grant_id or self._grant_verifier is None:
            return None
        if self._grants_must_reapprove:
            return None
        try:
            grant = await asyncio.to_thread(self._grant_verifier, grant_id)
        except Exception:  # noqa: BLE001
            return None
        if not self._grant_static_ok(grant):
            return None
        assert grant is not None
        try:
            snapshot = await self._estop_snapshot_async()
        except Exception:  # noqa: BLE001
            return None
        if grant.estop_generation != snapshot.generation:
            return None
        if self._grant_generation_provider is not None:
            try:
                current_generation = await asyncio.to_thread(
                    self._grant_generation_provider
                )
            except Exception:  # noqa: BLE001
                return None
            if current_generation is None or grant.estop_generation != current_generation:
                return None
        return grant

    async def read(self, device_id: str, point: str) -> PointReading:
        """读取一个点并刷新影子状态。

        总线故障与解码异常**不抛错**——返回一条 `quality=ERROR` 的读数，
        保留上一次的值与**读取时刻**以便排查（不要把旧读数伪装成刚读到）。
        读不到和读到错值是两件事，用 quality 区分。
        """
        device = self._registry.get(device_id)
        spec = device.spec(point)  # 点位不存在是编程错误，直接抛
        last = self._shadow.get(device_id, point)
        try:
            reading = await device.read_point(point)
        except Exception as exc:  # noqa: BLE001 - 读/解码异常都转 ERROR 读数，BaseException 继续传播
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
        grant_id: str | None = None,
    ) -> PolicyDecision:
        """写前预演：用当前影子状态判定，但**不写硬件、不写审计**。

        与 `write()` 使用同一把写锁、同一份快照与同一条策略入口，因此
        "预演会放行"与"立刻执行会放行"在状态不变时一致（状态可能在这两步
        之间变化，预演不是承诺）。会刷新陈旧/缺失的互锁条件点——这只是读。

        命中确认规则时返回的 token 是签名标记为 `preview` 的不可执行凭证：
        只能用于展示，`confirm()` 会拒绝，不会留下可绕过确认的副作用。
        `grant_id` 与 `write()` 语义一致：有效任务授权时预演也按跳过确认判定。

        用途：现场改策略/接线前先确认目标点会被哪条规则拦住；CLI
        `set --dry-run` 与脚本前置检查都走这里。急停闩锁生效时直接拒绝。
        """
        if (await self._estop_snapshot_async()).halted:
            return PolicyDecision.deny(
                "estop_latch", "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume"
            )
        async with self._write_lock:
            if (await self._estop_snapshot_async()).halted:
                return PolicyDecision.deny(
                    "estop_latch", "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume"
                )
            await self._refresh_interlock_points()
            # 刷新期间可能触发急停：预演也必须反映闩锁，而不是给出一份
            # 急停前的旧判定。
            if (await self._estop_snapshot_async()).halted:
                return PolicyDecision.deny(
                    "estop_latch", "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume"
                )
            ctx = PolicyContext(
                snapshot=self._shadow.snapshot(self._staleness),
                last_writes=dict(self._last_writes),
                risk=risk,
                batch_size=1,
            )
            decision = self._policy.evaluate(command, ctx, preview=True)
            if decision.verdict is PolicyVerdict.CONFIRM and grant_id:
                grant = await self._valid_grant_async(grant_id)
                if grant is not None:
                    approved = self._policy.evaluate(command, ctx, skip_confirm=True)
                    if approved.allowed:
                        return PolicyDecision.allow(
                            f"无人值守任务 {grant.task_id} 已授权"
                            f"（原确认规则：{decision.rule_id or 'confirm'}）"
                        )
            return decision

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

        if emergency:
            # 急停不抢普通批次的全局写锁：它只需要一个独立批次锁串行化多次急停，
            # 真正的硬件互斥由 `_hardware_lock` 保证——最多等待当前一次写操作，
            # 不会排在在途批次的剩余命令与回读之后。
            async with self._emergency_lock:
                return await self._run_emergency_batches(commands, risk=risk)

        if (await self._estop_snapshot_async()).halted:
            return [
                self._rejected(
                    command,
                    "estop_latch",
                    "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume",
                )
                for command in commands
            ]

        async with self._write_lock:
            snap = await self._estop_snapshot_async()
            if snap.halted:
                return [
                    self._rejected(
                        command,
                        "estop_latch",
                        "急停尚未复位，拒绝普通写入；确认现场安全后执行 resume",
                    )
                    for command in commands
                ]
            epoch = snap.generation
            return await self._run_batch(
                commands,
                risk=risk,
                emergency=False,
                grant_id=grant_id,
                epoch=epoch,
            )

    async def _run_emergency_batches(
        self, commands: Sequence[DeviceCommand], *, risk: RiskLevel
    ) -> list[CommandReceipt]:
        """按设备分组并发下发急停批次。

        同一设备内部仍按点表串行；不同设备之间并发，避免一台离线设备的
        connect() 超时拖住后续设备的断开。回执顺序按命令中设备首次出现的顺序。
        """
        groups: dict[str, list[DeviceCommand]] = {}
        for command in commands:
            groups.setdefault(command.device_id, []).append(command)
        parts = await asyncio.gather(
            *(
                self._run_batch(
                    group, risk=risk, emergency=True, grant_id=None, epoch=None
                )
                for group in groups.values()
            )
        )
        return [receipt for part in parts for receipt in part]

    async def _run_batch(
        self,
        commands: Sequence[DeviceCommand],
        *,
        risk: RiskLevel,
        emergency: bool,
        grant_id: str | None,
        epoch: int | None,
    ) -> list[CommandReceipt]:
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
        batch_grant_id: str | None = None
        if not emergency and any(d.verdict is PolicyVerdict.CONFIRM for d in decisions):
            grant = await self._valid_grant_async(grant_id)
            if grant is not None:
                batch_grant_id = grant_id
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
        emergency_failed_devices: set[str] = set()
        for index, (command, decision) in enumerate(
            zip(commands, final_decisions, strict=True)
        ):
            if not emergency:
                estop = await self._estop_snapshot_async()
                if estop.halted or estop.generation != epoch:
                    receipts.append(
                        self._rejected(
                            command,
                            "estop_abort",
                            "急停已触发，本批次剩余命令中止（未下发）",
                        )
                    )
                    continue
                if index > 0:
                    # 授权可能在批次执行中途被撤销/到期：后续命令必须重新核验，
                    # 不能拿着批次开始时的一次性授权把剩余点位写完。
                    if batch_grant_id and (
                        await self._valid_grant_async(grant_id) is None
                    ):
                        receipts.append(
                            self._rejected(
                                command,
                                "grant_revoked",
                                "任务授权已失效或已撤销，剩余命令中止（未下发）",
                            )
                        )
                        continue
                    if decision.verdict is PolicyVerdict.ALLOW:
                        # 逐条复核：快照是写前的，前面的写入/轮询可能已改变互锁、
                        # 设备状态或频率条件。绝不能拿旧判定执行后续命令。
                        fresh_ctx = PolicyContext(
                            snapshot=self._shadow.snapshot(self._staleness),
                            last_writes=dict(self._last_writes),
                            risk=risk,
                            batch_size=len(commands),
                        )
                        fresh = self._policy.evaluate(command, fresh_ctx)
                        if fresh.verdict is PolicyVerdict.CONFIRM and batch_grant_id:
                            still = await self._valid_grant_async(grant_id)
                            if still is not None:
                                checked = self._policy.evaluate(
                                    command, fresh_ctx, skip_confirm=True
                                )
                                if checked.allowed:
                                    fresh = PolicyDecision.allow(
                                        f"无人值守任务 {still.task_id} 已授权"
                                        f"（原确认规则：{fresh.rule_id or 'confirm'}）"
                                    )
                        if fresh.verdict is not PolicyVerdict.ALLOW:
                            if fresh.verdict is PolicyVerdict.CONFIRM:
                                # 拒绝回执不得携带新签发的可执行 token。
                                fresh = fresh.model_copy(update={"confirm_token": None})
                                detail = (
                                    "批次执行中状态变化，后续命令命中确认规则"
                                    f"（{fresh.rule_id or 'confirm'}），需重新发起操作（未下发）"
                                )
                            else:
                                detail = f"批次执行中复核未通过：{fresh.reason}"
                            receipts.append(
                                self._rejected(
                                    command,
                                    fresh.rule_id or "batch_recheck",
                                    detail,
                                    decision=fresh,
                                )
                            )
                            continue
                        decision = fresh
            receipts.append(
                await self._execute(
                    command,
                    decision,
                    emergency=emergency,
                    epoch=epoch,
                    emergency_failed_devices=emergency_failed_devices,
                )
            )
        return receipts

    async def confirm(
        self,
        command: DeviceCommand,
        token: str,
    ) -> CommandReceipt:
        """带确认 token 重放一次被拦下的写入。

        token 绑定 `设备|点|值|规则|签发时刻|风险等级|actor|reason|过期时刻`；
        任一变化即失效（Agent 待确认通道的 `人工确认：<规则说明>` 由签发时
        签名绑定的备用 reason 摘要放行，任意其它改写拒绝）。
        预演签发的 token 标记为不可执行，这里一律拒绝。
        token **单次使用**：确认成功后立即作废，重放返回 rejected。
        注意已用 token 表是**进程内**的：多进程共享同一 `SWITCHBOARD_CONFIRM_SECRET`
        时，同一 token 理论上可在每个进程各确认一次；需要严格跨进程单次使用时
        应只让一个进程提供确认入口，或后续引入持久化 used-token 存储。
        急停之后签发的旧 token 与停机闩锁都会让确认失败。
        """
        rejection = await self._confirm_rejection_async(command, token)
        if rejection is not None:
            return rejection

        async with self._write_lock:
            rejection = await self._confirm_rejection_async(command, token)
            if rejection is not None:
                return rejection

            # 复核：确认 token 解除签发时命中的**全部**确认规则（重叠规则一次
            # 确认即可完成），其余规则仍按当前状态与签发时的原始风险等级判定。
            # 签发 token 之后世界可能变了（总闸闭合、设备掉线、值越界），
            # 不能拿旧判定当通行证。
            info = self._policy.verify_token_details(token, command)
            if info is None:  # _confirm_rejection 已挡过，防御并发/时钟边界
                return self._rejected(
                    command, "confirm_token", "确认 token 无效、已过期或已使用"
                )
            epoch = (await self._estop_snapshot_async()).generation
            await self._refresh_interlock_points()
            # 刷新期间可能发生「急停 → 复位」：重新做廉价检查会看到新的
            # estop_at（签发时刻早于急停时刻 → token 作废）以及新的闩锁。
            rejection = await self._confirm_rejection_async(command, token)
            if rejection is not None:
                return rejection
            if (await self._estop_snapshot_async()).generation != epoch:
                return self._rejected(
                    command,
                    "estop_abort",
                    "急停已触发，确认命令中止（未下发）",
                )
            ctx = PolicyContext(
                snapshot=self._shadow.snapshot(self._staleness),
                last_writes=dict(self._last_writes),
                risk=info.risk,
                batch_size=1,
            )
            recheck = self._policy.evaluate(
                command, ctx, ignore_confirm_rules=info.confirmed_rule_ids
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
                # 拒绝回执绝不能携带复核判定新签发的可执行 token：
                # 否则调用方可以拿它再 confirm 一次绕过新加的确认规则。
                if recheck.confirm_token is not None:
                    recheck = recheck.model_copy(update={"confirm_token": None})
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
            if (await self._estop_snapshot_async()).halted:
                return self._rejected(
                    command, "estop_latch", "急停尚未复位，确认被拒绝"
                )
            if (await self._estop_snapshot_async()).generation != epoch:
                return self._rejected(
                    command,
                    "estop_abort",
                    "急停已触发，确认命令中止（未下发）",
                )
            return await self._execute(
                command,
                PolicyDecision(
                    verdict=PolicyVerdict.ALLOW,
                    rule_id=info.rule_id,
                    reason=f"已确认（{info.rule_id}）",
                ),
                epoch=epoch,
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

        先同步置闩锁与推进代次（含跨进程共享状态与授权作废钩子），再进入
        独立急停批次：在途普通批次在下一个点/下一次硬件写前看到代次变化
        并中止；急停自身最多等待当前一次硬件写操作，不排在整批与回读之后。
        """
        now = utcnow()
        self._emergency_in_progress += 1
        hook_task: asyncio.Task[None] | None = None
        try:
            await self._latch_estop_async(now, actor=actor, reason=reason)
            if self._estop_hook is not None:
                # 授权作废钩子要写 SQLite，放到线程里与硬件急停下发并发执行：
                # 硬件断开不能等调度库事务提交，钩子失败也不影响下发（但会
                # 通过 _grants_must_reapprove 让旧授权无法使用）。
                hook_task = asyncio.create_task(self._run_estop_hook(actor, reason))
                self._hook_tasks.add(hook_task)
                hook_task.add_done_callback(self._hook_tasks.discard)

            failures: list[CommandReceipt] = []
            targets: list[Device] = []
            if devices is not None:
                device_ids = list(devices)
                if not device_ids:
                    logger.warning("急停目标设备列表为空，未下发任何断开命令")
                    self._audit.record_event(
                        "estop_no_targets",
                        actor=actor,
                        detail="急停目标设备列表为空，未下发任何断开命令",
                        data={"reason": reason},
                    )
                    return []
                for item in device_ids:
                    try:
                        targets.append(self._registry.get(item))
                    except ProfileError as exc:
                        logger.error("急停目标设备不存在 %s：%s", item, exc)
                        failures.append(
                            self._emergency_failure(
                                device_id=item,
                                point="",
                                actor=actor,
                                reason=reason,
                                detail=f"急停目标设备不存在：{exc}",
                                status=ReceiptStatus.REJECTED,
                                decision=PolicyDecision.deny("static", str(exc)),
                            )
                        )
            elif device_id is not None:
                try:
                    targets = [self._registry.get(device_id)]
                except ProfileError as exc:
                    logger.error("急停目标设备不存在 %s：%s", device_id, exc)
                    failures.append(
                        self._emergency_failure(
                            device_id=device_id,
                            point="",
                            actor=actor,
                            reason=reason,
                            detail=f"急停目标设备不存在：{exc}",
                            status=ReceiptStatus.REJECTED,
                            decision=PolicyDecision.deny("static", str(exc)),
                        )
                    )
            else:
                targets = self._registry.all()

            commands: list[DeviceCommand] = []
            for device in targets:
                for spec in device.profile.writable_points():
                    if not spec.emergency_stop:
                        continue
                    value = self._emergency_command_value(spec)
                    if value is None:
                        detail = (
                            f"急停安全值无法构造或不可编码（{spec.name}），"
                            "该点未下发断开命令"
                        )
                        logger.error("急停命令构造失败，%s.%s：%s", device.id, spec.name, detail)
                        failures.append(
                            self._emergency_failure(
                                device_id=device.id,
                                point=spec.name,
                                actor=actor,
                                reason=reason,
                                detail=detail,
                                status=ReceiptStatus.FAILED,
                                decision=PolicyDecision.deny(
                                    "emergency_safe_value", detail
                                ),
                                requested=False if spec.kind.is_bit else 0,
                                transport=device.profile.transport.describe(),
                            )
                        )
                        continue
                    try:
                        commands.append(
                            DeviceCommand(
                                device_id=device.id,
                                point=spec.name,
                                value=value,
                                actor=actor,
                                reason=reason,
                            )
                        )
                    except Exception as exc:  # noqa: BLE001 - 记录并继续其余点位
                        detail = f"急停命令构造失败，{device.id}.{spec.name} 未下发：{exc}"
                        logger.error("%s", detail)
                        failures.append(
                            self._emergency_failure(
                                device_id=device.id,
                                point=spec.name,
                                actor=actor,
                                reason=reason,
                                detail=detail,
                                status=ReceiptStatus.FAILED,
                                decision=PolicyDecision.deny(
                                    "emergency_safe_value", detail
                                ),
                                requested=False if spec.kind.is_bit else 0,
                                transport=device.profile.transport.describe(),
                            )
                        )
            if not commands and not failures:
                return []
            receipts: list[CommandReceipt] = []
            if commands:
                # 急停授权只存在于这一行：外部拿不到 emergency=True 的命令。
                receipts = await self._write_many(
                    commands, risk=RiskLevel.HIGH, emergency=True
                )
            return [*receipts, *failures]
        finally:
            if hook_task is not None:
                # 硬件批次已完成；再等钩子一小会儿（绝大多数情况毫秒级完成）。
                # 超时也让急停尽快返回：旧授权已因共享代次不匹配而失效。
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(hook_task), timeout=0.2)
            self._emergency_in_progress -= 1

    @staticmethod
    def _emergency_command_value(spec: PointSpec) -> PointValue | None:
        """急停目标值：优先 `emergency_safe_value`，越界/不可编码时回退到范围内可表示值。

        例如 `max_value < 0` 且没有 `min_value` 的模拟量，默认回退值 0 会被
        量程/编码拒绝；这里改用 `max_value`（最接近 0 的合法边界）。仍找不到
        任何合法值时返回 None，由调用方返回失败回执并记审计（不能静默跳过）。
        """
        try:
            value = spec.emergency_safe_value
        except Exception:  # noqa: BLE001 - 档案属性异常按"无法构造"处理
            return None
        if spec.kind.is_bit:
            return value if isinstance(value, bool) else None
        candidates: list[PointValue] = []
        for candidate in (value, spec.max_value, spec.min_value, 0, spec.offset):
            if candidate is None or isinstance(candidate, bool):
                continue
            if candidate not in candidates:
                candidates.append(candidate)
        for candidate in candidates:
            try:
                spec.encode(candidate)
            except Exception:  # noqa: BLE001 - 非有限/越界/不可表示都不行
                continue
            return candidate
        return None

    def _emergency_failure(
        self,
        *,
        device_id: str,
        point: str,
        actor: str,
        reason: str,
        detail: str,
        status: ReceiptStatus,
        decision: PolicyDecision,
        requested: PointValue | None = None,
        transport: str = "",
    ) -> CommandReceipt:
        """为未能下发急停的目标生成并记录一条失败/拒绝回执。"""
        placeholder: PointValue = (
            requested if requested is not None else False
        )
        command = DeviceCommand(
            device_id=device_id or "unknown",
            point=point,
            value=placeholder,
            actor=actor,
            reason=reason,
        )
        receipt = CommandReceipt(
            command_id=new_id("cmd"),
            status=status,
            device_id=device_id,
            point=point,
            requested=placeholder,
            prev=None,
            final=None,
            decision=decision,
            transport=transport,
            detail=detail,
            emergency=True,
        )
        return self._record(command, receipt)

    async def _run_estop_hook(self, actor: str, reason: str) -> None:
        hook = self._estop_hook
        if hook is None:
            return
        try:
            await asyncio.to_thread(hook, actor, reason)
        except Exception:  # noqa: BLE001 - 授权清理失败不能阻止硬件急停
            self._grants_must_reapprove = True
            self._pending_estop_hook = (actor, reason)
            logger.exception(
                "急停后置钩子执行失败（任务授权可能未作废）；复位前将重试并拒绝旧授权"
            )
        else:
            self._grants_must_reapprove = False
            self._pending_estop_hook = None

    def _latch_shared(self, moment: datetime) -> None:
        """同步写共享闩锁/代次（可在工作线程中调用；失败退回本地兜底闩锁）。"""
        if self._shared_estop is None:
            return
        try:
            self._shared_estop.latch(moment)
        except Exception:  # noqa: BLE001 - 本地闩锁已置位，继续急停下发
            self._local_fallback_halted = True
            logger.exception("写共享急停状态失败，仅本进程闩锁生效")

    async def _latch_estop_async(
        self, moment: datetime, *, actor: str, reason: str
    ) -> None:
        """同步置本地闩锁，再把共享 SQLite 写入放到线程里（不阻塞事件循环）。

        本地闩锁先于任何 await 置位；共享写入用 shield 包住，调用方被取消时
        后台线程仍会写完，不会让跨进程只看到"本地已停、共享未停"的半套状态。
        """
        self._local_estop.latch(moment)
        if self._shared_estop is not None:
            await asyncio.shield(asyncio.to_thread(self._latch_shared, moment))

    def _latch_estop(self, moment: datetime, *, actor: str, reason: str) -> None:
        """同步置位本地与共享闩锁、推进代次（保留同步入口）。"""
        self._local_estop.latch(moment)
        self._latch_shared(moment)

    def reset_estop(self) -> None:
        """复位急停闩锁。

        只解除"拒绝普通写入"这一条；急停已经发生的事实（审计、代次、
        旧 token 作废）不可撤销。复位前必须由人确认现场安全。

        急停批次仍在执行时拒绝复位（保持闩锁），避免普通写入插到急停批次
        中间把已断开的输出重新合上。上次急停钩子失败留下的授权作废重试也在
        这里进行；重试仍失败时继续保持 `_grants_must_reapprove`，旧授权不会复活。
        """
        if self._emergency_in_progress > 0:
            logger.warning("急停批次仍在执行，拒绝复位急停闩锁")
            return
        if self._pending_estop_hook is not None and self._estop_hook is not None:
            actor, reason = self._pending_estop_hook
            try:
                self._estop_hook(actor, reason)
            except Exception:  # noqa: BLE001 - 重试失败则继续保持授权不可用
                logger.exception("重试急停授权作废钩子失败，旧授权仍被拒绝")
            else:
                self._grants_must_reapprove = False
                self._pending_estop_hook = None
        self._local_estop.reset()
        self._local_fallback_halted = False
        if self._shared_estop is not None:
            try:
                self._shared_estop.reset()
            except Exception:  # noqa: BLE001 - 共享状态失败时本地仍复位
                logger.exception("复位共享急停状态失败")

    # -- 执行 -------------------------------------------------------------- #

    async def _execute(
        self,
        command: DeviceCommand,
        decision: PolicyDecision,
        *,
        emergency: bool = False,
        epoch: int | None = None,
        emergency_failed_devices: set[str] | None = None,
    ) -> CommandReceipt:
        try:
            device = self._registry.get(command.device_id)
            spec = device.spec(command.point)
            transport_desc = device.profile.transport.describe()
        except Exception as exc:  # noqa: BLE001 - 解析期业务异常一律转回执；BaseException 继续传播
            if not isinstance(exc, ProfileError):
                logger.exception(
                    "解析写入目标异常：%s.%s", command.device_id, command.point
                )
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
            except Exception:  # noqa: BLE001 - 预读只补全审计上下文；BaseException 继续传播
                # 预读只用于补全审计上下文；解码等异常同样不能把写入升级成异常。
                prev_value = None

        if not device.connected:
            if not emergency:
                return self._failed(command, device, "设备未连接", decision)
            # 急停尽力下发：若连接还没建立，先补一次连接。同一急停批次里
            # 每台设备最多尝试一次连接；连接失败（含非 TransportError 的
            # 配置/IO 异常）只影响该设备，不拖垮其它设备的急停下发。
            if (
                emergency_failed_devices is not None
                and command.device_id in emergency_failed_devices
            ):
                return self._failed(
                    command,
                    device,
                    "设备未连接（本批次此前连接已失败，不再重试）",
                    decision,
                    emergency=True,
                )
            try:
                await device.connect()
            except Exception as exc:  # noqa: BLE001 - 单设备连接失败不能终止急停
                if emergency_failed_devices is not None:
                    emergency_failed_devices.add(command.device_id)
                logger.error("急停连接设备 %s 失败：%s", command.device_id, exc)
                return self._failed(
                    command,
                    device,
                    f"设备未连接: {exc}",
                    decision,
                    emergency=emergency,
                )
            if not device.connected:
                if emergency_failed_devices is not None:
                    emergency_failed_devices.add(command.device_id)
                return self._failed(
                    command,
                    device,
                    "设备未连接（connect 返回后仍未建立连接）",
                    decision,
                    emergency=emergency,
                )

        try:
            async with self._hardware_lock:
                # 真正的下发闸口：急停可能在本命令的预读/连接/等待锁期间发生
                # （甚至已经复位，只能靠代次识别）。锁内复核代次与闩锁，确保
                # 急停之后不会有普通命令落到硬件上。
                if not emergency and epoch is not None:
                    snap = await self._estop_snapshot_async()
                    if snap.halted or snap.generation != epoch:
                        return self._rejected(
                            command,
                            "estop_abort",
                            "急停已触发，本命令中止（未下发）",
                        )
                await device._write_point(command.point, command.value)
        except TransportTimeout as exc:
            # 写帧可能已经发出，只是没等到回应。这里既不能断言失败（重试可能
            # 让物理动作执行两次），也不能断言成功。记下变位时刻以便频率保护
            # 继续有效，并如实标成 UNVERIFIED。影子状态里的旧读数不再可信，
            # 立即降级为 STALE，避免后续互锁拿旧 GOOD 读数放行。
            self._last_writes[(command.device_id, command.point)] = time.monotonic()
            self._mark_shadow_stale(command.device_id, command.point, command.value)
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
        except Exception as exc:  # noqa: BLE001 - 写路径返回回执不抛业务异常；BaseException 继续传播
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
            except Exception as exc:  # noqa: BLE001 - 回读失败不抛业务异常；BaseException 继续传播
                # 已有写帧下发；回读传输失败或解码失败都只能标成不可验证，
                # 不能把业务异常穿出 write() 导致这条动作没有审计。
                final = None
                verified = None
                readback_failed = True
                self._mark_shadow_stale(command.device_id, command.point, command.value)
                detail = f"写入成功但回读失败：{exc}"
        else:
            # 跳过回读 = 没有证据。不要拿请求值伪造一条 GOOD 影子状态：
            # 后续互锁/策略会把虚构读数当成事实。保留原读数并标 STALE。
            final = None
            verified = None
            detail = "已跳过回读校验（--no-verify）；写入是否生效未知"
            self._mark_shadow_stale(command.device_id, command.point, command.value)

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

    def _mark_shadow_stale(
        self, device_id: str, point: str, fallback: PointValue | None = None
    ) -> None:
        """写入结果不可验证时把影子读数降级为 STALE（保留值/时刻供排查）。

        缺少证据时旧 GOOD 读数可能已经是过时的写前值；互锁对非 GOOD 读数
        fail-closed，后续受保护写入会立即被拒绝，而不是等 stale_after 到期。
        影子本来没有该点时补一条 STALE 占位读数，避免点看起来"未知/缺失"之外
        还被当作没有变化。
        """
        current = self._shadow.get(device_id, point)
        if current is not None:
            if current.quality is not Quality.STALE:
                self._shadow.update(current.with_quality(Quality.STALE))
            return
        if fallback is not None:
            self._shadow.update(
                PointReading(
                    device_id=device_id,
                    point=point,
                    value=fallback,
                    quality=Quality.STALE,
                )
            )

    def _protected_points(self) -> frozenset[PointKey]:
        """影子状态中不可被容量淘汰的点：互锁条件点 + 档案登记点。

        动态读取（策略热更新后新增的互锁条件点在下一次淘汰前即受保护）。
        读取失败时不抛错，交由影子保留已登记/上次成功取得的安全点。
        """
        keys: set[PointKey] = set()
        try:
            keys.update(self._policy.watch_points())
        except Exception:  # noqa: BLE001 - 保护集合读取失败不能打断写入/状态更新
            logger.exception("读取互锁条件点失败")
        try:
            for device in self._registry.all():
                keys.update(
                    (device.id, name) for name in device.profile.points
                )
        except Exception:  # noqa: BLE001 - 同上
            logger.exception("读取档案登记点失败")
        return frozenset(keys)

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
            except Exception:  # noqa: BLE001 - 装载期已校验；防御装配期被替换的情况
                continue
            # 用影子状态的陈旧判定（单调时钟），不要拿墙钟自己算 age：
            # 墙钟回拨会让旧读数看起来"还新鲜"，互锁随后按 stale fail-closed 拒绝，
            # 系统就只能靠人重启恢复。
            reading = self._shadow.aged(device_id, point, spec.stale_after)
            if reading is None or reading.quality is not Quality.GOOD:
                try:
                    await self.read(device_id, point)
                except Exception:  # noqa: BLE001 - 刷新失败不打断写入；保持 fail-closed 语义
                    continue

    async def _confirm_rejection_async(
        self, command: DeviceCommand, token: str
    ) -> CommandReceipt | None:
        """确认前的廉价检查（不碰总线）。返回非 None 表示拒绝。"""
        snapshot = await self._estop_snapshot_async()
        if snapshot.halted:
            return self._rejected(
                command, "estop_latch", "急停尚未复位，确认被拒绝"
            )
        self._prune_used_tokens()
        if token in self._used_tokens:
            return self._rejected(
                command,
                "confirm_token",
                "确认 token 无效、已过期或已使用，请重新发起操作",
            )
        info = self._policy.verify_token_details(token, command)
        if info is None:
            return self._rejected(
                command,
                "confirm_token",
                "确认 token 无效、已过期或已使用，请重新发起操作",
            )
        if (
            snapshot.estop_at is not None
            and info.issued <= snapshot.estop_at.timestamp()
        ):
            return self._rejected(
                command,
                "confirm_token",
                "该确认 token 在最近一次急停之前签发，已作废，请重新发起操作",
            )
        return None

    def _token_issued_before_estop(self, token: str) -> bool:
        """token 的显式签发时刻是否早于最近一次急停（保留兼容入口）。"""
        snapshot = self._estop_snapshot()
        if snapshot.estop_at is None:
            return False
        parts = token.split(".")
        if len(parts) not in (8, 9, 10):
            return False
        try:
            issued = int(parts[2]) / 1_000_000
        except ValueError:
            return False
        return issued <= snapshot.estop_at.timestamp()

    def _shadow_value(self, command: DeviceCommand) -> PointValue | None:
        reading = self._shadow.get(command.device_id, command.point)
        return reading.value if reading is not None else None

    def _transport_desc(self, device_id: str) -> str:
        try:
            return self._registry.get(device_id).profile.transport.describe()
        except ProfileError:
            return ""

    def _prune_used_tokens(self) -> None:
        # 清理同时要求单调时钟与墙钟都过期：token 校验看墙钟，墙钟回拨会让
        # 已经"过期"的 token 重新有效；只按单调时钟清理会留下可重放窗口。
        now_mono = time.monotonic()
        now_wall = utcnow().timestamp()
        for token, (mono_deadline, wall_deadline) in list(self._used_tokens.items()):
            if mono_deadline <= now_mono and wall_deadline <= now_wall:
                del self._used_tokens[token]

    def _mark_token_used(self, token: str) -> None:
        """记录 token 已用；同时保留单调时钟与墙钟截止时刻（抗墙钟回拨）。"""
        now_wall = utcnow().timestamp()
        parts = token.split(".")
        try:
            expires = float(parts[1]) / 1_000_000
        except (IndexError, ValueError):
            expires = now_wall + self._policy.config.confirm_ttl_s
        remaining = max(expires - now_wall, 0.0)
        self._used_tokens[token] = (
            time.monotonic() + remaining + _USED_TOKEN_GRACE_S,
            expires + _USED_TOKEN_GRACE_S,
        )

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
