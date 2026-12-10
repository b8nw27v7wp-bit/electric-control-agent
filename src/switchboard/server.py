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
import hmac
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from switchboard.agent.factory import build_llm
from switchboard.agent.session import AgentSession
from switchboard.config import Runtime
from switchboard.errors import LLMError, ProfileError, SettingsError, SignalError
from switchboard.models import (
    PendingConfirmation,
    PointValue,
    finite_or_none,
    utcnow,
)
from switchboard.settings import LLMConfig
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.scene import SetSceneArgs
from switchboard.transport.mock import MockTransport

WEB_DIR = Path(__file__).parent / "web"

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

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        server = runtime.settings.server
        if not _is_loopback(effective_bind) and not os.environ.get(server.token_env):
            raise RuntimeError(
                f"bind={effective_bind} 不是本机地址，"
                f"必须设置环境变量 {server.token_env}"
            )
        await runtime.start()
        try:
            yield
        finally:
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

    async def new_session(provider: str | None, model: str | None) -> SessionState:
        name = llm_config.resolve_name(provider)
        spec = llm_config.provider(name)
        chosen = model or spec.model
        llm = build_llm(llm_config, provider=name, model=model)
        session = AgentSession(
            llm=llm,
            skills=runtime.skills,
            registry=runtime.registry,
            resolver=runtime.resolver,
            gateway=runtime.gateway,
            shadow=runtime.shadow,
            scenes=runtime.scenes,
        )
        state = SessionState(session=session, provider=name, model=chosen)
        app.state.sessions[session.session_id] = state
        await _evict_sessions()
        return state

    async def session_for(body: ChatRequest) -> tuple[SessionState, bool]:
        current = app.state.sessions.get(body.session_id) if body.session_id else None
        switched = current is not None and (
            (body.provider is not None and body.provider != current.provider)
            or (body.model is not None and body.model != current.model)
        )
        if current is None:
            return await new_session(body.provider, body.model), False
        if switched:
            app.state.sessions.pop(current.session.session_id, None)
            await current.session.aclose()
            return await new_session(body.provider, body.model), True
        return current, False

    # -- 基础 -------------------------------------------------------------- #

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "sessions": len(app.state.sessions),
            "audit_degraded": runtime.audit.degraded,
            "halted": runtime.gateway.halted,
        }

    @app.get("/api/models")
    async def models() -> dict[str, Any]:
        items = []
        for name, spec in llm_config.providers.items():
            items.append(
                {
                    "name": name,
                    "kind": spec.kind,
                    "model": spec.model,
                    "base_url": spec.base_url,
                    # echo 不读 key；不要把它显示成需要 OPENAI_API_KEY（与 CLI models 一致）
                    "key_env": None if spec.kind == "echo" else spec.api_key_env,
                    "key_set": spec.kind == "echo"
                    or bool(os.environ.get(spec.api_key_env)),
                }
            )
        return {"default": llm_config.default, "providers": items}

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
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - 返回给界面而不是崩服务
                raise HTTPException(
                    status_code=500, detail=f"{type(exc).__name__}: {exc}"
                ) from exc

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
