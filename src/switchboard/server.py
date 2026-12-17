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
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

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
    WeatherError,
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
from switchboard.scheduling.planner import plan_weather_auto_task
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

#: 单条对话消息的字符上限。消息会进入模型上下文并写入历史库，不设上限等于
#: 允许一个请求耗尽内存或推高模型费用（DoS / 成本放大）。
MAX_CHAT_MESSAGE_CHARS = 16_000

#: 会话 id 的字符上限：只作为进程内与历史库的键，超出正常长度的直接拒绝。
MAX_SESSION_ID_CHARS = 128

#: provider 名称的字符上限（路径参数，限制反射长度与存储键大小）。
MAX_PROVIDER_NAME_CHARS = 128

#: Anthropic SDK 未配置自定义端点时使用的默认地址。探测沿用已保存密钥时
#: 用它作为「已保存目标」，防止改 kind 把 key 发到另一家厂商。
_ANTHROPIC_DEFAULT_ORIGIN = "https://api.anthropic.com"

#: pydantic 错误文本里的 `input_value=...` 会带出完整输入（含已存密钥 /
#: extra_headers）；回给客户端前整段抹掉。
_PYDANTIC_INPUT_RE = re.compile(r"input_value=.*?, input_type=", re.DOTALL)

#: 所有响应统一附带的加固头。CSP 只允许同源脚本/样式/字体与 data: 图片
#: （Vue 构建产物全部走 /static 外部资源，无内联脚本）。
_SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "content-security-policy": (
        "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
        "object-src 'none'; img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; font-src 'self'; connect-src 'self'"
    ),
}


#: 请求体字节上限。字段级 `max_length` 要等 FastAPI 解析完整个 JSON 之后才生效，
#: 这里在 ASGI 层提前拒绝超大请求体（1 MiB），避免巨大 JSON 在解析阶段占用内存。
MAX_REQUEST_BODY_BYTES = 1_048_576


def _declared_length(scope: Any) -> int:
    """读取 Content-Length；缺失或非法值按 0 处理（交给分块读取兜底）。"""
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name == b"content-length":
            try:
                return int(raw_value)
            except ValueError:
                return 0
    return 0


class _RequestBodyLimitMiddleware:
    """ASGI 层请求体大小限制：Content-Length 快速拒绝 + 组织完整 body 前按字节计数。

    有 body 的方法在调用路由前先读完请求体（最多 `max_bytes + 1` 字节就拒绝），
    因此超限请求不会进入处理器，能稳定返回 413 而不是被 FastAPI 包装成通用的
    400 解析错误。GET/HEAD/OPTIONS 不预读（本服务没有读 body 的读接口；SSE 等
    长连接也不会因为预读被阻塞）；非 HTTP scope 原样放行。413 响应自带
    `_SECURITY_HEADERS`，不依赖外层中间件顺序。
    """

    _NO_BODY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

    def __init__(self, app: Any, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") in self._NO_BODY_METHODS:
            await self.app(scope, receive, send)
            return
        if _declared_length(scope) > self.max_bytes:
            await self._reject(scope, receive, send)
            return

        async def pass_disconnect(msg: Any) -> None:
            async def give_disconnect() -> Any:
                return msg

            await self.app(scope, give_disconnect, send)

        chunks: list[bytes] = []
        total = 0
        message = await receive()
        if message.get("type") != "http.request":  # pragma: no cover - 建连即断开
            await pass_disconnect(message)
            return
        while True:
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self.max_bytes:
                await self._reject(scope, receive, send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
            message = await receive()
            if message.get("type") != "http.request":  # pragma: no cover - 传输中断开
                await pass_disconnect(message)
                return

        body = b"".join(chunks)
        replayed = False

        async def replay_receive() -> Any:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

    @staticmethod
    async def _reject(scope: Any, receive: Any, send: Any) -> None:
        response = JSONResponse(
            {"detail": "请求体过大"}, status_code=413, headers=_SECURITY_HEADERS
        )
        await response(scope, receive, send)


class _ClosingStreamingResponse(StreamingResponse):
    """流出结束或被取消时确定性关闭内容生成器。

    Starlette 的 `StreamingResponse` 在客户端断开时取消发送任务，但不会对
    内容迭代器调用 `aclose()`；异步生成器的 `finally` 会拖到 GC 或事件循环
    关闭才执行，期间 SSE 订阅仍留在广播器里。这里显式关闭，避免死连接堆积。
    """

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()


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
    #: 配置变更时该会话正在处理对话：不立即关闭客户端，等本轮结束后回收。
    retire_after_turn: bool = False
    #: 已取到该会话但尚未完成收尾的请求数（含在信号量上排队的请求）。
    #: 大于 0 时不允许淘汰或即时关闭，避免关闭仍被引用的客户端。
    inflight: int = 0
    #: 会话历史已被用户删除：本轮结束后的 record_chat 不得把记录写回。
    deleted: bool = False
    #: 会话被回收且最后一个在途请求收尾完成时置位，供同 session_id 的新请求等待。
    retired: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


#: 名称可能携带凭据的请求头；设置界面只返回掩码，绝不回显原值。
_SENSITIVE_HEADER_HINTS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "token",
    "secret",
    "key",
    "password",
    "credential",
)
_MASK = "***"


def _is_sensitive_header(name: str) -> bool:
    lowered = name.strip().lower()
    return any(hint in lowered for hint in _SENSITIVE_HEADER_HINTS)


def _mask_headers(headers: dict[str, str]) -> dict[str, str]:
    """返回 extra_headers 的脱敏副本：敏感头的值替换为掩码，其余原样。"""
    return {
        key: (_MASK if _is_sensitive_header(key) else value)
        for key, value in headers.items()
    }


def _merge_extra_headers(
    stored: dict[str, str], incoming: dict[str, str | None]
) -> dict[str, str]:
    """把请求头补丁合并到已生效请求头上（PUT 与探测共用）。

    契约：
    - `incoming` 里未出现的键保留已存值（界面回传的掩码头会被省略）；
    - 值为 `None` 表示删除该键；
    - 值为 `***` 视为掩码占位：保留已存值，绝不把占位符写进配置；
    - 其余字符串覆盖为新区值。
    返回新字典，不修改入参。
    """
    merged = dict(stored)
    for key, value in incoming.items():
        if value is None:
            merged.pop(key, None)
        elif value == _MASK:
            # 掩码占位符不落盘：已存值保持；不存在的键直接忽略。
            continue
        else:
            merged[key] = value
    return merged


def _same_origin(left: str | None, right: str | None) -> bool:
    """比较两个 base_url 的 scheme/host/port 是否同源（缺省端口按协议补全）。

    非法 URL / 端口（`http://x:abc`、`http://[::1` 等）一律返回 False，
    不向上抛 ValueError。
    """
    if not left or not right:
        return False
    try:
        a = urlsplit(left)
        b = urlsplit(right)
        if not a.hostname or not b.hostname:
            return False
        a_port = a.port or (443 if a.scheme == "https" else 80)
        b_port = b.port or (443 if b.scheme == "https" else 80)
        a_host = a.hostname.lower()
        b_host = b.hostname.lower()
    except ValueError:
        return False
    return (
        a.scheme.lower() == b.scheme.lower()
        and a_host == b_host
        and a_port == b_port
    )


def _effective_destination(kind: str | None, base_url: str | None) -> str | None:
    """provider 实际会发请求的目标地址：anthropic 忽略 base_url，走 SDK 默认端点。"""
    if kind == "anthropic":
        return _ANTHROPIC_DEFAULT_ORIGIN
    if kind == "openai_compat":
        return base_url
    return None


def _valid_http_url(value: str | None) -> bool:
    """宽松校验 base_url：必须是带主机名的 http/https URL，端口合法。"""
    if not value or not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(hostname)


def _validation_error_text(exc: BaseException) -> str | None:
    """从异常链里提取 pydantic ValidationError 的 loc+msg（不含 input）。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ValidationError):
            parts: list[str] = []
            for item in current.errors(include_input=False, include_url=False)[:8]:
                loc = ".".join(str(part) for part in item.get("loc", ()))
                msg = str(item.get("msg", "invalid"))
                parts.append(f"{loc}: {msg}" if loc else msg)
            return "; ".join(parts) or "invalid"
        current = current.__cause__ or current.__context__
    return None


def _strip_validation_inputs(text: str) -> str:
    """抹掉 pydantic 错误文本里的 input_value 片段（可能带明文密钥）。"""
    return _PYDANTIC_INPUT_RE.sub("input_value=***, input_type=", text)


# --------------------------------------------------------------------------- #
# 请求体
# --------------------------------------------------------------------------- #


class ChatRequest(BaseModel):
    """对话请求。未知字段直接拒绝（422），避免界面发错字段被静默忽略。"""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=MAX_CHAT_MESSAGE_CHARS)
    session_id: str | None = Field(default=None, max_length=MAX_SESSION_ID_CHARS)
    provider: str | None = Field(default=None, max_length=128)
    model: str | None = Field(default=None, max_length=128)
    reset: bool = Field(
        default=False,
        description="清空该会话历史（上下文超限后的恢复入口）",
    )


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(max_length=512)


class SeedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device: str = Field(max_length=128)
    point: str = Field(max_length=128)
    value: PointValue


class FaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device: str = Field(max_length=128)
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
    model: str | None = Field(default=None, max_length=128)
    base_url: str | None = Field(default=None, max_length=2048)
    api_key_env: str | None = Field(default=None, max_length=128)
    supports_tools: bool | None = None
    supports_tool_choice: bool | None = None
    strict_tools: bool | None = None
    system_role: Literal["system", "user"] | None = None
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] | None = None
    max_tokens: int | None = Field(default=None, gt=0, le=200_000)
    temperature: float | None = Field(default=None, ge=0, le=2)
    timeout_s: float | None = Field(default=None, gt=0, le=600)
    effort: str | None = Field(default=None, max_length=64)
    extra_headers: dict[str, str | None] | None = None
    api_key: str | None = Field(default=None, max_length=1024)
    clear_api_key: bool = False

    @field_validator("extra_headers")
    @classmethod
    def _bound_extra_headers(
        cls, value: dict[str, str | None] | None
    ) -> dict[str, str | None] | None:
        if value is None:
            return value
        if len(value) > 64:
            raise ValueError("extra_headers 最多 64 项")
        for key, item in value.items():
            if len(key) > 128:
                raise ValueError("extra_headers 名称过长（最多 128 字符）")
            if item is None:
                # `null` 是删除已存请求头的显式标记，由 `_merge_extra_headers` 处理。
                continue
            if len(item) > 8192:
                raise ValueError("extra_headers 值过长（最多 8192 字符）")
        return value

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

    model_config = ConfigDict(extra="forbid")

    draft: ProviderEditRequest | None = None


class DefaultProviderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_PROVIDER_NAME_CHARS)


class RenameSessionRequest(BaseModel):
    """历史会话改名。只用会话 id 与标题，不允许改消息内容或模型上下文。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)


class ScheduleApproveRequest(BaseModel):
    """人工批准定时任务。调用者身份只用于审计；权限由 HTTP 鉴权中间件负责。"""

    model_config = ConfigDict(extra="forbid")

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


def _token_expired(token: str, now_ts: float) -> bool:
    """确认 token 是否已过期（格式不合法按已过期清理）。"""
    parts = token.split(".")
    if len(parts) not in (8, 9, 10):
        return True
    try:
        expires = float(parts[1]) / 1_000_000
    except ValueError:
        return True
    return now_ts >= expires


def _pending(item: PendingConfirmation) -> dict[str, Any]:
    return {
        "token": item.token,
        "device": item.command.device_id,
        "point": item.command.point,
        "requested": item.command.value,
        "rule_id": item.rule_id,
        "reason": item.reason,
    }


def _llm_error_detail(exc: LLMError) -> str:
    """把模型调用失败映射成可操作的中文提示，不回显上游原文（可能含密钥）。

    只依据上游状态码、机器可读错误码与少量已知措辞分类；未知错误统一给
    通用提示，完整异常仍写服务端日志供排查。
    """
    status = exc.status_code
    if status is None:
        match = re.search(r"\bHTTP (\d{3})\b", str(exc))
        if match is not None:
            status = int(match.group(1))
    code = (exc.provider_code or "").lower()
    text = str(exc).lower()
    if (
        status == 402
        or any(
            marker in code
            for marker in ("insufficient_balance", "insufficient balance", "quota", "billing")
        )
        or "insufficient balance" in text
        or "余额不足" in text
    ):
        return "模型账户余额不足或额度受限，请充值、检查账单或切换模型"
    if status in (401, 403) or any(
        marker in code
        for marker in ("authentication", "invalid_api_key", "permission_denied")
    ):
        return "模型鉴权失败，请检查 API key 或账号权限配置"
    if status == 429 or any(
        marker in code for marker in ("rate_limit", "too_many_requests")
    ):
        return "模型请求过于频繁或触发限流，请稍后重试"
    if status == 404 or any(
        marker in code for marker in ("model_not_found", "does_not_exist")
    ):
        return "模型不存在或当前账号不可用，请检查模型名称配置"
    if status is not None and status >= 500:
        return "模型服务暂时不可用，请稍后重试"
    if status == 400 and any(
        marker in text
        for marker in ("context", "too long", "maximum length", "tokens", "上下文", "过长")
    ):
        return "会话上下文超出模型限制，请新开会话或缩短请求后重试"
    if "超时" in text or "timeout" in text or "timed out" in text:
        return "模型调用超时，请稍后重试"
    if "请求失败" in text or "connect" in text or "connection" in text:
        return "无法连接模型服务，请检查网络或服务地址"
    if status is not None:
        return f"模型调用失败（HTTP {status}），请检查模型配置或稍后重试"
    return "模型调用失败，请检查模型配置或稍后重试"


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


def _transcript_protocol(messages: list[dict[str, Any]]) -> str | None:
    """粗判 transcript 的 provider 协议形态。

    - OpenAI 适配器写出的 assistant 消息带 `_openai_message` 标记块；
    - Anthropic 原生 transcript 的 assistant content 是带 `type` 的块列表
      （text/tool_use/thinking…）。
    纯文本历史没有协议特征，两种 provider 都能接受。
    """
    saw_openai = False
    saw_anthropic = False
    for message in messages:
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("_openai_message"):
                saw_openai = True
            elif block.get("type") in {
                "text",
                "tool_use",
                "thinking",
                "redacted_thinking",
            }:
                saw_anthropic = True
    if saw_openai and not saw_anthropic:
        return "openai"
    if saw_anthropic and not saw_openai:
        return "anthropic"
    if saw_openai and saw_anthropic:
        return "mixed"
    return None


def _transcript_compatible(messages: list[dict[str, Any]], provider_kind: str) -> bool:
    """历史 transcript 能否安全交给目标 provider，不把别家私有块塞进请求。"""
    protocol = _transcript_protocol(messages)
    if protocol is None:
        return True
    if provider_kind == "anthropic":
        return protocol == "anthropic"
    if provider_kind == "openai_compat":
        return protocol == "openai"
    return False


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
    port: int | None = None,
) -> FastAPI:
    """构造 ASGI 应用。

    `bind` 是**实际**监听地址（CLI 的 `--host` 可能覆盖 `runtime.yaml` 的 `server.bind`）。
    鉴权与启动检查都以它为准——否则 `--host 0.0.0.0` 会在配置仍写 `127.0.0.1` 时
    把服务暴露到局域网却完全不鉴权。`port` 同理：CLI 可用 `--port` 覆盖配置端口，
    回环 Origin 校验按实际端口比较。
    """
    effective_bind = bind or runtime.settings.server.bind
    effective_port = port if port is not None else runtime.settings.server.port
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

    def _safe_broadcaster_close() -> None:
        try:
            broadcaster.close()
        except Exception as exc:  # noqa: BLE001 - 清理失败不能掩盖其余清理
            logger.warning("关闭影子状态广播器失败：%s", exc)

    async def _safe_runtime_stop() -> None:
        try:
            await runtime.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("停止运行时时出错：%s", exc)

    async def _close_all_sessions() -> None:
        states = list(app.state.sessions.values())
        app.state.sessions.clear()
        for state in states:
            try:
                await state.session.aclose()
            except Exception as exc:  # noqa: BLE001 - 单个会话关闭失败不影响其余会话
                logger.warning(
                    "关闭会话 %s 失败：%s", state.session.session_id, exc
                )

    async def _cancel_history_task(task: asyncio.Task[None]) -> None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("历史采样任务结束异常：%s", exc)

    async def _safe_runner_stop(runner: SchedulerRunner) -> None:
        try:
            await runner.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("停止定时任务调度器失败：%s", exc)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # 用 AsyncExitStack 按获取顺序登记清理：启动中途失败或某个清理抛错时，
        # 已获取的资源（广播器监听、runtime、历史采样、调度器、会话）仍会全部释放。
        async with contextlib.AsyncExitStack() as stack:
            stack.callback(_safe_broadcaster_close)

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

            # 即使 start() 半途失败也尝试 stop()（未启动时是空操作）。
            stack.push_async_callback(_safe_runtime_stop)
            await runtime.start()
            stack.push_async_callback(_close_all_sessions)

            if runtime.history is not None:
                history_task = asyncio.create_task(
                    _sample_history(), name="switchboard-history-sampler"
                )
                stack.push_async_callback(_cancel_history_task, history_task)

            scheduler_runner: SchedulerRunner | None = None
            if runtime.scheduler_store is not None:
                await asyncio.to_thread(
                    runtime.scheduler_store.recover_interrupted_runs, now=utcnow()
                )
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
                stack.push_async_callback(_safe_runner_stop, scheduler_runner)
                await scheduler_runner.start()
                # 自动任务规划：按 weather.yaml 的 auto_plan 幂等创建一条待人工批准
                # 的天气调温任务；只建 pending，不批准、不写设备。失败不拦启动。
                settings_scheduler = runtime.settings.scheduler
                if (
                    runtime.scheduler_store is not None
                    and runtime.weather is not None
                    and settings_scheduler.auto_plan_weather
                    and runtime.weather.config.auto_plan.enabled
                ):
                    try:
                        planned = await asyncio.to_thread(
                            plan_weather_auto_task,
                            runtime.scheduler_store,
                            runtime.weather.config,
                            create=True,
                            actor="scheduler:auto-plan",
                            now=utcnow(),
                        )
                        if planned.created and planned.task is not None:
                            runtime.audit.record_event(
                                "schedule_planned",
                                actor="scheduler:auto-plan",
                                detail=planned.detail,
                                data={
                                    "task_id": planned.task.id,
                                    "name": planned.task.name,
                                    "skill": planned.skill,
                                    "when": planned.when,
                                    "next_runs": planned.next_runs,
                                },
                            )
                    except Exception as exc:  # noqa: BLE001 - 自动规划失败不能拖垮启动
                        logger.warning("启动时自动规划天气任务失败：%s", exc)
            app.state.scheduler_runner = scheduler_runner
            yield

    app = FastAPI(title="switchboard", lifespan=lifespan)
    # 先注册（后注册的 http 中间件会包在它外层）：请求体上限位于最内层，
    # 401/403 与超大请求体都不会进入处理器。
    app.add_middleware(_RequestBodyLimitMiddleware)
    app.state.runtime = runtime
    app.state.llm_config = llm_config
    app.state.bind = effective_bind
    app.state.sessions = {}
    #: 全局并发上限；同一会话另有会话级锁。
    app.state.chat_semaphore = asyncio.Semaphore(MAX_CONCURRENT_CHATS)
    #: 串行化会话查找/恢复/创建：同一 session_id 不会并发构造两个 SessionState。
    session_create_lock = asyncio.Lock()

    def _known_secret_values() -> list[str]:
        """当前配置里不应出现在错误文本中的凭据值（已存 key / extra_headers）。"""
        config: LLMConfig | None = getattr(app.state, "llm_config", None)
        if config is None:
            return []
        found: set[str] = set()
        for value in config.api_keys.values():
            if isinstance(value, str) and len(value.strip()) >= 4:
                found.add(value.strip())
        for provider_name, spec in config.providers.items():
            for value in spec.extra_headers.values():
                if isinstance(value, str) and len(value) >= 4:
                    found.add(value)
            try:
                resolved = resolve_api_key(config, provider_name)
            except Exception:  # noqa: BLE001 - 凭据库异常不影响错误脱敏
                resolved = None
            if isinstance(resolved, str) and len(resolved.strip()) >= 4:
                found.add(resolved.strip())
        return sorted(found, key=len, reverse=True)

    def _redact_secrets(text: str, extra: tuple[str | None, ...] = ()) -> str:
        values = set(_known_secret_values())
        for item in extra:
            if isinstance(item, str) and len(item.strip()) >= 4:
                values.add(item.strip())
        for secret in sorted(values, key=len, reverse=True):
            if secret in text:
                text = text.replace(secret, _MASK)
        return text

    def _settings_error_detail(
        exc: BaseException, extra: tuple[str | None, ...] = ()
    ) -> str:
        """把设置/校验异常收敛成可安全回显的文本：不含 pydantic input 与已存密钥。"""
        summary = _validation_error_text(exc)
        if summary is not None:
            message = f"配置校验失败：{summary}"
        else:
            message = _strip_validation_inputs(str(exc))
        message = _redact_secrets(message, extra).strip()
        return message[:500] or "配置不合法"

    async def _gateway_halted() -> bool:
        """读取急停闩锁：共享状态在 SQLite 上，放工作线程避免阻塞事件循环。"""
        return await asyncio.to_thread(lambda: runtime.gateway.halted)

    loopback = _is_loopback(effective_bind)
    #: 只监听本机时，只接受这些 Host——挡住 DNS rebinding（攻击者域名解析到
    #: 127.0.0.1 后，浏览器仍会把攻击者域名放进 Host 头）。非回环监听靠 token。
    #: `testserver` 是 Starlette TestClient 的合成 Host，不在生产白名单里；
    #: 仅在 ASGI scope 的 client host 为 `testclient` 时单独放行（见 `_auth`）。
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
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

    def _host_port(host_header: str) -> int | None:
        """从 Host 头解析显式端口（IPv6 `[::1]:8080` 与 `host:port`）。"""
        host = host_header.strip()
        if host.startswith("["):
            end = host.find("]")
            if end == -1:
                return None
            rest = host[end + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return int(rest[1:])
            return None
        if ":" in host:
            tail = host.rsplit(":", 1)[1]
            if tail.isdigit():
                return int(tail)
        return None

    def _origin_allowed(origin: str, host_header: str = "") -> bool:
        try:
            parts = urlsplit(origin)
            hostname = parts.hostname
        except ValueError:
            return False
        if parts.scheme not in {"http", "https"} or not hostname:
            return False
        if not loopback:
            return True  # 非回环监听由 token 兜底，Origin 不构成额外权限
        if hostname.lower() not in {"127.0.0.1", "localhost", "::1"}:
            return False
        # 只接受本服务实际监听端口的页面：同机的其它 localhost 端口
        # （如开发服务器上的页面）也是独立的来源，不能拿到写权限。
        try:
            origin_port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return False
        allowed_ports = {effective_port}
        host_port = _host_port(host_header)
        if host_port is not None:
            allowed_ports.add(host_port)
        return origin_port in allowed_ports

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
            if loopback:
                hostname = _hostname(request.headers.get("host", ""))
                # `testserver` 只对 Starlette TestClient 的合成客户端地址放行；
                # 真实服务器的 scope.client 来自 socket 对端地址，客户端无法伪造。
                client_host = (
                    request.client.host if request.client is not None else ""
                )
                is_test_client = client_host == "testclient"
                if hostname not in allowed_hosts and not (
                    is_test_client and hostname == "testserver"
                ):
                    return JSONResponse({"detail": "不接受的 Host"}, status_code=400)
            if request.method in _STATE_CHANGING:
                origin = request.headers.get("origin")
                if origin is not None and not _origin_allowed(
                    origin, request.headers.get("host", "")
                ):
                    return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
                if request.headers.get("sec-fetch-site") == "cross-site":
                    return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
        response: Response = await call_next(request)
        return response

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any) -> Response:
        """给所有响应（含静态页面、401/403 拒绝响应）附上同一组安全头。

        放在 `_auth` 之后注册，因此在最外层运行：鉴权中间件提前返回的
        401/400/403 也会经过这里。
        """
        response: Response = await call_next(request)
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(RequestValidationError)
    async def _request_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """422 不回显提交值：`input`/`ctx` 可能含 api_key、extra_headers 明文。"""
        errors = [
            {
                key: value
                for key, value in item.items()
                if key in ("type", "loc", "msg")
            }
            for item in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.exception_handler(500)
    async def _internal_error(request: Request, exc: Exception) -> JSONResponse:
        """未捕获异常返回通用 500，同样带安全头。

        Starlette 的 ServerErrorMiddleware 在用户中间件之外，普通中间件加的
        响应头覆盖不到 500 响应，所以这里显式附加；响应体固定为通用文案，
        不回显异常文本或堆栈（异常本身仍会被重新抛出，由服务器记录日志）。
        """
        return JSONResponse(
            {"detail": "内部错误"}, status_code=500, headers=_SECURITY_HEADERS
        )

    # -- 会话 -------------------------------------------------------------- #

    async def _evict_sessions() -> None:
        """超出上限时淘汰最旧的空闲会话，并关闭其模型客户端（避免连接泄漏）。

        正在处理对话（持有会话锁）或已被请求取用（inflight>0，含在信号量上排队）
        的会话不淘汰：关闭仍被引用的 LLM 客户端会让该请求失败。
        """
        while len(app.state.sessions) > MAX_SESSIONS:
            victim_id = next(
                (
                    session_id
                    for session_id, state in app.state.sessions.items()
                    if not state.lock.locked() and state.inflight == 0
                ),
                None,
            )
            if victim_id is None:
                return
            oldest = app.state.sessions.pop(victim_id)
            try:
                await oldest.session.aclose()
            except Exception as exc:  # noqa: BLE001 - 单个客户端关闭失败不影响淘汰
                logger.warning(
                    "淘汰会话 %s 时关闭客户端失败：%s", victim_id, exc
                )

    async def _retire_session(state: SessionState) -> None:
        """丢弃一个会话：空闲则立即关闭；仍被请求引用则等最后一个请求收尾后回收。

        直接关闭使用中的 LLM 客户端会让进行中的请求失败，所以锁被占用或仍有
        在途请求（含等信号量的）时只做标记，由 `/api/chat` 在收尾时统一关闭。
        """
        sid = state.session.session_id
        if state.lock.locked() or state.inflight > 0:
            state.retire_after_turn = True
            return
        if app.state.sessions.get(sid) is state:
            app.state.sessions.pop(sid, None)
        try:
            await state.session.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.warning("丢弃会话 %s 时关闭客户端失败：%s", sid, exc)
        finally:
            state.retired.set()

    async def _drop_sessions(reason: str) -> None:
        """配置变更后丢弃全部会话。

        每个会话的模型客户端是构造时固化的快照（key、base_url、能力开关都在里面）。
        不丢弃的话，界面上刚保存的新 key 对已开的会话无效，用户看到的现象是「保存没生效」。
        「会话中途不换厂商」本来就要求配置变化后新开会话，这里就是那条规则的执行点。
        正在处理对话的会话延迟到本轮结束再关闭，避免打断在用请求。
        """
        dropped = len(app.state.sessions)
        if not dropped:
            return
        for state in list(app.state.sessions.values()):
            await _retire_session(state)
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
        # 先记在途再插入/淘汰：保证刚返回的新会话不会被 _evict_sessions 自己淘汰。
        state.inflight += 1
        app.state.sessions[state.session.session_id] = state
        try:
            await _evict_sessions()
        except BaseException:
            # 被取消/淘汰失败：撤销在途计数，避免会话永远不可回收。
            if state.inflight > 0:
                state.inflight -= 1
            raise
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
        target_kind = config.providers[name].kind
        if transcript and not _transcript_compatible(transcript, target_kind):
            logger.warning(
                "历史会话 %s 的 transcript 与目标 provider 协议不兼容（%s），"
                "丢弃上下文并从空历史开始",
                record.session_id,
                target_kind,
            )
            transcript = []
        state = build_session(
            config,
            name,
            body.model or recorded_model,
            session_id=record.session_id,
            messages=transcript,
        )
        state.inflight += 1
        app.state.sessions[state.session.session_id] = state
        try:
            await _evict_sessions()
        except BaseException:
            if state.inflight > 0:
                state.inflight -= 1
            raise
        return state

    async def session_for(body: ChatRequest) -> tuple[SessionState, bool]:
        while True:
            waiter: SessionState | None = None
            async with session_create_lock:
                current = (
                    app.state.sessions.get(body.session_id)
                    if body.session_id
                    else None
                )
                if current is not None and current.retire_after_turn:
                    # 旧会话被新配置淘汰/删除、仍在收尾：不能在同一个 session_id 上
                    # 并发持有两把锁；等它彻底结束后再从最新历史恢复或新开。
                    waiter = current
                else:
                    switched = current is not None and (
                        (
                            body.provider is not None
                            and body.provider != current.provider
                        )
                        or (
                            body.model is not None
                            and body.model != current.model
                        )
                    )
                    if current is None:
                        # 重启后前端带着上次的 session_id 回来：从历史恢复上下文，而不是新开。
                        restored = await restore_session(body)
                        if restored is not None:
                            return restored, False
                        return await new_session(body.provider, body.model), False
                    if switched:
                        # 先构造并校验新会话（provider/model 可能非法、缺 key），成功后再替换；
                        # 构造失败时旧会话保持原样，不会因切换失败丢掉上下文。
                        config: LLMConfig = app.state.llm_config
                        name = config.resolve_name(body.provider)
                        replacement = build_session(config, name, body.model)
                        await _retire_session(current)
                        replacement.inflight += 1
                        app.state.sessions[replacement.session.session_id] = replacement
                        try:
                            await _evict_sessions()
                        except BaseException:
                            if replacement.inflight > 0:
                                replacement.inflight -= 1
                            raise
                        return replacement, True
                    current.inflight += 1
                    return current, False
            # 在创建锁外等待，避免阻塞其它会话的新建/恢复。
            assert waiter is not None
            await waiter.retired.wait()

    async def record_chat(
        state_obj: SessionState,
        user_text: str,
        reply_text: str,
        *,
        role: Literal["assistant", "error"] = "assistant",
        reset_transcript: bool = False,
    ) -> None:
        """把一轮对话写进历史。失败只记日志，不影响已经返回的答复。

        本轮进行中该会话历史被用户删除（`state_obj.deleted`）时跳过写入；
        若删除与写入交错导致记录已被写回，则补偿删除，避免已删记录复活。
        """
        store = runtime.history
        if store is None or state_obj.deleted:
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
            if state_obj.deleted:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        store.chats.delete,
                        state_obj.session.session_id,
                        actor="web:chat",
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
            "halted": await _gateway_halted(),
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
                    "groups": profile.groups,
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
            # 敏感头（Authorization/api-key/token 等）只回掩码：GET 与 PUT
            # 响应都不得回显用户写进 extra_headers 的凭据明文。
            "extra_headers": _mask_headers(spec.extra_headers),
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
        if len(name) > MAX_PROVIDER_NAME_CHARS:
            raise HTTPException(status_code=400, detail="provider 名称过长")
        config: LLMConfig = app.state.llm_config
        if name not in config.providers and not body.model:
            raise HTTPException(status_code=400, detail="新增 provider 必须提供 model")
        api_key: str | None = None
        if body.clear_api_key:
            api_key = ""
        elif body.api_key is not None:
            api_key = body.api_key
        patch = body.patch_fields()
        if "extra_headers" in patch:
            incoming = patch["extra_headers"]
            if incoming is None:
                # 显式 null 不表示清空；省略/`null` 都保持已存值。
                patch.pop("extra_headers")
            else:
                stored_spec = config.providers.get(name)
                stored_headers = (
                    dict(stored_spec.extra_headers) if stored_spec is not None else {}
                )
                patch["extra_headers"] = _merge_extra_headers(stored_headers, incoming)
        try:
            updated = save_provider(
                runtime.config_dir, name, patch, api_key=api_key
            )
        except (SettingsError, SecretStoreError) as exc:
            raise HTTPException(
                status_code=400,
                detail=_settings_error_detail(exc, (body.api_key,)),
            ) from exc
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
        if len(name) > MAX_PROVIDER_NAME_CHARS:
            raise HTTPException(status_code=400, detail="provider 名称过长")
        try:
            updated = delete_provider(runtime.config_dir, name)
        except (SettingsError, SecretStoreError) as exc:
            raise HTTPException(
                status_code=400, detail=_settings_error_detail(exc)
            ) from exc
        app.state.llm_config = updated
        await _drop_sessions(f"delete:{name}")
        return {"ok": True, "default": updated.default}

    @app.put("/api/settings/default")
    async def settings_default(body: DefaultProviderRequest) -> dict[str, Any]:
        try:
            updated = save_default(runtime.config_dir, body.name)
        except (SettingsError, SecretStoreError) as exc:
            raise HTTPException(
                status_code=400, detail=_settings_error_detail(exc)
            ) from exc
        app.state.llm_config = updated
        await _drop_sessions(f"default:{body.name}")
        return {"ok": True, "default": updated.default}

    @app.post("/api/settings/providers/{name}/probe")
    async def settings_probe(name: str, body: ProbeRequest) -> dict[str, Any]:
        """发一次最小请求，验证 base_url、密钥与「支持 tools」这类能力声明。

        探测失败是预期结果，不是接口故障：返回 200 + `ok:false`，
        错误文本来自适配器（只带状态码与响应片段），不含 key。
        """
        if len(name) > MAX_PROVIDER_NAME_CHARS:
            raise HTTPException(status_code=404, detail="provider 名称过长")
        config: LLMConfig = app.state.llm_config
        if name not in config.providers:
            raise HTTPException(status_code=404, detail=f"没有 provider {name!r}")
        spec = config.providers[name]
        api_key = resolve_api_key(config, name)
        merged = spec.model_dump()
        draft_secrets: list[str | None] = []

        draft = body.draft
        if draft is not None:
            patch = draft.patch_fields()
            draft_secrets.append(draft.api_key)
            if draft.extra_headers:
                draft_secrets.extend(
                    value
                    for value in draft.extra_headers.values()
                    if isinstance(value, str) and value != _MASK
                )
            if "extra_headers" in patch:
                incoming = patch["extra_headers"]
                if incoming is None:
                    patch.pop("extra_headers")
                else:
                    patch["extra_headers"] = _merge_extra_headers(
                        dict(spec.extra_headers), incoming
                    )
            merged.update(patch)
            if draft.clear_api_key:
                api_key = None
            elif draft.api_key is not None:
                api_key = draft.api_key.strip() or None
            # 防密钥外泄：只要实际发出的不是调用方在草稿里显式提供的新 key，
            # 就可能是已保存密钥或环境变量里的密钥（适配器环境变量优先于显式
            # key，api_key_env 又能被草稿改写）。此时**实际目标地址**必须与已保存
            # 目标同源（scheme/host/port 一致），且不得更换 api_key_env；否则
            # 空字符串/clear_api_key/空白串都能把环境变量密钥发到任意地址。
            draft_key = (
                "" if draft.clear_api_key else (draft.api_key or "").strip()
            )
            merged_env_raw = merged.get("api_key_env")
            effective_env = (
                merged_env_raw
                if isinstance(merged_env_raw, str) and merged_env_raw
                else spec.api_key_env
            )
            # 适配器把 api_key_env 指向的环境变量置于显式 key 之上。
            env_key_present = bool(os.environ.get(effective_env, "").strip())
            uses_stored_secret = not draft_key or env_key_present
            if uses_stored_secret:
                saved_dest = _effective_destination(spec.kind, spec.base_url)
                draft_kind = merged.get("kind")
                draft_base = merged.get("base_url")
                draft_dest = _effective_destination(
                    draft_kind if isinstance(draft_kind, str) else None,
                    draft_base if isinstance(draft_base, str) else None,
                )
                if (
                    not _same_origin(draft_dest, saved_dest)
                    or effective_env != spec.api_key_env
                ):
                    return {
                        "ok": False,
                        "error": (
                            "草稿修改了目标地址、kind 或环境变量名，但沿用已保存密钥"
                            "或环境变量；只允许探测与已保存地址同源、同环境变量的目标，"
                            "请显式提供新 api_key"
                        ),
                        "latency_ms": 0,
                    }
        merged_base = merged.get("base_url")
        if merged_base is not None and not _valid_http_url(merged_base):
            return {
                "ok": False,
                "error": "草稿 base_url 不是合法的 http(s) 地址",
                "latency_ms": 0,
            }
        try:
            probe_spec = ProviderConfig.model_validate(merged)
        except Exception as exc:  # noqa: BLE001 - 草稿不合法直接回给界面
            return {
                "ok": False,
                "error": f"草稿不合法: {_settings_error_detail(exc, tuple(draft_secrets))}",
                "latency_ms": 0,
            }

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
                "error": _redact_secrets(str(exc), tuple(draft_secrets))[:500],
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
                "error": (
                    f"{type(exc).__name__}: "
                    f"{_redact_secrets(str(exc), tuple(draft_secrets))[:500]}"
                ),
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
            actor="web",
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
            "halted": await _gateway_halted(),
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
        断连由 Starlette 取消流并在 `finally` 里注销订阅；不依赖心跳或 GC
        （BaseHTTPMiddleware 下 `request.is_disconnected()` 恒为 False）。
        """

        async def frames() -> AsyncIterator[str]:
            # 先订阅、再取快照：这两步之间没有 await，事件循环插不进来。
            # 反过来（先快照再订阅）会漏掉两步之间发生的变更。
            changes = broadcaster.stream()
            try:
                snapshot = runtime.shadow.snapshot(runtime.gateway.staleness)
                yield _sse_frame("hello", {"ok": True})
                yield _sse_frame(
                    "snapshot",
                    {"readings": [_reading_event(item) for item in snapshot.values()]},
                )
                async for change in changes:
                    if change is None:
                        yield ": ping\n\n"
                    else:
                        yield _sse_frame(
                            "state", _reading_event(change.current, change.previous)
                        )
            finally:
                aclose = getattr(changes, "aclose", None)
                if aclose is not None:
                    await aclose()

        return _ClosingStreamingResponse(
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

    # -- 天气与自动任务规划 ------------------------------------------------ #

    @app.get("/api/weather")
    async def weather() -> dict[str, Any]:
        """当前天气与展示配置（只读；天气上游失败也是 200 + available=false）。"""
        service = runtime.weather
        if service is None:
            return {
                "enabled": False,
                "available": False,
                "weather": None,
                "error": None,
                "display": {"show": False, "refresh_s": 600.0},
            }
        config = service.config
        display = {
            "show": config.display.show,
            "refresh_s": config.display.refresh_s,
        }
        try:
            snapshot = await service.get_weather()
        except WeatherError as exc:
            return {
                "enabled": True,
                "available": False,
                "weather": None,
                "error": str(exc)[:300],
                "display": display,
            }
        except Exception as exc:  # noqa: BLE001 - 外部天气故障不能变成 500
            logger.warning("读取天气失败：%s", exc)
            return {
                "enabled": True,
                "available": False,
                "weather": None,
                "error": f"天气读取异常：{type(exc).__name__}",
                "display": display,
            }
        return {
            "enabled": True,
            "available": True,
            "weather": snapshot.public_dict(),
            "error": None,
            "display": display,
        }

    @app.post("/api/schedules/plan")
    async def plan_weather_schedule() -> dict[str, Any]:
        """按 weather.yaml 的 auto_plan 幂等创建待批准的天气调温任务（不自动批准）。"""
        store = runtime.scheduler_store
        if store is None:
            raise HTTPException(status_code=404, detail="定时任务未启用")
        service = runtime.weather
        if service is None:
            raise HTTPException(
                status_code=409, detail="未配置天气服务（缺少 config/weather.yaml）"
            )
        config = service.config
        if not config.auto_plan.enabled:
            raise HTTPException(
                status_code=409,
                detail="天气自动任务规划未启用（config/weather.yaml 的 auto_plan.enabled=false）",
            )
        try:
            result = await asyncio.to_thread(
                plan_weather_auto_task,
                store,
                config,
                create=True,
                actor="web:auto-plan",
                now=utcnow(),
            )
        except ScheduleError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result.created and result.task is not None:
            runtime.audit.record_event(
                "schedule_planned",
                actor="web:auto-plan",
                detail=result.detail,
                data={
                    "task_id": result.task.id,
                    "name": result.task.name,
                    "skill": result.skill,
                    "when": result.when,
                    "next_runs": result.next_runs,
                },
            )
        return result.model_dump(mode="json")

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
        tasks = await asyncio.to_thread(store.list_tasks)
        runs = await asyncio.to_thread(store.list_runs, limit=30)
        return {
            "enabled": True,
            "running": runner is not None,
            "timezone": store.timezone,
            "approval_ttl_days": store.approval_ttl_days,
            "tasks": [
                ScheduleView.from_task(task).model_dump(mode="json")
                for task in tasks
            ],
            "recent_runs": [run.model_dump(mode="json") for run in runs],
        }

    @app.get("/api/schedules/{task_id}/runs")
    async def schedule_runs(task_id: str, limit: int = 50) -> dict[str, Any]:
        store = runtime.scheduler_store
        if store is None:
            raise HTTPException(status_code=404, detail="定时任务未启用")
        if await asyncio.to_thread(store.get_task, task_id) is None:
            raise HTTPException(status_code=404, detail="没有这个定时任务")
        runs = await asyncio.to_thread(store.list_runs, task_id, limit=limit)
        return {
            "task_id": task_id,
            "runs": [run.model_dump(mode="json") for run in runs],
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

        def _estop_state() -> tuple[int, bool]:
            # 先读代次再读闩锁：两者之间若发生急停+复位，代次变化会在批准后被复核发现。
            gateway = runtime.gateway
            generation = gateway.estop_generation
            return generation, gateway.halted

        generation_before, halted_before = await asyncio.to_thread(_estop_state)
        if halted_before:
            raise HTTPException(status_code=409, detail="急停闩锁生效中，不能批准定时任务")
        now = utcnow()
        try:
            task = await asyncio.to_thread(
                store.approve_task,
                task_id,
                approved_by=requester.approved_by,
                policy_confirm_hash=runtime.policy.confirm_policy_fingerprint(),
                approval_expires_at=now + timedelta(days=store.approval_ttl_days),
                now=now,
            )
        except ScheduleError as exc:
            # 批准事务内也可能因急停/代次变化被存储层拒绝；如果确实是批准期间
            # 发生了急停，按 409 返回（契约：急停闩锁生效中不能批准）。
            generation_after, halted_after = await asyncio.to_thread(_estop_state)
            if halted_after or generation_after != generation_before:
                raise HTTPException(
                    status_code=409, detail="批准期间发生急停，请重新批准"
                ) from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 批准事务与急停闩锁不是原子的：批准期间若急停代次前进或闩锁生效，
        # 该授权不能存活（急停钩子可能已经扫过这条尚未批准的任务）。
        generation_after, halted_after = await asyncio.to_thread(_estop_state)
        if halted_after or generation_after != generation_before:
            try:
                await asyncio.to_thread(
                    store.mark_needs_reapproval,
                    task_id,
                    reason="批准期间发生急停，任务授权已失效，请重新批准",
                    now=utcnow(),
                )
            except Exception as exc:  # noqa: BLE001 - 仍返回 409，不让交错批准生效
                logger.warning("批准交错急停后撤销任务 %s 失败：%s", task_id, exc)
            raise HTTPException(
                status_code=409, detail="批准期间发生急停，请重新批准"
            )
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
        task = await asyncio.to_thread(
            store.cancel_task, task_id, actor="web", now=utcnow()
        )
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
            # 未知 provider / 模型配置非法属于配置问题（400）；缺 key 由
            # build_llm 抛 LLMError，按上游故障映射为 502。
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LLMError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except (RuntimeError, ImportError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        try:
            # 先拿会话锁再拿全局信号量：同一会话的并发请求只在会话锁上等待，
            # 不会先占住全局槽位再排队，饿死其它会话的对话。
            async with state_obj.lock, app.state.chat_semaphore:
                # reset 必须在会话锁内执行：并发请求正在轮次中时清空
                # deps.transcript（同一个 list 对象）会破坏本轮上下文。
                if body.reset:
                    state_obj.session.reset()
                    reset = True
                try:
                    reply = await state_obj.session.send(body.message)
                except LLMError as exc:
                    logger.exception("对话模型调用失败")
                    detail = _llm_error_detail(exc)
                    await record_chat(
                        state_obj,
                        body.message,
                        detail,
                        role="error",
                        reset_transcript=reset,
                    )
                    raise HTTPException(status_code=502, detail=detail) from exc
                except Exception as exc:  # noqa: BLE001 - 返回给界面而不是崩服务
                    logger.exception("对话处理内部错误")
                    await record_chat(
                        state_obj,
                        body.message,
                        "内部错误",
                        role="error",
                        reset_transcript=reset,
                    )
                    raise HTTPException(status_code=500, detail="内部错误") from exc

                await record_chat(
                    state_obj, body.message, reply, reset_transcript=reset
                )
                pending = state_obj.session.pending_confirmations
                # 丢掉已过期的待确认项，避免长运行会话的 pending 表只增不减。
                now_ts = utcnow().timestamp()
                for token in [
                    token
                    for token in state_obj.pending
                    if _token_expired(token, now_ts)
                ]:
                    state_obj.pending.pop(token, None)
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
        finally:
            if state_obj.inflight > 0:
                state_obj.inflight -= 1
            if state_obj.retire_after_turn and state_obj.inflight == 0:
                sid = state_obj.session.session_id
                if app.state.sessions.get(sid) is state_obj:
                    app.state.sessions.pop(sid, None)
                try:
                    await state_obj.session.aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("关闭会话 %s 失败：%s", sid, exc)
                finally:
                    state_obj.retired.set()

    @app.post("/api/confirm")
    async def confirm(body: ConfirmRequest) -> dict[str, Any]:
        for state_obj in list(app.state.sessions.values()):
            item = state_obj.pending.get(body.token)
            if item is None:
                continue
            # 先执行再移除：confirm 抛异常时待确认项仍在，调用方可以重试，
            # 而不是被提前弹出后只能收到 404。
            receipt = await runtime.gateway.confirm(item.command, body.token)
            state_obj.pending.pop(body.token, None)
            return {"receipt": _receipt(receipt)}
        raise HTTPException(status_code=404, detail="没有这个待确认操作（可能已过期）")

    # -- 急停与复位 -------------------------------------------------------- #

    #: 并发急停共享的刷新暂停计数：只有最后一个急停完成才恢复轮询。
    estop_pause_depth = 0

    @app.post("/api/estop")
    async def estop() -> dict[str, Any]:
        nonlocal estop_pause_depth
        if estop_pause_depth == 0:
            runtime.pause_refresh()
        estop_pause_depth += 1
        try:
            receipts = await runtime.gateway.emergency_stop(actor="web:estop")
        finally:
            try:
                # 无论急停命令执行结果如何（含抛出异常），待确认操作都必须作废：
                # 确认弹窗还开着时点急停，之后点"确认执行"不该把负载重新合闸。
                for state_obj in app.state.sessions.values():
                    state_obj.pending.clear()
                    state_obj.session.clear_pending()
            finally:
                estop_pause_depth -= 1
                if estop_pause_depth == 0:
                    runtime.resume_refresh()
        # 无人值守授权与共享急停代次由 gateway.emergency_stop() 的运行时钩子
        # 统一推进（任何调用入口都生效），这里不再重复登记，避免双重递增。
        return {
            "count": len(receipts),
            "receipts": [_receipt(receipt) for receipt in receipts],
            "halted": await _gateway_halted(),
        }

    @app.post("/api/resume")
    async def resume() -> dict[str, Any]:
        """复位急停闩锁。调用前操作员必须确认现场安全；复位动作记审计事件。"""
        was_halted = await _gateway_halted()
        store = runtime.scheduler_store
        if was_halted and store is not None:
            # 复位前把仍在 approved 的任务全部标成待重新批准：即使急停钩子
            # 漏扫，复位后也不会带着旧授权自动执行。
            try:
                await asyncio.to_thread(
                    store.require_reapproval_for_all,
                    actor="web:resume",
                    reason="急停复位前任务授权失效，需重新批准",
                )
            except Exception as exc:  # noqa: BLE001 - 标记失败不阻止人工复位
                logger.warning("急停复位前标记任务待重新批准失败：%s", exc)
        runtime.reset_estop()
        halted = await _gateway_halted()
        runtime.audit.record_event(
            "estop_reset",
            actor="web:resume",
            detail="复位急停闩锁（操作员确认现场安全后解除）",
            data={"was_halted": was_halted, "halted": halted, "source": "web"},
        )
        return {"halted": halted}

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
        live = app.state.sessions.get(session_id)
        marked = False
        if live is not None and not live.deleted:
            # 先标记再删库：在途对话的 record_chat 看到 deleted 就不再写回。
            live.deleted = True
            marked = True
        try:
            deleted = await asyncio.to_thread(
                store.chats.delete, session_id, actor="web"
            )
        except HistoryError as exc:
            if marked and live is not None:
                live.deleted = False
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not deleted:
            if marked and live is not None:
                live.deleted = False
            raise HTTPException(status_code=404, detail="没有这段对话记录")
        # 进程内还挂着这个会话时走锁感知回收：空闲立即关闭；有在途请求则等它
        # 收尾后再关闭客户端，避免删库打断正在进行的对话。
        if live is not None:
            await _retire_session(live)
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
        existed_before: dict[str, bool] = {}
        if kind == "write":
            # 记录写前哪些进程内会话在库里有记录：只有「写前存在、写后消失」
            # 才算被 SQL 删除；首轮尚未落库的新会话不能误判为已删。
            for session_id in list(app.state.sessions):
                try:
                    existed_before[session_id] = await asyncio.to_thread(
                        store.chats.exists, session_id
                    )
                except Exception:  # noqa: BLE001 - 查询失败按未存在处理
                    existed_before[session_id] = False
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
            # SQL 可能把某段会话删了：进程内还挂着的会话也要跟着回收并阻止
            # 在途对话把已删记录写回（与 DELETE 接口同一套语义）。
            for session_id, was_present in existed_before.items():
                if not was_present:
                    continue
                state = app.state.sessions.get(session_id)
                if state is None:
                    continue
                try:
                    still_exists = await asyncio.to_thread(
                        store.chats.exists, session_id
                    )
                except Exception:  # noqa: BLE001 - 查不清就不动在途会话
                    continue
                if still_exists:
                    continue
                state.deleted = True
                # 补偿删除：若在途对话刚把记录写回，这里再清一次。
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        store.chats.delete, session_id, actor="web:sql"
                    )
                await _retire_session(state)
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
        # 预置控制点（如启停/开度设定）时联动反馈点，与真实写入保持一致；
        # 随后整台设备重读进影子状态，pull 模式下运行/实际开度也能立即看到。
        transport.seed_words(spec.kind, spec.address, words, follow=True)
        refreshed = await runtime.gateway.refresh(device.id)
        reading = refreshed[(device.id, spec.name)]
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
