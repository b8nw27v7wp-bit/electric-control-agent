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
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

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
    utcnow,
)
from switchboard.settings import LLMConfig
from switchboard.skills.base import SkillContext
from switchboard.skills.builtin.scene import SetSceneArgs
from switchboard.transport.mock import MockTransport

WEB_DIR = Path(__file__).parent / "web"

#: 同时保留的会话上限。超出的按插入顺序淘汰，并关闭其模型客户端。
MAX_SESSIONS = 32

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


# --------------------------------------------------------------------------- #
# 请求体
# --------------------------------------------------------------------------- #


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    session_id: str | None = None
    provider: str | None = None
    model: str | None = None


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
        "requested": receipt.requested,
        "prev": receipt.prev,
        "final": receipt.final,
        "verified": receipt.verified,
        "detail": receipt.detail,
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
        "value": data.value,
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
                f"bind={effective_bind} 不是本机地址，必须设置环境变量 {server.token_env}"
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
    app.state.chat_lock = asyncio.Lock()

    # -- 鉴权 -------------------------------------------------------------- #

    @app.middleware("http")
    async def _auth(request: Request, call_next: Any) -> Response:
        server = runtime.settings.server
        if not _is_loopback(effective_bind) and request.url.path.startswith("/api"):
            expected = os.environ.get(server.token_env, "")
            if not expected:
                return JSONResponse({"detail": "服务未配置 token"}, status_code=503)
            if request.headers.get("authorization") != f"Bearer {expected}":
                return JSONResponse({"detail": "未授权"}, status_code=401)
        response: Response = await call_next(request)
        return response

    # -- 会话 -------------------------------------------------------------- #

    async def _evict_sessions() -> None:
        """超出上限时淘汰最旧的会话，并关闭其模型客户端（避免连接泄漏）。"""
        while len(app.state.sessions) > MAX_SESSIONS:
            oldest_id = next(iter(app.state.sessions))
            oldest = app.state.sessions.pop(oldest_id)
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
        """取或建会话，并把模型构造失败映射成明确的 HTTP 错误码。

        - 400：provider 名未知、kind 非法等配置/参数错误；
        - 502：provider 合法但上游不可用（缺 key、SDK 未安装）。
        不能让这些情况落成 500，否则界面只能显示“服务器错误”，
        现场分不清是配置写错了还是厂商不可用。
        """
        requested = body.provider or llm_config.default
        try:
            current = app.state.sessions.get(body.session_id) if body.session_id else None
            switched = current is not None and (
                (body.provider is not None and body.provider != current.provider)
                or (body.model is not None and body.model != current.model)
            )
            if current is None:
                return await new_session(body.provider, body.model), False
            if switched:
                # 先建新会话，成功后再退役旧的：构造失败（未知 provider、缺 key）
                # 时用户的对话历史必须还在，不能因为一次错误的切换就丢掉。
                new_state = await new_session(body.provider, body.model)
                if app.state.sessions.pop(current.session.session_id, None) is not None:
                    await current.session.aclose()
                return new_state, True
            return current, False
        except SettingsError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"模型配置错误（provider={requested}）：{exc}",
            ) from exc
        except (LLMError, RuntimeError) as exc:
            # RuntimeError：可选 SDK（anthropic）未安装时由适配器抛出，
            # 属于上游能力不可用，不是请求本身写错了。
            raise HTTPException(
                status_code=502,
                detail=f"模型不可用（provider={requested}）：{exc}",
            ) from exc

    # -- 基础 -------------------------------------------------------------- #

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "sessions": len(app.state.sessions),
            "audit_degraded": runtime.audit.degraded,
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
                    "key_set": spec.kind == "echo" or bool(os.environ.get(spec.api_key_env)),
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

    @app.get("/api/devices")
    async def devices() -> dict[str, Any]:
        """只读点表：设备型号、传输层、字序与每个点的地址级配置。

        这是**观测**入口，没有任何写路径。`/api/state` 只回答「现在是多少」，
        这里回答「这个点在哪、按什么解释、边界是什么」，供现场核对地址基准。
        """
        items = []
        for device in runtime.registry.all():
            profile = device.profile
            points = [
                {
                    "name": spec.name,
                    "label": spec.label or spec.name,
                    "kind": spec.kind.value,
                    "dtype": spec.dtype.value,
                    "address": spec.address,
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
            ]
            items.append(
                {
                    "id": device.id,
                    "name": profile.name,
                    "transport": profile.transport.describe(),
                    "transport_kind": profile.transport.kind.value,
                    "word_order": profile.word_order.value,
                    "exclusive_write": profile.exclusive_write,
                    "mock": isinstance(device.transport, MockTransport),
                    "connected": device.connected,
                    "points": points,
                }
            )
        return {"devices": items}

    # -- 对话 -------------------------------------------------------------- #

    @app.post("/api/chat")
    async def chat(body: ChatRequest) -> dict[str, Any]:
        state_obj, reset = await session_for(body)
        async with app.state.chat_lock:
            try:
                reply = await state_obj.session.send(body.message)
            except LLMError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - 返回给界面而不是崩服务
                raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc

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

    # -- 急停 -------------------------------------------------------------- #

    @app.post("/api/estop")
    async def estop() -> dict[str, Any]:
        runtime.pause_refresh()
        try:
            receipts = await runtime.gateway.emergency_stop(actor="web:estop")
        finally:
            runtime.resume_refresh()
        return {
            "count": len(receipts),
            "receipts": [_receipt(receipt) for receipt in receipts],
        }

    # -- 审计 -------------------------------------------------------------- #

    @app.get("/api/audit")
    async def audit(limit: int = 50) -> dict[str, Any]:
        limit = max(1, min(limit, 500))
        return {
            "degraded": runtime.audit.degraded,
            "error": runtime.audit.last_error,
            "records": [record.model_dump(mode="json") for record in runtime.audit.recent(limit)],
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
            f"监听地址 {effective} 不是本机；必须设置环境变量 {server.token_env} 才能启动"
        )
