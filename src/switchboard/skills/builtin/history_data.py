"""使用历史数据的查询与受控修改。

这些 Skill 只碰 `history/` 数据库，不碰任何设备：它们不产出 `DeviceCommand`，
也不经过 `CommandGateway`。修改历史不是硬件写路径，因此没有回读语义，
但删除会话必须在用户明确同意后才带 `confirm=true` 调用。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, StrictBool

from switchboard.history import HistoryCatalog, HistoryError
from switchboard.models import RiskLevel, SkillResult
from switchboard.skills.base import Skill, SkillContext
from switchboard.skills.builtin._helpers import StrictInteger, StrictNumber

#: 汇总里单条消息最多展示的字符数；完整内容在 `data` 里。
_MESSAGE_PREVIEW = 240


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _since_ms(hours: float) -> int | None:
    """`hours <= 0` 表示不设下限（全部历史）。"""
    if hours <= 0:
        return None
    return int((datetime.now(UTC) - timedelta(hours=hours)).timestamp() * 1000)


def _cutoff(hours: float) -> datetime | None:
    """时间窗起点（UTC aware）；`hours <= 0` 表示不设下限。"""
    if hours <= 0:
        return None
    return datetime.now(UTC) - timedelta(hours=hours)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


class QueryHistoryArgs(BaseModel):
    kind: Literal["sessions", "session", "energy", "energy_series"] = Field(
        description=(
            "sessions=最近会话列表；session=某段会话的消息；"
            "energy=用电/回路功率汇总；energy_series=最近采样序列"
        )
    )
    session_id: str = Field(
        default="", description="kind=session 时必填；其余留空字符串"
    )
    hours: StrictNumber = Field(
        default=0.0,
        ge=0,
        le=8760,
        description=(
            "只看最近多少小时；0 表示全部（energy_series 默认最近 24h）。"
            "sessions 按会话最近更新时间过滤，session 按消息时间过滤"
        ),
    )
    limit: StrictInteger = Field(default=20, ge=1, le=200, description="返回条数上限")


class QueryHistorySkill(Skill[QueryHistoryArgs]):
    name = "query_history"
    description = (
        "查询已保存的使用历史：最近的对话会话、某段对话的消息、累计用电/峰值/"
         "各回路功率与最近的采样序列。用户问「上次说了什么」「昨天用了多少电」"
        "「哪个回路功率最高」时使用。只读，不修改任何数据。"
    )
    risk = RiskLevel.READ
    args_model = QueryHistoryArgs

    async def run(self, args: QueryHistoryArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        store = ctx.history
        if store is None:
            return SkillResult.failure("使用历史未启用（runtime.yaml 的 history.enabled=false）。")

        # HistoryCatalog 的 SQLite 调用是阻塞 IO：放到线程里执行，
        # 不能卡住同进程的事件循环（Web / SSE / 急停入口共用它）。
        if args.kind == "sessions":
            return await asyncio.to_thread(self._sessions, store, args)
        if args.kind == "session":
            return await asyncio.to_thread(self._session, store, args)
        if args.kind == "energy":
            return await asyncio.to_thread(self._energy, store, args)
        return await asyncio.to_thread(self._energy_series, store, args)

    def _sessions(self, store: HistoryCatalog, args: QueryHistoryArgs) -> SkillResult:
        cutoff = _cutoff(args.hours)
        items = store.list_sessions(args.limit)
        if cutoff is not None:
            items = [item for item in items if _aware(item.updated_at) >= cutoff]
        if not items:
            if cutoff is not None:
                return SkillResult.success(
                    f"最近 {args.hours:g} 小时内没有会话。",
                    data={"sessions": [], "hours": args.hours},
                )
            return SkillResult.success("还没有保存过对话。", data={"sessions": []})
        prefix = (
            f"最近 {args.hours:g} 小时内的会话："
            if cutoff is not None
            else "最近会话："
        )
        lines = [
            f"- {item.session_id}  {item.updated_at.isoformat()}  "
            f"{item.message_count} 条  {item.title or '未命名'}"
            for item in items
        ]
        return SkillResult.success(
            prefix + "\n" + "\n".join(lines),
            data={
                "sessions": [item.model_dump(mode="json") for item in items],
                "hours": args.hours,
            },
        )

    def _session(self, store: HistoryCatalog, args: QueryHistoryArgs) -> SkillResult:
        if not args.session_id.strip():
            return SkillResult.failure("kind=session 需要提供 session_id。")
        record = store.load_session(args.session_id.strip())
        if record is None:
            return SkillResult.failure(f"没有找到会话 {args.session_id!r}。")
        cutoff = _cutoff(args.hours)
        messages = record.messages
        if cutoff is not None:
            messages = [entry for entry in messages if _aware(entry.ts) >= cutoff]
        window = (
            f"，最近 {args.hours:g} 小时内 {len(messages)} 条"
            if cutoff is not None
            else f"，{len(record.messages)} 条"
        )
        lines = []
        for entry in messages[-args.limit :]:
            text = entry.text.replace("\n", " ")
            if len(text) > _MESSAGE_PREVIEW:
                text = text[:_MESSAGE_PREVIEW] + "…"
            lines.append(f"[{entry.ts.isoformat()}] {entry.role}: {text}")
        body = "\n".join(lines) if lines else "（该时间窗内没有消息）"
        return SkillResult.success(
            f"会话 {record.session_id}（{record.title or '未命名'}"
            f"{window}，provider={record.provider or '-'}）：\n" + body,
            data={
                "session_id": record.session_id,
                "title": record.title,
                "provider": record.provider,
                "model": record.model,
                "hours": args.hours,
                "messages": [
                    entry.model_dump(mode="json") for entry in messages[-args.limit :]
                ],
            },
        )

    def _energy(self, store: HistoryCatalog, args: QueryHistoryArgs) -> SkillResult:
        since_ms = _since_ms(args.hours)
        window = store.energy_aggregate(since_ms=since_ms)
        totals = store.energy_totals()
        label = f"最近 {args.hours:g} 小时" if args.hours else "全部历史"
        lines = [
            f"{label}：{window['samples']} 个采样，"
            f"用电增量 {window['energy_kwh']} kWh，"
            f"峰值 {window['peak_kw'] if window['peak_kw'] is not None else '—'} kW"
            + (f"（{window['peak_at']}）" if window["peak_at"] else ""),
            f"自启用以来累计 {totals.energy_kwh:.6f} kWh，"
            f"历史峰值 {totals.peak_kw if totals.peak_kw is not None else '—'} kW",
        ]
        if totals.circuits:
            lines.append("各功率点：")
            for key, circuit in sorted(totals.circuits.items()):
                peak = circuit.peak_kw if circuit.peak_kw is not None else "—"
                lines.append(
                    f"- {key}：累计 {circuit.energy_kwh:.6f} kWh，峰值 {peak} kW"
                )
        return SkillResult.success(
            "\n".join(lines),
            data={
                "window": window,
                "totals": totals.model_dump(mode="json"),
            },
        )

    def _energy_series(self, store: HistoryCatalog, args: QueryHistoryArgs) -> SkillResult:
        hours = args.hours if args.hours > 0 else 24.0
        samples = store.energy_series(since_ms=_since_ms(hours), limit=args.limit)
        if not samples:
            return SkillResult.success(
                f"最近 {hours:g} 小时没有用电采样。", data={"samples": []}
            )
        lines = [
            f"{_iso(sample.t)}  功率={sample.power_kw} kW  "
            f"累计={sample.energy_kwh:.6f} kWh"
            for sample in samples
        ]
        return SkillResult.success(
            f"最近 {hours:g} 小时的 {len(samples)} 个采样：\n" + "\n".join(lines),
            data={
                "samples": [
                    {
                        "t": sample.t.isoformat(),
                        "power_kw": sample.power_kw,
                        "voltage_v": sample.voltage_v,
                        "current_a": sample.current_a,
                        "energy_kwh": sample.energy_kwh,
                        "circuits": sample.circuits,
                    }
                    for sample in samples
                ]
            },
        )


class UpdateHistoryArgs(BaseModel):
    action: Literal["rename_session", "delete_session"] = Field(
        description="rename_session 改标题；delete_session 删除整段会话"
    )
    session_id: str = Field(description="要修改的会话 id，可先用 query_history 查")
    title: str = Field(
        default="", max_length=80, description="action=rename_session 时的新标题"
    )
    confirm: StrictBool = Field(
        default=False,
        description="action=delete_session 必须由用户明确同意后设为 true",
    )


class UpdateHistorySkill(Skill[UpdateHistoryArgs]):
    name = "update_history"
    description = (
        "修改使用历史：重命名或删除一段对话。删除不可恢复，必须先向用户确认，"
        "得到同意后再带 confirm=true 重试。用电采样是测量数据，不提供修改。"
    )
    risk = RiskLevel.MEDIUM
    args_model = UpdateHistoryArgs

    async def run(self, args: UpdateHistoryArgs, ctx: SkillContext) -> SkillResult:
        args = self.require_args(args)
        store = ctx.history
        if store is None:
            return SkillResult.failure("使用历史未启用（runtime.yaml 的 history.enabled=false）。")
        session_id = args.session_id.strip()
        if not session_id:
            return SkillResult.failure("update_history 需要提供 session_id。")

        if args.action == "rename_session":
            if not args.title.strip():
                return SkillResult.failure("rename_session 需要提供非空 title。")
            try:
                updated = await asyncio.to_thread(
                    store.rename_session, session_id, args.title, actor=ctx.actor
                )
            except HistoryError as exc:
                return SkillResult.failure(str(exc))
            if updated is None:
                return SkillResult.failure(f"没有找到会话 {session_id!r}。")
            return SkillResult.success(
                f"已把会话 {session_id} 重命名为「{updated.title}」。",
                data={"session": updated.model_dump(mode="json")},
            )

        if session_id == ctx.session_id:
            return SkillResult.failure(
                "不能删除当前正在进行的会话：本轮结束时它会被重新写入。"
                "请先让用户新建会话或切换到另一段历史，再删除。"
            )
        if not args.confirm:
            return SkillResult.failure(
                f"删除会话 {session_id!r} 不可恢复。"
                "请先向用户确认，得到明确同意后再用 confirm=true 重试；不要自行确认。"
            )
        try:
            deleted = await asyncio.to_thread(
                store.delete_session, session_id, actor=ctx.actor
            )
        except HistoryError as exc:
            return SkillResult.failure(str(exc))
        if not deleted:
            return SkillResult.failure(f"没有找到会话 {session_id!r}。")
        return SkillResult.success(
            f"已删除会话 {session_id} 及其消息。",
            data={"session_id": session_id, "deleted": True},
        )
