"""OpenAI 兼容模型适配器。

覆盖所有提供 `POST /v1/chat/completions` + `tools` 的厂商：
OpenAI、DeepSeek、通义千问兼容模式、Kimi、GLM、Gemini 兼容口、
Ollama、vLLM 等。差异用 `ProviderConfig` 的能力开关降级，而不是写多套适配器。

为什么消息要转两次：
- 当前 `agent/loop.py` 保存的是 Anthropic 形态的 content blocks（thinking / tool_use）；
- OpenAI 形态是 assistant.tool_calls + role=tool 的独立消息。
适配器负责双向翻译，并且把自己产出的 assistant 消息打上标记，
下一轮原样回传，避免“自己的历史还要再猜一遍”。

key 来自两处，环境变量优先：`api_key_env` 指向的变量，其次设置界面存进
`llm.local.yaml` 的显式值（构造时以 `api_key` 传入）。HTTP 错误只带状态码和响应片段，
不回显 key。
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from switchboard.agent.llm import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BASE_DELAY_S,
    DEFAULT_RETRY_MAX_DELAY_S,
    LLMTurn,
    ToolCall,
    _is_retryable_status,
    _retry_delay_s,
)
from switchboard.errors import LLMError

#: 自己产出的 assistant 消息标记。带这个键的 dict 直接回传，不再按 Anthropic 块解析。
_OWN_MESSAGE = "_openai_message"


def _is_transient_transport_error(exc: BaseException) -> bool:
    """网络层瞬时故障（超时、连接失败）可重试；http 客户端异常按基类名识别。"""
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    return any(
        cls.__name__ in {"TimeoutException", "TransportError"}
        for cls in type(exc).__mro__
    )


def _provider_error_code(text: str) -> str | None:
    """从厂商错误响应中提取机器可读错误码（不用于回显上游原文）。"""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    candidates: list[Any] = []
    if isinstance(error, dict):
        candidates.extend([error.get("code"), error.get("type")])
    candidates.append(data.get("code"))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()[:80]
    return None


# --------------------------------------------------------------------------- #
# 消息翻译
# --------------------------------------------------------------------------- #


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _block_type(block: Any) -> str | None:
    value = _get(block, "type")
    return value if isinstance(value, str) else None


def _block_text(block: Any) -> str:
    value = _get(block, "text")
    return value if isinstance(value, str) else ""


def _tool_use_block(block: Any) -> dict[str, Any]:
    arguments = _get(block, "input") or {}
    return {
        "id": str(_get(block, "id") or ""),
        "type": "function",
        "function": {
            "name": str(_get(block, "name") or ""),
            "arguments": json.dumps(arguments, ensure_ascii=False, default=str),
        },
    }


def _tool_result_message(block: Any) -> dict[str, Any]:
    content = _get(block, "content", "")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, default=str)
    if _get(block, "is_error"):
        content = f"[error] {content}"
    return {
        "role": "tool",
        "tool_call_id": str(_get(block, "tool_use_id") or ""),
        "content": content,
    }


def _own_message(content: Any) -> dict[str, Any] | None:
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        return None
    if not content[0].get(_OWN_MESSAGE):
        return None
    message = {key: value for key, value in content[0].items() if key != _OWN_MESSAGE}
    if message.get("tool_calls") is None:
        message.pop("tool_calls", None)
    return message


def _convert_assistant(content: Any) -> dict[str, Any]:
    own = _own_message(content)
    if own is not None:
        return own
    # 纯字符串 assistant 消息（中止/最大步数占位等）必须原样保留，不能变成空串。
    if isinstance(content, str):
        return {"role": "assistant", "content": content}

    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in content if isinstance(content, list) else []:
        kind = _block_type(block)
        if kind == "text":
            texts.append(_block_text(block))
        elif kind == "tool_use":
            tool_calls.append(_tool_use_block(block))
        # thinking / redacted_thinking 等 Anthropic 专有块丢弃：OpenAI 侧不存在对应物
    message: dict[str, Any] = {"role": "assistant", "content": "".join(texts)}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return message


def _convert_user(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"role": "user", "content": content}]

    messages: list[dict[str, Any]] = []
    texts: list[str] = []
    for block in content if isinstance(content, list) else []:
        kind = _block_type(block)
        if kind == "tool_result":
            messages.append(_tool_result_message(block))
        elif kind == "text":
            texts.append(_block_text(block))
    if texts:
        messages.append({"role": "user", "content": "".join(texts)})
    if not messages and not texts:
        messages.append({"role": "user", "content": str(content)})
    return messages


class OpenAICompatLLM:
    """OpenAI Chat Completions 适配器。

    `client` 可注入（测试用 `httpx.MockTransport`），注入时不读 key、不创建连接。
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key_env: str = "OPENAI_API_KEY",
        api_key: str | None = None,
        max_tokens: int = 4000,
        temperature: float | None = None,
        timeout_s: float = 60.0,
        supports_tools: bool = True,
        supports_tool_choice: bool = True,
        strict_tools: bool = False,
        system_role: str = "system",
        max_tokens_field: str = "max_tokens",
        extra_headers: dict[str, str] | None = None,
        client: Any | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_delay_s: float = DEFAULT_RETRY_BASE_DELAY_S,
        retry_max_delay_s: float = DEFAULT_RETRY_MAX_DELAY_S,
    ) -> None:
        self.model = model
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._max_tokens = max_tokens
        self._max_tokens_field = max_tokens_field
        self._temperature = temperature
        self._supports_tools = supports_tools
        self._supports_tool_choice = supports_tool_choice
        self._strict_tools = strict_tools
        self._system_role = system_role
        self._max_retries = max(0, max_retries)
        self._retry_base_delay_s = max(0.0, retry_base_delay_s)
        self._retry_max_delay_s = max(0.0, retry_max_delay_s)
        self._client = client if client is not None else self._make_client(
            api_key_env, api_key, timeout_s, extra_headers or {}
        )

    @staticmethod
    def _make_client(
        api_key_env: str,
        api_key: str | None,
        timeout_s: float,
        extra_headers: dict[str, str],
    ) -> Any:
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - 可选依赖
            raise LLMError("需要 httpx：pip install -e '.[llm-openai]'") from exc
        # 环境变量优先：部署机用 env 管密钥，设置界面写的值只是本机兜底。
        key = os.environ.get(api_key_env, "").strip() or (api_key or "").strip()
        if not key:
            raise LLMError(
                f"没有可用密钥：请设置环境变量 {api_key_env}，或在 Web 设置界面填入"
            )
        headers = {"Authorization": f"Bearer {key}", **extra_headers}
        return httpx.AsyncClient(timeout=timeout_s, headers=headers)

    # -- 请求体 ------------------------------------------------------------ #

    def _convert_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        converted: list[dict[str, Any]] = []
        for tool in tools:
            if "function" in tool:
                converted.append(tool)
                continue
            parameters = tool.get("input_schema") or tool.get("parameters") or {
                "type": "object",
                "properties": {},
            }
            function: dict[str, Any] = {
                "name": tool.get("name", ""),
                "description": tool.get("description", ""),
                "parameters": parameters,
            }
            if self._strict_tools:
                function["strict"] = True
            converted.append({"type": "function", "function": function})
        return converted

    def _build_messages(self, system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if system:
            out.append({"role": self._system_role, "content": system})
        for message in messages:
            role = message.get("role")
            content = message.get("content")
            if role == "assistant":
                out.append(_convert_assistant(content))
            elif role == "user":
                out.extend(_convert_user(content))
            else:
                out.append({"role": str(role), "content": content})
        return out

    def _payload(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            self._max_tokens_field: self._max_tokens,
            "messages": self._build_messages(system, messages),
        }
        if tools and self._supports_tools:
            payload["tools"] = self._convert_tools(tools)
            if self._supports_tool_choice:
                payload["tool_choice"] = "auto"
        if self._temperature is not None:
            payload["temperature"] = self._temperature
        return payload

    # -- 调用 -------------------------------------------------------------- #

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMTurn:
        """完成一次模型调用。

        瞬时故障（429/5xx、超时、连接失败）按指数退避重试至多 `max_retries` 次，
        客户端只构造一次；4xx（除 408/429）、鉴权失败与坏响应形状不重试。
        重试耗尽后抛出与既有契约一致的 `LLMError`。
        """
        payload = self._payload(system, messages, tools)
        attempt = 0
        while True:
            try:
                response = await self._client.post(self._url, json=payload)
            except Exception as exc:  # noqa: BLE001 - 网络错误统一转 LLMError
                failure = f"{self.model} 请求失败：{type(exc).__name__}: {exc}"
                if (
                    not _is_transient_transport_error(exc)
                    or attempt >= self._max_retries
                ):
                    raise LLMError(failure) from exc
                await asyncio.sleep(
                    _retry_delay_s(
                        attempt,
                        base=self._retry_base_delay_s,
                        max_delay=self._retry_max_delay_s,
                    )
                )
                attempt += 1
                continue
            if (
                _is_retryable_status(response.status_code)
                and attempt < self._max_retries
            ):
                await asyncio.sleep(
                    _retry_delay_s(
                        attempt,
                        base=self._retry_base_delay_s,
                        max_delay=self._retry_max_delay_s,
                    )
                )
                attempt += 1
                continue
            break

        if response.status_code >= 400:
            raw_body = response.text or ""
            body = raw_body[:300]
            raise LLMError(
                f"{self.model} HTTP {response.status_code}: {body}",
                status_code=response.status_code,
                provider_code=_provider_error_code(raw_body),
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError(f"{self.model} 返回的不是 JSON") from exc
        if not isinstance(data, dict):
            raise LLMError(f"{self.model} 响应形状不符：{type(data).__name__}")
        if data.get("error") and not data.get("choices"):
            error = data["error"]
            code = None
            if isinstance(error, dict):
                raw_code = error.get("code") or error.get("type")
                if isinstance(raw_code, str):
                    code = raw_code[:80]
            raise LLMError(
                f"{self.model} 返回错误：{error}", provider_code=code
            )

        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"{self.model} 响应里没有 choices")
        message = choices[0].get("message") or {}

        text = self._text_of(message)
        tool_calls = self._tool_calls_of(message)
        raw = {
            "role": "assistant",
            "content": text,
            # 归一化 tool_call id：后续 role=tool 的 tool_call_id 来自 ToolCall.id，
            # 回传的历史里必须是同一个 id，否则缺 id 的提供方会拒绝下一轮请求。
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(
                            call.arguments, ensure_ascii=False, default=str
                        ),
                    },
                }
                for call in tool_calls
            ]
            or None,
            _OWN_MESSAGE: True,
        }
        finish = choices[0].get("finish_reason")
        # 截断优先于 tool_calls：被 max_tokens 截断的工具参数是不完整的，
        # 绝不能按 tool_use 照常执行。
        if finish == "length":
            stop_reason = "max_tokens"
        elif tool_calls:
            stop_reason = "tool_use"
        else:
            stop_reason = "end_turn"
        return LLMTurn(
            text=text,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            raw_content=[raw],
        )

    @staticmethod
    def _text_of(message: dict[str, Any]) -> str:
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        return ""

    @staticmethod
    def _tool_calls_of(message: dict[str, Any]) -> list[ToolCall]:
        calls: list[ToolCall] = []
        for index, item in enumerate(message.get("tool_calls") or []):
            function = item.get("function") or {}
            arguments: Any = function.get("arguments")
            if arguments is None or arguments == "":
                arguments = {}
            call_id = str(item.get("id") or f"call_{index}")
            name = str(function.get("name") or "")
            error: str | None = None
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError as exc:
                    # 不能静默降级成 {}：无参 Skill 会校验通过并真实写入。
                    arguments = {}
                    error = f"工具参数不是合法 JSON（可能被截断或损坏）：{exc.msg}"
            if error is None and not isinstance(arguments, dict):
                error = f"工具参数必须是 JSON 对象，收到 {type(arguments).__name__}"
                arguments = {}
            calls.append(
                ToolCall(
                    id=call_id,
                    name=name,
                    arguments=arguments,
                    arguments_error=error,
                )
            )
        return calls

    async def aclose(self) -> None:
        close = getattr(self._client, "aclose", None)
        if close is not None:
            await close()
