"""HTTP API 与静态页面。

个人开箱即用：默认只监听 127.0.0.1，不设账号。若把 `runtime.yaml` 的
`server.bind` 改成非本机地址，启动时必须提供 `server.token_env` 指向的环境变量，
否则拒绝启动——这是刻意的 fail-closed。

边界：
- 急停走 `gateway.emergency_stop()`，不经过会话队列，不调用模型。
- 确认 token 只在 API 响应与页面上出现，**不进 tool_result**，模型无法自行确认。
- `/api/mock/*` 只在设备传输层是 Mock 时可用，其他情况返回 409。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from switchboard.agent.factory import build_llm, build_one
from switchboard.agent.session import AgentSession
from switchboard.config import Runtime
from switchboard.errors import (
    LLMError,
    PolicyConfigError,
    ProfileError,
    ScheduleError,
    SecretStoreError,
    SettingsError,
    SignalError,
)
from switchboard.history import HistoryError, classify_sql, forbidden_reason
from switchboard.models import (
    PendingConfirmation,
    PointReading,
    PointValue,
    finite_or_none,
    utcnow,
)
from switchboard.scheduling.models import ScheduleView
from switchboard.scheduling.runner import SchedulerRunner
from switchboard.settings import (
    LLMConfig,
    ProviderConfig,
    delete_provider,
    key_source,
    list_provider_origins,
    load_llm_config,
    local_settings_path,
    migrate_plaintext_keys,
    resolve_api_key,
    save_default,
    save_provider,
)
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.scene import SetSceneArgs
from switchboard.state.stream import ShadowBroadcaster
from switchboard.transport.mock import MockTransport

WEB_DIR = Path(__file__).parent / "web"

logger = logging.getLogger(__name__)

#: 同时保留的会话上限。超出的按插入顺序淘汰，并关闭其模型客户端。
MAX_SESSIONS = 32

#: 同时进行的模型调用上限。慢请求不应阻塞所有客户端的所有对话。
MAX_CONCURRENT_CHATS = 4

#: 这些地址视为本机；其余地址一律要求 token。只认字面值，不做 DNS 解析。
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_loopback(host: str) -> bool:
    return host in _LOOPBACK_HOSTS


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #


@dataclass
class SessionState:
    session: AgentSession
    provider: str
    model: str
    pending: dict[str, PendingConfirmation] = field(default_factory=dict)
    #: 会话级锁：同一个会话的对话串行；不同会话可并发。
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


# --------------------------------------------------------------------------- #
# 请求体
# --------------------------------------------------------------------------- #


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    session_id: str | None = None
    provider: str | None = None
    model: str | None = None
    reset: bool = Field(
        default=False,
        description="清空该会话历史（上下文超限后的恢复入口）",
    )


class ConfirmRequest(BaseModel):
    token: str


class SeedRequest(BaseModel):
    device: str
    point: str
    value: PointValue


class FaultRequest(BaseModel):
    device: str
    mode: Literal["offline", "fail_next_write", "exception_code"]
    enabled: bool = True
    code: int = Field(default=2, ge=1, le=255)


class ProviderEditRequest(BaseModel):
    """设置界面提交的 provider 字段；未给出的保持原值。

    `api_key` 语义：`None` 不改动 / 空字符串清除 / 其它值原样保存。
    `clear_api_key=True` 是显式清除（比依赖空字符串更不容易误伤）。
    未知字段直接拒绝（422）：静默忽略会让人以为改动生效了。
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["anthropic", "openai_compat"] | None = None
    model: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    supports_tools: bool | None = None
    supports_tool_choice: bool | None = None
    strict_tools: bool | None = None
    system_role: Literal["system", "user"] | None = None
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] | None = None
    max_tokens: int | None = Field(default=None, gt=0, le=200_000)
    temperature: float | None = Field(default=None, ge=0, le=2)
    timeout_s: float | None = Field(default=None, gt=0, le=600)
    effort: str | None = None
    extra_headers: dict[str, str] | None = None
    api_key: str | None = None
    clear_api_key: bool = False

    def patch_fields(self) -> dict[str, Any]:
        """去掉密钥字段后的可写字段（交给 `save_provider`）。

        用 `exclude_unset`：只提交调用方明确给出的字段。这样显式传 `null`
        能清空 `temperature`，而没提到的字段保持原值。
        """
        return self.model_dump(
            exclude={"api_key", "clear_api_key"}, exclude_unset=True
        )


class ProbeRequest(BaseModel):
    """连通性探测。`draft` 允许「先测再存」，不落盘。"""

    draft: ProviderEditRequest | None = None


class DefaultProviderRequest(BaseModel):
    name: str = Field(min_length=1)


class RenameSessionRequest(BaseModel):
    """历史会话改名。只用会话 id 与标题，不允许改消息内容或模型上下文。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)


class ScheduleApproveRequest(BaseModel):
    """人工批准定时任务。调用者身份只用于审计；权限由 HTTP 鉴权中间件负责。"""

    approved_by: str = Field(default="web", min_length=1, max_length=80)


class SqlRequest(BaseModel):
    """SQL 控制台请求。

    `confirm_write=false` 时，写语句只做分类、不执行；页面确认后带
    `confirm_write=true` 重试。读语句（SELECT/EXPLAIN/只读 PRAGMA）直接执行。
    """

    model_config = ConfigDict(extra="forbid")

    sql: str = Field(min_length=1, max_length=20_000)
    confirm_write: bool = False


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #


def _receipt(receipt: Any) -> dict[str, Any]:
    decision = receipt.decision
    return {
        "command_id": receipt.command_id,
        "status": receipt.status.value,
        "device": receipt.device_id,
        "point": receipt.point,
        # NaN/Inf 不是合法 JSON；用 null + quality/detail 说明不可信。
        "requested": finite_or_none(receipt.requested),
        "prev": finite_or_none(receipt.prev),
        "final": finite_or_none(receipt.final),
        "verified": receipt.verified,
        "detail": receipt.detail,
        "warning": receipt.warning,
        "audit_ok": receipt.audit_ok,
        "decision": (
            {
                "verdict": decision.verdict.value,
                "rule_id": decision.rule_id,
                "reason": decision.reason,
            }
            if decision is not None
            else None
        ),
    }


def _pending(item: PendingConfirmation) -> dict[str, Any]:
    return {
        "token": item.token,
        "device": item.command.device_id,
        "point": item.command.point,
        "requested": item.command.value,
        "rule_id": item.rule_id,
        "reason": item.reason,
    }


def _reading(data: Any) -> dict[str, Any] | None:
    if data is None:
        return None
    return {
        "value": finite_or_none(data.value),
        "unit": data.unit,
        "quality": data.quality.value,
        "read_at": data.read_at.isoformat(),
        "seconds_ago": round((utcnow() - data.read_at).total_seconds(), 1),
    }


def _reading_event(
    reading: PointReading, previous: PointReading | None = None
) -> dict[str, Any]:
    """SSE 的一条状态事件。`seconds_ago` 在服务端算，避免客户端时钟偏差。"""
    payload: dict[str, Any] = {
        "device_id": reading.device_id,
        "point": reading.point,
        "value": finite_or_none(reading.value),
        "unit": reading.unit,
        "quality": reading.quality.value,
        "read_at": reading.read_at.isoformat(),
        "seconds_ago": round(
            max((utcnow() - reading.read_at).total_seconds(), 0.0), 1
        ),
    }
    if previous is not None:
        payload["previous"] = {
            "value": finite_or_none(previous.value),
            "quality": previous.quality.value,
        }
    return payload


def _sse_frame(event: str, data: dict[str, Any]) -> str:
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {body}\n\n"


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #


def create_app(
    runtime: Runtime,
    llm_config: LLMConfig,
    *,
    bind: str | None = None,
) -> FastAPI:
    """构造 ASGI 应用。

    `bind` 是**实际**监听地址（CLI 的 `--host` 可能覆盖 `runtime.yaml` 的 `server.bind`）。
    鉴权与启动检查都以它为准——否则 `--host 0.0.0.0` 会在配置仍写 `127.0.0.1` 时
    把服务暴露到局域网却完全不鉴权。
    """
    effective_bind = bind or runtime.settings.server.bind
    #: 每个应用实例一个广播器；监听器在 lifespan 结束时移除。
    broadcaster = ShadowBroadcaster(runtime.shadow)

    async def _sample_history() -> None:
        """后台用电采样。历史写入失败只记日志，不拖垮 Web 服务。"""
        store = runtime.history
        if store is None:  # pragma: no cover - 调用方已判定
            return
        while True:
            try:
                await asyncio.to_thread(
                    store.telemetry.record, runtime.shadow, runtime.registry
                )
            except Exception as exc:  # noqa: BLE001 - 历史不是控制路径
                logger.warning("用电采样失败：%s", exc)
            await asyncio.sleep(store.telemetry.interval_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        server = runtime.settings.server
        if not _is_loopback(effective_bind) and not os.environ.get(server.token_env):
            raise RuntimeError(
                f"bind={effective_bind} 不是本机地址，"
                f"必须设置环境变量 {server.token_env}"
            )

        # 早期版本把明文 key 写在 llm.local.yaml；凭据库可用后迁走它。
        try:
            moved = migrate_plaintext_keys(runtime.config_dir)
        except SecretStoreError as exc:  # 迁移失败不拦启动，但要说出来
            logger.warning("明文密钥迁移到系统凭据库失败：%s", exc)
            moved = []
        if moved:
            logger.warning(
                "已把 %s 的明文密钥迁入系统凭据库，并删除 llm.local.yaml 中的明文",
                "、".join(moved),
            )
            app.state.llm_config = load_llm_config(runtime.config_dir)

        await runtime.start()
        history_task: asyncio.Task[None] | None = None
        if runtime.history is not None:
            history_task = asyncio.create_task(
                _sample_history(), name="switchboard-history-sampler"
            )
        scheduler_runner: SchedulerRunner | None = None
        if runtime.scheduler_store is not None:
            runtime.scheduler_store.recover_interrupted_runs(now=utcnow())
            scheduler_runner = SchedulerRunner(
                store=runtime.scheduler_store,
                gateway=runtime.gateway,
                shadow=runtime.shadow,
                registry=runtime.registry,
                resolver=runtime.resolver,
                skills=runtime.skills,
                audit=runtime.audit,
                settings=runtime.settings.scheduler,
                scenes=runtime.scenes,
                weather=runtime.weather,
            )
            await scheduler_runner.start()
        app.state.scheduler_runner = scheduler_runner
        try:
            yield
        finally:
            if scheduler_runner is not None:
                await scheduler_runner.stop()
            if history_task is not None:
                history_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await history_task
            broadcaster.close()
            for state in list(app.state.sessions.values()):
                await state.session.aclose()
            app.state.sessions.clear()
            await runtime.stop()

    app = FastAPI(title="switchboard", lifespan=lifespan)
    app.state.runtime = runtime
    app.state.llm_config = llm_config
    app.state.bind = effective_bind
    app.state.sessions = {}
    #: 全局并发上限；同一会话另有会话级锁。
    app.state.chat_semaphore = asyncio.Semaphore(MAX_CONCURRENT_CHATS)

    loopback = _is_loopback(effective_bind)
    #: 只监听本机时，只接受这些 Host——挡住 DNS rebinding（攻击者域名解析到
    #: 127.0.0.1 后，浏览器仍会把攻击者域名放进 Host 头）。非回环监听靠 token。
    allowed_hosts = {"127.0.0.1", "localhost", "::1", "testserver"}
    if not loopback:
        allowed_hosts.add(effective_bind.lower())
        if effective_bind.startswith("[") and effective_bind.endswith("]"):
            allowed_hosts.add(effective_bind[1:-1].lower())

    def _hostname(host: str) -> str:
        host = host.strip().lower()
        if host.startswith("["):
            end = host.find("]")
            return host[1:end] if end != -1 else host
        return host.rsplit(":", 1)[0] if ":" in host else host

    def _origin_allowed(origin: str) -> bool:
        parts = urlsplit(origin)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return False
        if not loopback:
            return True  # 非回环监听由 token 兜底，Origin 不构成额外权限
        return parts.hostname.lower() in {"127.0.0.1", "localhost", "::1"}

    _STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}

    # -- 鉴权与请求来源 ---------------------------------------------------- #

    @app.middleware("http")
    async def _auth(request: Request, call_next: Any) -> Response:
        server = runtime.settings.server
        if request.url.path.startswith("/api"):
            expected = os.environ.get(server.token_env, "")
            if expected:
                # 配了 token 就**始终**校验，不因绑定地址是回环而跳过：
                # 本机上其它进程/网页同样不该拿到未授权接口。
                received = request.headers.get("authorization", "")
                if not hmac.compare_digest(
                    received.encode("utf-8"), f"Bearer {expected}".encode()
                ):
                    return JSONResponse({"detail": "未授权"}, status_code=401)
            elif not loopback:
                return JSONResponse({"detail": "服务未配置 token"}, status_code=503)

            # Host / Origin / Sec-Fetch-Site：状态变更接口拒绝跨站来源。
            if loopback and _hostname(request.headers.get("host", "")) not in allowed_hosts:
                return JSONResponse({"detail": "不接受的 Host"}, status_code=400)
            if request.method in _STATE_CHANGING:
                origin = request.headers.get("origin")
                if origin is not None and not _origin_allowed(origin):
                    return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
                if request.headers.get("sec-fetch-site") == "cross-site":
                    return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
        response: Response = await call_next(request)
        return response

    # -- 会话 -------------------------------------------------------------- #

    async def _evict_sessions() -> None:
        """超出上限时淘汰最旧的空闲会话，并关闭其模型客户端（避免连接泄漏）。

        正在处理对话的会话不淘汰：关闭正在使用的 LLM 客户端会让该请求失败。
        """
        while len(app.state.sessions) > MAX_SESSIONS:
            victim_id = next(
                (
                    session_id
                    for session_id, state in app.state.sessions.items()
                    if not state.lock.locked()
                ),
                None,
            )
            if victim_id is None:
                return
            oldest = app.state.sessions.pop(victim_id)
            await oldest.session.aclose()

    async def _drop_sessions(reason: str) -> None:
        """配置变更后丢弃全部会话。

        每个会话的模型客户端是构造时固化的快照（key、base_url、能力开关都在里面）。
        不丢弃的话，界面上刚保存的新 key 对已开的会话无效，用户看到的现象是「保存没生效」。
        「会话中途不换厂商」本来就要求配置变化后新开会话，这里就是那条规则的执行点。
        """
        dropped = len(app.state.sessions)
        if not dropped:
            return
        for state in list(app.state.sessions.values()):
            await state.session.aclose()
        app.state.sessions.clear()
        logger.info("配置变更（%s）：已丢弃 %d 个会话，下一条消息按新配置新开", reason, dropped)

    def build_session(
        config: LLMConfig,
        name: str,
        model: str | None,
        *,
        session_id: str | None = None,
        messages: list[dict[str, Any]] | None = None,
    ) -> SessionState:
        """按当前配置构造会话。历史恢复走的也是这条路，保证依赖一致。"""
        spec = config.provider(name)
        chosen = model or spec.model
        llm = build_llm(config, provider=name, model=model)
        session = AgentSession(
            llm=llm,
            skills=runtime.skills,
            registry=runtime.registry,
            resolver=runtime.resolver,
            gateway=runtime.gateway,
            shadow=runtime.shadow,
            scenes=runtime.scenes,
            history=runtime.history.catalog if runtime.history is not None else None,
            weather=runtime.weather,
            schedules=runtime.scheduler_store,
            schedule_timezone=runtime.settings.scheduler.timezone,
            session_id=session_id,
            messages=messages,
        )
        return SessionState(session=session, provider=name, model=chosen)

    async def new_session(provider: str | None, model: str | None) -> SessionState:
        # 每次都读 app.state：设置界面保存后会把新配置挂在这里，热生效。
        # 已存在的会话不重建（会话中途不换厂商），只影响之后新开的会话。
        config: LLMConfig = app.state.llm_config
        name = config.resolve_name(provider)
        state = build_session(config, name, model)
        app.state.sessions[state.session.session_id] = state
        await _evict_sessions()
        return state

    async def restore_session(body: ChatRequest) -> SessionState | None:
        """从历史存档恢复一个会话（上下文与 session_id 都接上）。

        记录的 provider 可能已被删除；此时退回到默认 provider，模型沿用记录值。
        存档不存在时返回 `None`，调用方按新会话处理。
        """
        store = runtime.history
        if store is None or not body.session_id:
            return None
        record = await asyncio.to_thread(store.chats.load, body.session_id)
        if record is None:
            return None
        config: LLMConfig = app.state.llm_config
        name = body.provider or record.provider or config.default
        if name not in config.providers:
            name = config.default
        if not name:
            raise SettingsError("没有配置任何模型 provider，无法恢复历史会话")
        recorded_model = record.model if name == record.provider else None
        # 存档可能被手工改坏；只接受对象元素，避免把非法结构塞给 provider。
        transcript = [item for item in record.transcript if isinstance(item, dict)]
        state = build_session(
            config,
            name,
            body.model or recorded_model,
            session_id=record.session_id,
            messages=transcript,
        )
        app.state.sessions[state.session.session_id] = state
        await _evict_sessions()
        return state

    async def session_for(body: ChatRequest) -> tuple[SessionState, bool]:
        current = app.state.sessions.get(body.session_id) if body.session_id else None
        switched = current is not None and (
            (body.provider is not None and body.provider != current.provider)
            or (body.model is not None and body.model != current.model)
        )
        if current is None:
            # 重启后前端带着上次的 session_id 回来：从历史恢复上下文，而不是新开。
            restored = await restore_session(body)
            if restored is not None:
                return restored, False
            return await new_session(body.provider, body.model), False
        if switched:
            app.state.sessions.pop(current.session.session_id, None)
            await current.session.aclose()
            return await new_session(body.provider, body.model), True
        return current, False

    async def record_chat(
        state_obj: SessionState,
        user_text: str,
        reply_text: str,
        *,
        role: Literal["assistant", "error"] = "assistant",
        reset_transcript: bool = False,
    ) -> None:
        """把一轮对话写进历史。失败只记日志，不影响已经返回的答复。"""
        store = runtime.history
        if store is None:
            return
        try:
            await asyncio.to_thread(
                store.chats.append_turn,
                state_obj.session.session_id,
                user_text=user_text,
                reply_text=reply_text,
                role=role,
                provider=state_obj.provider,
                model=state_obj.model,
                transcript=list(state_obj.session.messages),
                reset_transcript=reset_transcript,
            )
        except Exception as exc:  # noqa: BLE001 - 历史不是控制路径
            logger.warning("对话记录写入失败：%s", exc)

    # -- 基础 -------------------------------------------------------------- #

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "sessions": len(app.state.sessions),
            "audit_degraded": runtime.audit.degraded,
            "halted": runtime.gateway.halted,
            "policy": runtime.policy_summary(),
            "history": runtime.history is not None,
        }

    @app.get("/api/devices")
    async def devices() -> dict[str, Any]:
        """只读点表：设备模型 + 每个点的原始定义。

        这里只读档案（装载期已校验），不读总线、不写任何点；页面与现场核对
        用的是同一份声明，避免"页面显示的范围"和"策略实际使用的范围"不一致。
        """
        items = []
        for device in runtime.registry.all():
            profile = device.profile
            items.append(
                {
                    "id": device.id,
                    "name": profile.name,
                    "transport": profile.transport.describe(),
                    "word_order": profile.word_order.value,
                    "exclusive_write": profile.exclusive_write,
                    "connected": device.connected,
                    "mock": isinstance(device.transport, MockTransport),
                    "points": [
                        {
                            "name": spec.name,
                            "label": spec.label or spec.name,
                            "kind": spec.kind.value,
                            "address": spec.address,
                            "dtype": spec.dtype.value,
                            "register_count": spec.register_count,
                            "scale": spec.scale,
                            "offset": spec.offset,
                            "unit": spec.unit,
                            "writable": spec.effective_writable,
                            "min": spec.min_value,
                            "max": spec.max_value,
                            "stale_after_s": spec.stale_after.total_seconds(),
                            "min_interval_s": spec.min_interval.total_seconds(),
                            "emergency_stop": spec.emergency_stop,
                            "emergency_value": spec.emergency_value,
                        }
                        for spec in profile.points.values()
                    ],
                }
            )
        return {"devices": items}

    @app.get("/api/models")
    async def models() -> dict[str, Any]:
        config: LLMConfig = app.state.llm_config
        items = []
        for name, spec in config.providers.items():
            items.append(
                {
                    "name": name,
                    "kind": spec.kind,
                    "model": spec.model,
                    "base_url": spec.base_url,
                    "key_env": spec.api_key_env,
                    # 密钥只看环境变量 / 凭据库 / 本地覆盖层有没有值，不回显明文
                    "key_set": key_source(config, name) != "none",
                }
            )
        return {"default": config.default, "providers": items}

    # -- 设置：模型厂商 ---------------------------------------------------- #
    # 边界：GET 只回「是否已设置」与来源，永不返回 key 明文；写入走
    # settings.save_provider/_commit_local（写前校验 → 原子写 → 回读校验）。

    def _provider_view(config: LLMConfig, name: str, origin: str) -> dict[str, Any]:
        spec = config.providers[name]
        source = key_source(config, name)
        return {
            "name": name,
            "kind": spec.kind,
            "model": spec.model,
            "base_url": spec.base_url,
            "api_key_env": spec.api_key_env,
            "key_set": source != "none",
            "key_source": source,
            "supports_tools": spec.supports_tools,
            "supports_tool_choice": spec.supports_tool_choice,
            "strict_tools": spec.strict_tools,
            "system_role": spec.system_role,
            "max_tokens_field": spec.max_tokens_field,
            "max_tokens": spec.max_tokens,
            "temperature": spec.temperature,
            "timeout_s": spec.timeout_s,
            "effort": spec.effort,
            "extra_headers": spec.extra_headers,
            "origin": origin,
            # 只有纯本地覆盖的才能从界面删除；基线项删了会“复活”
            "removable": origin == "local",
            "is_default": config.default == name,
        }

    @app.get("/api/settings/providers")
    async def settings_providers() -> dict[str, Any]:
        config: LLMConfig = app.state.llm_config
        origins = list_provider_origins(runtime.config_dir)
        return {
            "default": config.default,
            "local_file": str(local_settings_path(runtime.config_dir)),
            "providers": [
                _provider_view(config, name, origins.get(name, "base"))
                for name in config.providers
            ],
        }

    @app.put("/api/settings/providers/{name}")
    async def settings_update_provider(
        name: str, body: ProviderEditRequest
    ) -> dict[str, Any]:
        """保存一个 provider 的覆盖项；`name` 不存在时按其字段新建（需 model）。"""
        config: LLMConfig = app.state.llm_config
        if name not in config.providers and not body.model:
            raise HTTPException(status_code=400, detail="新增 provider 必须提供 model")
        api_key: str | None = None
        if body.clear_api_key:
            api_key = ""
        elif body.api_key is not None:
            api_key = body.api_key
        try:
            updated = save_provider(
                runtime.config_dir, name, body.patch_fields(), api_key=api_key
            )
        except (SettingsError, SecretStoreError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.llm_config = updated
        await _drop_sessions(f"provider:{name}")
        origins = list_provider_origins(runtime.config_dir)
        return {
            "ok": True,
            "provider": _provider_view(updated, name, origins.get(name, "local")),
            "default": updated.default,
        }

    @app.delete("/api/settings/providers/{name}")
    async def settings_delete_provider(name: str) -> dict[str, Any]:
        try:
            updated = delete_provider(runtime.config_dir, name)
        except (SettingsError, SecretStoreError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.llm_config = updated
        await _drop_sessions(f"delete:{name}")
        return {"ok": True, "default": updated.default}

    @app.put("/api/settings/default")
    async def settings_default(body: DefaultProviderRequest) -> dict[str, Any]:
        try:
            updated = save_default(runtime.config_dir, body.name)
        except (SettingsError, SecretStoreError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.llm_config = updated
        await _drop_sessions(f"default:{body.name}")
        return {"ok": True, "default": updated.default}

    @app.post("/api/settings/providers/{name}/probe")
    async def settings_probe(name: str, body: ProbeRequest) -> dict[str, Any]:
        """发一次最小请求，验证 base_url、密钥与「支持 tools」这类能力声明。

        探测失败是预期结果，不是接口故障：返回 200 + `ok:false`，
        错误文本来自适配器（只带状态码与响应片段），不含 key。
        """
        config: LLMConfig = app.state.llm_config
        if name not in config.providers:
            raise HTTPException(status_code=404, detail=f"没有 provider {name!r}")
        spec = config.providers[name]
        api_key = resolve_api_key(config, name)
        merged = spec.model_dump()

        draft = body.draft
        if draft is not None:
            merged.update(draft.patch_fields())
            if draft.clear_api_key:
                api_key = None
            elif draft.api_key is not None:
                api_key = draft.api_key.strip() or None
        try:
            probe_spec = ProviderConfig.model_validate(merged)
        except Exception as exc:  # noqa: BLE001 - 草稿不合法直接回给界面
            return {"ok": False, "error": f"草稿不合法: {exc}", "latency_ms": 0}

        try:
            llm = build_one(probe_spec, api_key=api_key)
        except (LLMError, RuntimeError) as exc:
            return {
                "ok": False,
                "kind": probe_spec.kind,
                "model": probe_spec.model,
                "latency_ms": 0,
                "reply": "",
                "tools_sent": False,
                "tool_calls": 0,
                "error": str(exc),
            }

        # 带一个空工具去探：能正常返回就说明该端点接受 tools 参数，
        # 这比「能对话」更接近 agent 真正要用的能力。
        tools: list[dict[str, Any]] = []
        if probe_spec.kind == "openai_compat" and probe_spec.supports_tools:
            tools = [
                {
                    "name": "ping",
                    "description": "连通性探测用的空工具，不需要调用",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ]

        started = time.perf_counter()
        try:
            turn = await asyncio.wait_for(
                llm.complete(
                    system="你只需回一个词：pong",
                    messages=[{"role": "user", "content": "ping"}],
                    tools=tools,
                ),
                timeout=min(probe_spec.timeout_s, 45.0),
            )
        except (LLMError, TimeoutError, RuntimeError) as exc:
            return {
                "ok": False,
                "kind": probe_spec.kind,
                "model": probe_spec.model,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "reply": "",
                "tools_sent": bool(tools),
                "tool_calls": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }
        finally:
            close = getattr(llm, "aclose", None)
            if close is not None:
                await close()

        return {
            "ok": True,
            "kind": probe_spec.kind,
            "model": probe_spec.model,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "reply": turn.text[:200],
            "tools_sent": bool(tools),
            "tool_calls": len(turn.tool_calls),
            "error": None,
        }

    @app.get("/api/scenes")
    async def scenes() -> dict[str, Any]:
        return {
            name: {
                "label": scene.label or name,
                "description": scene.description,
                "steps": [
                    {
                        "signal": step.signal,
                        "state": step.state,
                        "percent": step.percent,
                    }
                    for step in scene.steps
                ],
            }
            for name, scene in runtime.scenes.scenes.items()
        }

    @app.post("/api/scenes/{name}")
    async def run_scene(name: str) -> dict[str, Any]:
        """页面上的场景按钮：确定性执行，不经过模型。

        仍然走 Skill → gateway，因此策略、回读、审计与模型发起时完全一致。
        """
        skill = runtime.skills.get("set_scene")
        ctx = SkillContext(
            gateway=runtime.gateway,
            shadow=runtime.shadow,
            registry=runtime.registry,
            resolver=runtime.resolver,
            scenes=runtime.scenes,
            session_id="web-scene",
        )
        result = await skill.run(SetSceneArgs(scene=name), ctx)
        return {
            "ok": result.ok,
            "summary": result.summary,
            "receipts": [_receipt(receipt) for receipt in result.receipts],
        }

    # -- 状态 -------------------------------------------------------------- #

    @app.get("/api/state")
    async def state() -> dict[str, Any]:
        devices = []
        for device in runtime.registry.all():
            points = []
            for spec in device.profile.points.values():
                reading = runtime.shadow.aged(device.id, spec.name, spec.stale_after)
                reading_data = _reading(reading) or {
                    "value": None,
                    "unit": spec.unit,
                    "quality": "unknown",
                    "read_at": None,
                    "seconds_ago": None,
                }
                points.append(
                    {
                        "name": spec.name,
                        "label": spec.label or spec.name,
                        "kind": spec.kind.value,
                        "writable": spec.effective_writable,
                        "unit": spec.unit,
                        **reading_data,
                    }
                )
            devices.append(
                {
                    "id": device.id,
                    "name": device.profile.name,
                    "transport": device.profile.transport.describe(),
                    "mock": isinstance(device.transport, MockTransport),
                    "connected": device.connected,
                    "points": points,
                }
            )
        poller = runtime.poller
        return {
            "devices": devices,
            "halted": runtime.gateway.halted,
            "audit_degraded": runtime.audit.degraded,
            "audit_error": runtime.audit.last_error,
            "poller": (
                {
                    "running": poller.running,
                    "ticks": poller.ticks,
                    "interval_s": poller.interval_s,
                }
                if poller is not None
                else None
            ),
        }

    @app.get("/api/events")
    async def events(request: Request) -> StreamingResponse:
        """影子状态变更的 SSE 流（只读）。

        帧格式：
        - `event: hello`：连接建立；
        - `event: snapshot`：连接时的全量读数（`readings` 数组）；
        - `event: state`：单个点的值/质量变化；
        - `: ping`：心跳（15s 无事件时），客户端可忽略。

        鉴权与其它 `/api/*` 一致：浏览器用 `fetch` 带 Bearer 读流，
        不用 `EventSource`（它无法设置 Authorization 头）。
        慢客户端只丢最旧事件，不阻塞读写链路。
        """

        async def frames() -> AsyncIterator[str]:
            # 先订阅、再取快照：这两步之间没有 await，事件循环插不进来。
            # 反过来（先快照再订阅）会漏掉两步之间发生的变更。
            changes = broadcaster.stream()
            snapshot = runtime.shadow.snapshot(runtime.gateway.staleness)
            yield _sse_frame("hello", {"ok": True})
            yield _sse_frame(
                "snapshot",
                {"readings": [_reading_event(item) for item in snapshot.values()]},
            )
            async for change in changes:
                if await request.is_disconnected():
                    break
                if change is None:
                    yield ": ping\n\n"
                else:
                    yield _sse_frame(
                        "state", _reading_event(change.current, change.previous)
                    )

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # -- 策略热更新 -------------------------------------------------------- #

    @app.post("/api/policy/reload")
    async def reload_policy() -> dict[str, Any]:
        """重读 `policy.yaml`，返回生效后的摘要。

        契约：解析失败或引用不存在的设备/点 → 400，且**旧策略保持不变**；
        成功时不重连设备、不动影子状态、不重置确认密钥。
        """
        try:
            await runtime.reload_policy_async(actor="web:policy-reload")
        except (PolicyConfigError, ProfileError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            **runtime.policy_summary(),
            "audit_degraded": runtime.audit.degraded,
        }

    # -- 定时任务 ---------------------------------------------------------- #

    @app.get("/api/schedules")
    async def schedules() -> dict[str, Any]:
        store = runtime.scheduler_store
        if store is None:
            return {
                "enabled": False,
                "running": False,
                "timezone": runtime.settings.scheduler.timezone,
                "tasks": [],
                "recent_runs": [],
            }
        runner: SchedulerRunner | None = getattr(app.state, "scheduler_runner", None)
        return {
            "enabled": True,
            "running": runner is not None,
            "timezone": store.timezone,
            "approval_ttl_days": store.approval_ttl_days,
            "tasks": [
                ScheduleView.from_task(task).model_dump(mode="json")
                for task in store.list_tasks()
            ],
            "recent_runs": [
                run.model_dump(mode="json") for run in store.list_runs(limit=30)
            ],
        }

    @app.get("/api/schedules/{task_id}/runs")
    async def schedule_runs(task_id: str, limit: int = 50) -> dict[str, Any]:
        store = runtime.scheduler_store
        if store is None:
            raise HTTPException(status_code=404, detail="定时任务未启用")
        if store.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="没有这个定时任务")
        return {
            "task_id": task_id,
            "runs": [run.model_dump(mode="json") for run in store.list_runs(task_id, limit=limit)],
        }

    @app.post("/api/schedules/{task_id}/approve")
    async def approve_schedule(
        task_id: str, body: ScheduleApproveRequest | None = None
    ) -> dict[str, Any]:
        """人工批准任务：冻结当前确认策略指纹与急停代次，之后才允许无人值守执行。"""
        store = runtime.scheduler_store
        if store is None:
            raise HTTPException(status_code=404, detail="定时任务未启用")
        requester = body or ScheduleApproveRequest()
        if runtime.gateway.halted:
            raise HTTPException(status_code=409, detail="急停闩锁生效中，不能批准定时任务")
        now = utcnow()
        try:
            task = store.approve_task(
                task_id,
                approved_by=requester.approved_by,
                policy_confirm_hash=runtime.policy.confirm_policy_fingerprint(),
                approval_expires_at=now + timedelta(days=store.approval_ttl_days),
                now=now,
            )
        except ScheduleError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        expires_text = (
            task.approval_expires_at.isoformat() if task.approval_expires_at else None
        )
        runtime.audit.record_event(
            "schedule_approved",
            actor=f"web:{requester.approved_by}",
            detail=f"批准定时任务「{task.name}」",
            data={"task_id": task.id, "approval_expires_at": expires_text},
        )
        return {"task": ScheduleView.from_task(task).model_dump(mode="json")}

    @app.delete("/api/schedules/{task_id}")
    async def cancel_schedule(task_id: str) -> dict[str, Any]:
        store = runtime.scheduler_store
        if store is None:
            raise HTTPException(status_code=404, detail="定时任务未启用")
        task = store.cancel_task(task_id, actor="web", now=utcnow())
        if task is None:
            raise HTTPException(status_code=404, detail="没有这个定时任务")
        runtime.audit.record_event(
            "schedule_cancelled",
            actor="web",
            detail=f"取消定时任务「{task.name}」",
            data={"task_id": task.id},
        )
        return {"task": ScheduleView.from_task(task).model_dump(mode="json")}

    # -- 对话 -------------------------------------------------------------- #

    @app.post("/api/chat")
    async def chat(body: ChatRequest) -> dict[str, Any]:
        try:
            state_obj, reset = await session_for(body)
        except SettingsError as exc:
            # 缺 key / 未知 provider 是配置问题，不是服务器故障。
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LLMError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except (RuntimeError, ImportError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if body.reset:
            state_obj.session.reset()
            reset = True

        async with app.state.chat_semaphore, state_obj.lock:
            try:
                reply = await state_obj.session.send(body.message)
            except LLMError as exc:
                await record_chat(
                    state_obj,
                    body.message,
                    str(exc),
                    role="error",
                    reset_transcript=reset,
                )
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - 返回给界面而不是崩服务
                await record_chat(
                    state_obj,
                    body.message,
                    f"{type(exc).__name__}: {exc}",
                    role="error",
                    reset_transcript=reset,
                )
                raise HTTPException(
                    status_code=500, detail=f"{type(exc).__name__}: {exc}"
                ) from exc

            await record_chat(
                state_obj, body.message, reply, reset_transcript=reset
            )
            pending = state_obj.session.pending_confirmations
            for item in pending:
                state_obj.pending[item.token] = item
            return {
                "session_id": state_obj.session.session_id,
                "provider": state_obj.provider,
                "model": state_obj.model,
                "reset": reset,
                "reply": reply,
                "pending": [_pending(item) for item in pending],
                "audit_degraded": runtime.audit.degraded,
            }

    @app.post("/api/confirm")
    async def confirm(body: ConfirmRequest) -> dict[str, Any]:
        for state_obj in app.state.sessions.values():
            item = state_obj.pending.pop(body.token, None)
            if item is None:
                continue
            receipt = await runtime.gateway.confirm(item.command, body.token)
            return {"receipt": _receipt(receipt)}
        raise HTTPException(status_code=404, detail="没有这个待确认操作（可能已过期）")

    # -- 急停与复位 -------------------------------------------------------- #

    @app.post("/api/estop")
    async def estop() -> dict[str, Any]:
        runtime.pause_refresh()
        try:
            receipts = await runtime.gateway.emergency_stop(actor="web:estop")
        finally:
            runtime.resume_refresh()
        # 急停作废所有会话里待确认的操作：确认弹窗还开着时点急停，
        # 之后点"确认执行"不该把负载重新合闸。
        for state_obj in app.state.sessions.values():
            state_obj.pending.clear()
            state_obj.session.clear_pending()
        # 无人值守授权一并作废并推进共享急停代次：解除急停后必须人工重新批准，
        # 不能自动续跑写设备；跨进程 CLI 重新批准时读取的是同一代次。
        if runtime.scheduler_store is not None:
            runtime.scheduler_store.register_estop(
                actor="web:estop", reason="急停触发，任务授权已失效"
            )
        return {
            "count": len(receipts),
            "receipts": [_receipt(receipt) for receipt in receipts],
            "halted": runtime.gateway.halted,
        }

    @app.post("/api/resume")
    async def resume() -> dict[str, Any]:
        """复位急停闩锁。调用前操作员必须确认现场安全。"""
        runtime.reset_estop()
        return {"halted": runtime.gateway.halted}

    # -- 审计 -------------------------------------------------------------- #

    @app.get("/api/audit")
    async def audit(limit: int = 50) -> dict[str, Any]:
        limit = max(1, min(limit, 500))
        return {
            "degraded": runtime.audit.degraded,
            "error": runtime.audit.last_error,
            "records": [
                record.model_dump(mode="json") for record in runtime.audit.recent(limit)
            ],
        }

    # -- 使用历史 ---------------------------------------------------------- #
    # 只读接口。对话记录在 /api/chat 每轮结束后写入；用电采样由后台任务写入。
    # 未启用历史时统一返回 `enabled=false`，页面按空数据处理。

    @app.get("/api/history/sessions")
    async def history_sessions(limit: int = 30) -> dict[str, Any]:
        store = runtime.history
        if store is None:
            return {"enabled": False, "sessions": []}
        limit = max(1, min(limit, 200))
        sessions = await asyncio.to_thread(store.chats.list_sessions, limit)
        return {
            "enabled": True,
            "sessions": [item.model_dump(mode="json") for item in sessions],
        }

    @app.get("/api/history/sessions/{session_id}")
    async def history_session(session_id: str) -> dict[str, Any]:
        """一段对话的展示消息。模型上下文（transcript）永不从这里返回。"""
        store = runtime.history
        record = (
            await asyncio.to_thread(store.chats.load, session_id)
            if store is not None
            else None
        )
        if record is None:
            raise HTTPException(status_code=404, detail="没有这段对话记录")
        return {
            "session_id": record.session_id,
            "title": record.title,
            "created_at": record.created_at.isoformat(),
            "updated_at": record.updated_at.isoformat(),
            "provider": record.provider,
            "model": record.model,
            "messages": [
                {"role": entry.role, "text": entry.text, "ts": entry.ts.isoformat()}
                for entry in record.messages
            ],
        }

    @app.patch("/api/history/sessions/{session_id}")
    async def history_rename(
        session_id: str, body: RenameSessionRequest
    ) -> dict[str, Any]:
        store = runtime.history
        if store is None:
            raise HTTPException(status_code=404, detail="使用历史未启用")
        try:
            updated = await asyncio.to_thread(
                store.chats.rename, session_id, body.title, actor="web"
            )
        except HistoryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="没有这段对话记录")
        return {"ok": True, "session": updated.model_dump(mode="json")}

    @app.delete("/api/history/sessions/{session_id}")
    async def history_delete(session_id: str) -> dict[str, Any]:
        """删除一段对话记录（不可恢复）。页面负责先让用户确认。"""
        store = runtime.history
        if store is None:
            raise HTTPException(status_code=404, detail="使用历史未启用")
        try:
            deleted = await asyncio.to_thread(
                store.chats.delete, session_id, actor="web"
            )
        except HistoryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="没有这段对话记录")
        # 进程内还挂着这个会话时一并丢弃，避免下一条消息把刚删的记录又写回来。
        live = app.state.sessions.pop(session_id, None)
        if live is not None:
            await live.session.aclose()
        return {"ok": True}

    @app.post("/api/history/sql")
    async def history_sql(body: SqlRequest) -> dict[str, Any]:
        """在历史库上直接执行 SQL（人工控制台，不经过模型）。

        写语句需要显式 `confirm_write=true`；ATTACH/DETACH/LOAD_EXTENSION 等
        会跳出历史库的语句一律拒绝。执行时间与返回行数都有上限。
        """
        store = runtime.history
        if store is None:
            raise HTTPException(status_code=404, detail="使用历史未启用")
        reason = forbidden_reason(body.sql)
        if reason is not None:
            raise HTTPException(status_code=400, detail=reason)
        try:
            kind = classify_sql(body.sql)
        except HistoryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if kind == "write" and not body.confirm_write:
            return {
                "ok": False,
                "requires_confirmation": True,
                "kind": "write",
                "message": "这条 SQL 会修改历史数据库；确认后再提交 confirm_write=true。",
            }
        try:
            result = await asyncio.to_thread(store.db.execute_sql, body.sql)
        except HistoryError as exc:
            return {"ok": False, "error": str(exc)}
        if kind == "write":
            # 人工 SQL 不经过 Skill/HTTP 的改名删除路径，单独留一条修改记录。
            try:
                await asyncio.to_thread(
                    store.log_change,
                    actor="web:sql",
                    action="sql",
                    target="history.db",
                    detail=body.sql,
                )
            except HistoryError as exc:
                logger.warning("SQL 修改事件写入失败：%s", exc)
            # SQL 可能把某段会话删了：进程内还挂着的会话也要跟着丢弃，
            # 否则下一条消息会把它重新写回库里。
            for session_id in list(app.state.sessions):
                still_exists = await asyncio.to_thread(
                    store.chats.exists, session_id
                )
                if not still_exists:
                    state = app.state.sessions.pop(session_id, None)
                    if state is not None:
                        await state.session.aclose()
        return {"ok": True, **result.model_dump(mode="json")}

    @app.get("/api/history/telemetry")
    async def history_telemetry(window_s: int = 120) -> dict[str, Any]:
        """累计用电、峰值与最近一段采样；时间戳是 epoch 毫秒（与前端一致）。"""
        empty: dict[str, Any] = {
            "enabled": False,
            "sample_interval_s": None,
            "energy_kwh": 0.0,
            "peak_kw": None,
            "peak_at": None,
            "voltage_v": None,
            "current_a": None,
            "circuits": {},
            "samples": [],
        }
        store = runtime.history
        if store is None:
            return empty
        telemetry = store.telemetry
        window = max(10, min(window_s, 3600))
        samples = await asyncio.to_thread(telemetry.recent, float(window))
        totals = telemetry.totals
        return {
            "enabled": True,
            "sample_interval_s": telemetry.interval_s,
            "energy_kwh": round(totals.energy_kwh, 6),
            "peak_kw": totals.peak_kw,
            "peak_at": totals.peak_at.isoformat() if totals.peak_at else None,
            "voltage_v": totals.last_voltage_v,
            "current_a": totals.last_current_a,
            "circuits": {
                key: {
                    "energy_kwh": round(item.energy_kwh, 6),
                    "peak_kw": item.peak_kw,
                    "peak_at": item.peak_at.isoformat() if item.peak_at else None,
                    "last_kw": item.last_kw,
                }
                for key, item in totals.circuits.items()
            },
            "samples": [
                {
                    "t": int(sample.t.timestamp() * 1000),
                    "power_kw": sample.power_kw,
                    "voltage_v": sample.voltage_v,
                    "current_a": sample.current_a,
                    "energy_kwh": round(sample.energy_kwh, 6),
                    "circuits": sample.circuits,
                }
                for sample in samples
            ],
        }

    # -- 虚拟设备管理 ------------------------------------------------------ #

    def mock_transport(device_id: str) -> MockTransport:
        try:
            device = runtime.registry.get(device_id)
        except ProfileError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not isinstance(device.transport, MockTransport):
            raise HTTPException(status_code=409, detail="只有 mock 设备支持模拟控制")
        return device.transport

    @app.post("/api/mock/seed")
    async def mock_seed(body: SeedRequest) -> dict[str, Any]:
        transport = mock_transport(body.device)
        try:
            device = runtime.registry.get(body.device)
            spec = device.spec(body.point)
            words = spec.encode(body.value, word_order=device.profile.word_order)
        except (ProfileError, SignalError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        transport.seed_words(spec.kind, spec.address, words)
        reading = await runtime.gateway.read(body.device, body.point)
        return {"reading": _reading(reading)}

    @app.post("/api/mock/fault")
    async def mock_fault(body: FaultRequest) -> dict[str, Any]:
        transport = mock_transport(body.device)
        if body.mode == "offline":
            transport.offline = body.enabled
        elif body.mode == "fail_next_write":
            transport.fail_next_write = body.enabled
        else:
            transport.exception_code = body.code if body.enabled else None
        return {
            "offline": transport.offline,
            "fail_next_write": transport.fail_next_write,
            "exception_code": transport.exception_code,
        }

    @app.get("/api/mock/{device_id}")
    async def mock_state(device_id: str) -> dict[str, Any]:
        transport = mock_transport(device_id)
        return {
            "offline": transport.offline,
            "fail_next_write": transport.fail_next_write,
            "exception_code": transport.exception_code,
            "writes": len(transport.write_log),
        }

    # -- 静态页面 ---------------------------------------------------------- #

    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

        @app.get("/")
        async def index() -> FileResponse:
            return FileResponse(WEB_DIR / "index.html")

        @app.get("/favicon.ico")
        async def favicon() -> Response:
            return Response(status_code=204)

    return app


def require_startable(runtime: Runtime, *, host: str | None = None) -> None:
    """启动前的 fail-closed 检查，供 CLI 在拉起 uvicorn 前调用。"""
    server = runtime.settings.server
    effective = host or server.bind
    if not _is_loopback(effective) and not os.environ.get(server.token_env):
        raise SettingsError(
            f"监听地址 {effective} 不是本机；"
            f"必须设置环境变量 {server.token_env} 才能启动"
        )
