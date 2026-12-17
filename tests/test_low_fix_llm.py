"""LLM 适配器瞬时故障重试回归。

覆盖 Anthropic / OpenAI 兼容两条路径：429/5xx/超时/连接失败的有界指数退避重试，
4xx、鉴权失败与坏响应形状不重试，以及重试耗尽后既有 `LLMError` 文案契约不变。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from switchboard.agent.llm import AnthropicLLM
from switchboard.agent.openai_compat import OpenAICompatLLM
from switchboard.agent.session import _looks_like_context_overflow
from switchboard.errors import LLMError

# --------------------------------------------------------------------------- #
# Anthropic 替身
# --------------------------------------------------------------------------- #


class _TextBlock:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


class _FakeMessages:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self._outcomes.pop(0)
        if callable(outcome):
            return await outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _FakeAnthropicClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self.messages = _FakeMessages(outcomes)


def _anthropic_error(name: str, message: str, status_code: int | None) -> Exception:
    class _Base(Exception):
        __module__ = "anthropic._exceptions"

        def __init__(self, text: str, status: int | None) -> None:
            super().__init__(text)
            self.status_code = status

    cls = type(name, (_Base,), {"__module__": "anthropic._exceptions"})
    return cls(message, status_code)


def _response(text: str) -> SimpleNamespace:
    return SimpleNamespace(content=[_TextBlock(text)], stop_reason="end_turn")


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return recorded


# --------------------------------------------------------------------------- #
# Anthropic 重试
# --------------------------------------------------------------------------- #


async def test_anthropic_retries_429_then_succeeds(sleeps: list[float]) -> None:
    client = _FakeAnthropicClient(
        [_anthropic_error("RateLimitError", "rate limit exceeded", 429), _response("ok")]
    )
    llm = AnthropicLLM(client=client)
    turn = await llm.complete(system="sys", messages=[], tools=[])
    assert turn.text == "ok"
    assert len(client.messages.calls) == 2
    assert sleeps == [0.5]
    assert llm._client is client, "重试不能重建客户端"


async def test_anthropic_retries_5xx_then_succeeds(sleeps: list[float]) -> None:
    client = _FakeAnthropicClient(
        [
            _anthropic_error("InternalServerError", "overloaded", 503),
            _anthropic_error("InternalServerError", "still overloaded", 529),
            _response("recovered"),
        ]
    )
    llm = AnthropicLLM(client=client)
    turn = await llm.complete(system="sys", messages=[], tools=[])
    assert turn.text == "recovered"
    assert len(client.messages.calls) == 3
    assert sleeps == [0.5, 1.0]


async def test_anthropic_retries_timeout_and_connection_then_succeeds(
    sleeps: list[float],
) -> None:
    client = _FakeAnthropicClient(
        [
            TimeoutError("slow"),
            _anthropic_error("APIConnectionError", "connection reset", None),
            _response("ok"),
        ]
    )
    llm = AnthropicLLM(client=client)
    turn = await llm.complete(system="sys", messages=[], tools=[])
    assert turn.text == "ok"
    assert len(client.messages.calls) == 3
    assert sleeps == [0.5, 1.0]


async def test_anthropic_each_attempt_has_independent_timeout(
    sleeps: list[float],
) -> None:
    hung = 0

    async def hang() -> Any:
        nonlocal hung
        hung += 1
        await asyncio.get_running_loop().create_future()

    client = _FakeAnthropicClient([hang, hang, _response("finally")])
    llm = AnthropicLLM(timeout_s=0.01, client=client)
    turn = await llm.complete(system="sys", messages=[], tools=[])
    assert turn.text == "finally"
    assert hung == 2
    assert len(client.messages.calls) == 3
    assert sleeps == [0.5, 1.0]


async def test_anthropic_retry_exhaustion_keeps_llm_error_contract(
    sleeps: list[float],
) -> None:
    errors = [
        _anthropic_error("InternalServerError", f"overload #{i}", 503) for i in range(3)
    ]
    client = _FakeAnthropicClient(list(errors))
    llm = AnthropicLLM(model="claude-opus-5-5", client=client)
    with pytest.raises(LLMError) as exc_info:
        await llm.complete(system="sys", messages=[], tools=[])
    message = str(exc_info.value)
    assert message == "claude-opus-5-5 HTTP 503: overload #2"
    assert exc_info.value.__cause__ is errors[-1]
    assert len(client.messages.calls) == 3
    assert sleeps == [0.5, 1.0]


async def test_anthropic_4xx_not_retried_and_overflow_text_preserved(
    sleeps: list[float],
) -> None:
    for name, status, text in (
        ("BadRequestError", 400, "prompt is too long: 250000 tokens > 200000 maximum"),
        ("AuthenticationError", 401, "invalid x-api-key"),
        ("BadRequestError", 400, "Range of input length should be [1, 200000]"),
    ):
        sleeps.clear()
        error = _anthropic_error(name, text, status)
        client = _FakeAnthropicClient([error])
        llm = AnthropicLLM(model="claude-opus-5-5", client=client)
        with pytest.raises(LLMError) as exc_info:
            await llm.complete(system="sys", messages=[], tools=[])
        assert len(client.messages.calls) == 1
        assert sleeps == []
        message = str(exc_info.value)
        assert f"HTTP {status}" in message
        assert text in message
        assert exc_info.value.__cause__ is error
        if status == 400 and "prompt" in text or "Range of input length" in text:
            assert _looks_like_context_overflow(exc_info.value) is True


async def test_anthropic_retry_delay_capped(sleeps: list[float]) -> None:
    errors = [
        _anthropic_error("RateLimitError", "slow down", 429) for _ in range(4)
    ]
    client = _FakeAnthropicClient(errors)
    llm = AnthropicLLM(
        client=client,
        max_retries=3,
        retry_base_delay_s=0.1,
        retry_max_delay_s=0.15,
    )
    with pytest.raises(LLMError):
        await llm.complete(system="sys", messages=[], tools=[])
    assert len(client.messages.calls) == 4
    assert sleeps == [0.1, 0.15, 0.15]


# --------------------------------------------------------------------------- #
# OpenAI 兼容重试
# --------------------------------------------------------------------------- #


def _ok_response(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": text},
                }
            ]
        },
    )


def _openai_llm(
    client: httpx.AsyncClient,
    **kwargs: Any,
) -> OpenAICompatLLM:
    return OpenAICompatLLM(
        base_url="https://example.invalid/v1",
        model="m",
        client=client,
        **kwargs,
    )


async def test_openai_retries_429_and_5xx_then_succeeds(sleeps: list[float]) -> None:
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) == 1:
            return httpx.Response(429, text='{"error":"rate limited"}')
        if len(seen) == 2:
            return httpx.Response(503, text='{"error":"unavailable"}')
        return _ok_response("recovered")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = _openai_llm(client)
    turn = await llm.complete(
        system="sys", messages=[{"role": "user", "content": "hi"}], tools=[]
    )
    assert turn.text == "recovered"
    assert len(seen) == 3
    assert sleeps == [0.5, 1.0]
    assert llm._client is client
    await client.aclose()


async def test_openai_retries_timeout_and_connection_then_succeeds(
    sleeps: list[float],
) -> None:
    script = [
        httpx.ReadTimeout("read timeout"),
        httpx.ConnectError("connection refused"),
        _ok_response("ok"),
    ]
    calls = 0
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        sent.append({"body": request.read().decode()})
        action = script[calls]
        calls += 1
        if isinstance(action, BaseException):
            raise action
        return action

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = _openai_llm(client)
    turn = await llm.complete(system="sys", messages=[], tools=[])
    assert turn.text == "ok"
    assert calls == 3
    assert sleeps == [0.5, 1.0]
    assert sent[0] == sent[1] == sent[2], "重试必须重放同一请求体"
    await client.aclose()


async def test_openai_402_insufficient_balance_carries_status_and_code(
    sleeps: list[float],
) -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return httpx.Response(
            402,
            text=json.dumps(
                {
                    "error": {
                        "message": "Insufficient Balance",
                        "type": "insufficient_balance_error",
                        "code": "insufficient_balance_error",
                    }
                }
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = _openai_llm(client)
    with pytest.raises(LLMError) as exc_info:
        await llm.complete(system="sys", messages=[], tools=[])
    assert exc_info.value.status_code == 402
    assert exc_info.value.provider_code == "insufficient_balance_error"
    assert count == 1, "402 余额不足是确定性失败，不重试"
    assert sleeps == []
    await client.aclose()


async def test_openai_retry_exhaustion_preserves_last_error(sleeps: list[float]) -> None:
    count = 0
    bodies = ["first", "second", "last failure body"]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        body = bodies[count]
        count += 1
        return httpx.Response(502, text=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = _openai_llm(client)
    with pytest.raises(LLMError) as exc_info:
        await llm.complete(system="sys", messages=[], tools=[])
    assert str(exc_info.value) == "m HTTP 502: last failure body"
    assert count == 3
    assert sleeps == [0.5, 1.0]
    await client.aclose()


async def test_openai_network_error_exhaustion_keeps_original_cause(
    sleeps: list[float],
) -> None:
    errors = [httpx.ConnectError("boom") for _ in range(3)]
    index = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal index
        error = errors[index]
        index += 1
        raise error

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = _openai_llm(client)
    with pytest.raises(LLMError) as exc_info:
        await llm.complete(system="sys", messages=[], tools=[])
    assert "m 请求失败：ConnectError: boom" in str(exc_info.value)
    assert exc_info.value.__cause__ is errors[-1]
    assert index == 3
    assert sleeps == [0.5, 1.0]
    await client.aclose()


async def test_openai_4xx_not_retried(sleeps: list[float]) -> None:
    for status, text in ((400, "bad request"), (401, "invalid api key"), (404, "no model")):
        count = 0

        def handler(
            request: httpx.Request,
            status: int = status,
            text: str = text,
        ) -> httpx.Response:
            nonlocal count
            count += 1
            return httpx.Response(status, text=text)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        llm = _openai_llm(client)
        with pytest.raises(LLMError) as exc_info:
            await llm.complete(system="sys", messages=[], tools=[])
        assert str(exc_info.value) == f"m HTTP {status}: {text}"
        assert count == 1
        assert sleeps == []
        await client.aclose()


async def test_openai_bad_response_shape_not_retried(sleeps: list[float]) -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return httpx.Response(200, text="not json at all")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = _openai_llm(client)
    with pytest.raises(LLMError, match="返回的不是 JSON"):
        await llm.complete(system="sys", messages=[], tools=[])
    assert count == 1
    assert sleeps == []
    await client.aclose()


async def test_openai_retry_delay_capped(sleeps: list[float]) -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return httpx.Response(503, text="busy")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = _openai_llm(
        client,
        max_retries=3,
        retry_base_delay_s=0.1,
        retry_max_delay_s=0.15,
    )
    with pytest.raises(LLMError):
        await llm.complete(system="sys", messages=[], tools=[])
    assert count == 4
    assert sleeps == [0.1, 0.15, 0.15]
    await client.aclose()


async def test_openai_non_transport_programming_error_not_retried(
    sleeps: list[float],
) -> None:
    count = 0

    class _BrokenClient:
        async def post(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal count
            count += 1
            raise TypeError("client misuse")

    llm = OpenAICompatLLM(
        base_url="https://example.invalid/v1",
        model="m",
        client=_BrokenClient(),
    )
    with pytest.raises(LLMError, match="请求失败：TypeError: client misuse"):
        await llm.complete(system="sys", messages=[], tools=[])
    assert count == 1
    assert sleeps == []
