"""功能补充用例：历史库、SQL 安全分类、本地设置、审计读取与 OpenAI 适配器。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC
from pathlib import Path
from typing import Any

import httpx
import pytest

from switchboard.agent.openai_compat import OpenAICompatLLM
from switchboard.errors import LLMError, SettingsError
from switchboard.history import (
    ChatEntry,
    ChatSession,
    HistoryError,
    HistoryStore,
    classify_sql,
    forbidden_reason,
    split_sql,
)
from switchboard.models import ReceiptStatus
from switchboard.policy.audit import AuditRecord, read_jsonl
from switchboard.settings import (
    LLMConfig,
    ServerSettings,
    key_source,
    list_provider_origins,
    load_llm_config,
    load_runtime_settings,
    local_settings_path,
    resolve_api_key,
)


def test_history_chat_store_rename_delete_and_catalog(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "history", chat_keep=5)
    store.chats.save(
        ChatSession(
            session_id="s1",
            title="初始",
            provider="fake",
            model="m",
            messages=[ChatEntry(role="user", text="你好")],
            transcript=[{"role": "user", "content": "你好"}],
        )
    )
    loaded = store.chats.load("s1")
    assert loaded is not None
    assert loaded.messages[0].text == "你好"
    assert loaded.transcript == [{"role": "user", "content": "你好"}]

    view = store.catalog.load_session("s1")
    assert view is not None
    assert "transcript" not in view.model_dump()
    assert store.catalog.load_session("missing") is None

    renamed = store.chats.rename("s1", "  新标题  ", actor="tester")
    assert renamed is not None and renamed.title == "新标题"
    assert store.chats.rename("missing", "x") is None
    with pytest.raises(HistoryError):
        store.chats.rename("s1", "   ")

    with sqlite3.connect(store.db_path) as conn:
        events = conn.execute(
            "SELECT actor, action, target, detail FROM history_events"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert events == ("tester", "rename_session", "s1", "新标题")

    assert store.chats.delete("missing") is False
    assert store.chats.delete("s1", actor="tester") is True
    assert store.chats.load("s1") is None
    assert store.chats.exists("s1") is False


def test_history_append_turn_and_corrupt_transcript(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "history")
    store.chats.append_turn(
        "s2",
        user_text="开灯",
        reply_text="好的",
        provider="fake",
        model="m",
        transcript=[{"role": "user", "content": "开灯"}],
    )
    loaded = store.chats.load("s2")
    assert loaded is not None
    assert loaded.title == "开灯"
    assert [(item.role, item.text) for item in loaded.messages] == [
        ("user", "开灯"),
        ("assistant", "好的"),
    ]
    assert loaded.provider == "fake" and loaded.model == "m"

    store.chats.save(ChatSession(session_id="bad", messages=[]))
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE chat_sessions SET transcript = ? WHERE session_id = ?",
            ("{broken", "bad"),
        )
        conn.commit()
    assert store.chats.load("bad") is None
    with pytest.raises(HistoryError):
        store.chats.append_turn("bad", user_text="x", reply_text="y")


def test_split_sql_strings_comments_and_empty() -> None:
    parts = split_sql("SELECT 'a;b'; SELECT 2")
    assert len(parts) == 2
    assert parts[0] == "SELECT 'a;b';"
    assert parts[1] == "SELECT 2"
    assert split_sql("-- only comment") == []
    assert split_sql("  ; ; ") == []
    assert len(split_sql("/* c */ SELECT 1;")) == 1


def test_classify_sql_and_forbidden_reason_edges() -> None:
    assert classify_sql("/* c */ SELECT 1;") == "read"
    assert classify_sql("SELECT 1; SELECT 2;") == "read"
    assert classify_sql("SELECT 1; DELETE FROM chat_sessions WHERE 1=0;") == "write"
    assert classify_sql("EXPLAIN QUERY PLAN SELECT 1") == "read"
    assert classify_sql("VALUES (1)") == "read"
    assert classify_sql("PRAGMA table_info(chat_sessions)") == "read"
    assert classify_sql("PRAGMA journal_mode") == "read"
    assert classify_sql("PRAGMA journal_mode(WAL)") == "write"
    assert classify_sql("PRAGMA cache_size = 10") == "write"
    assert classify_sql("VACUUM") == "write"
    for empty in ("", "   ", "-- only comment", "  ; ; "):
        with pytest.raises(HistoryError):
            classify_sql(empty)

    assert forbidden_reason("ATTACH DATABASE 'x' AS y") is not None
    assert forbidden_reason("SELECT 1") is None
    assert forbidden_reason("PRAGMA writable_schema=ON") is not None
    assert forbidden_reason('PRAGMA temp."writable_schema"=1') is not None


def test_settings_origins_merge_and_key_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "llm.yaml").write_text(
        """\
default: base_one
providers:
  base_one:
    kind: openai_compat
    base_url: https://a.invalid/v1
    model: m1
    api_key_env: SWITCHBOARD_FUNCTIONAL_KEY
  shared:
    kind: openai_compat
    base_url: https://b.invalid/v1
    model: m2
""",
        encoding="utf-8",
    )
    (tmp_path / "llm.local.yaml").write_text(
        """\
providers:
  shared:
    model: m2-local
  local_one:
    kind: openai_compat
    base_url: https://c.invalid/v1
    model: m3
""",
        encoding="utf-8",
    )
    assert local_settings_path(tmp_path) == tmp_path / "llm.local.yaml"
    assert list_provider_origins(tmp_path) == {
        "base_one": "base",
        "shared": "both",
        "local_one": "local",
    }

    config = load_llm_config(tmp_path)
    assert config.default == "base_one"
    assert config.providers["shared"].model == "m2-local"
    assert config.providers["local_one"].base_url == "https://c.invalid/v1"
    assert config.resolve_name(None) == "base_one"
    assert config.resolve_name("other") == "other"
    assert LLMConfig().resolve_name(None) == ""

    monkeypatch.delenv("SWITCHBOARD_FUNCTIONAL_KEY", raising=False)
    assert key_source(config, "base_one") == "none"
    assert resolve_api_key(config, "base_one") is None
    monkeypatch.setenv("SWITCHBOARD_FUNCTIONAL_KEY", "env-secret")
    assert key_source(config, "base_one") == "env"
    assert resolve_api_key(config, "base_one") == "env-secret"


def test_runtime_settings_defaults_and_validation(tmp_path: Path) -> None:
    defaults = load_runtime_settings(tmp_path)
    assert defaults.audit.enabled is True
    assert defaults.history.enabled is False
    assert defaults.scheduler.enabled is False
    assert defaults.server.bind == "127.0.0.1"
    assert defaults.state_refresh.mode == "poll"
    assert ServerSettings(bind="127.0.0.1").is_loopback
    assert ServerSettings(bind="::1").is_loopback
    assert ServerSettings(bind="localhost").is_loopback
    assert not ServerSettings(bind="0.0.0.0").is_loopback

    path = tmp_path / "runtime.yaml"
    path.write_text("unknown_key: 1\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_runtime_settings(tmp_path)

    path.write_text("state_refresh: {interval_s: 0.01}\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_runtime_settings(tmp_path)

    path.write_text("scheduler: {timezone: Mars/Olympus}\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_runtime_settings(tmp_path)

    path.write_text(
        "state_refresh: {mode: pull, interval_s: 2.0}\n"
        "server: {bind: 0.0.0.0, port: 9000}\n",
        encoding="utf-8",
    )
    loaded = load_runtime_settings(tmp_path)
    assert loaded.state_refresh.mode == "pull"
    assert loaded.state_refresh.interval_s == 2.0
    assert loaded.server.port == 9000
    assert not loaded.server.is_loopback


def test_audit_record_roundtrip_and_read_jsonl_tolerance(tmp_path: Path) -> None:
    record = AuditRecord(
        command_id="evt-1",
        actor="system:reload",
        kind="event",
        status=ReceiptStatus.EVENT,
        event="policy_reload",
        event_data={"rules": 2, "ratio": float("nan")},
    )
    line = record.to_jsonl()
    assert "\n" not in line
    parsed = AuditRecord.from_jsonl(line)
    assert parsed.kind == "event"
    assert parsed.event == "policy_reload"
    assert parsed.event_data == {"rules": 2, "ratio": None}

    legacy = json.loads(record.to_jsonl())
    legacy.update(
        {
            "kind": "command",
            "status": "applied",
            "event": "",
            "event_data": {},
            "ts": "2026-12-17T08:00:00",
        }
    )
    path = tmp_path / "audit.jsonl"
    path.write_text(
        "\n".join(
            [
                line,
                "",
                "not-json",
                json.dumps(legacy, ensure_ascii=False),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    records, problems = read_jsonl(path)
    assert len(records) == 2
    assert len(problems) == 1 and "第 3 行" in problems[0]
    legacy_record = next(item for item in records if item.kind == "command")
    assert legacy_record.ts.tzinfo is UTC
    assert legacy_record.status is ReceiptStatus.APPLIED


def test_openai_build_messages_translates_blocks_and_own_messages() -> None:
    llm = OpenAICompatLLM(
        base_url="https://example.invalid/v1", model="m", client=object()
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "请查"},
                {"type": "tool_result", "tool_use_id": "t1", "content": {"ok": True}},
                {
                    "type": "tool_result",
                    "tool_use_id": "t2",
                    "content": "boom",
                    "is_error": True,
                },
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "内部思考"},
                {"type": "text", "text": "好"},
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "set_switch",
                    "input": {"target": "light", "on": True},
                },
            ],
        },
        {"role": "user", "content": "普通文本"},
        {
            "role": "assistant",
            "content": [
                {"_openai_message": True, "role": "assistant", "content": "", "tool_calls": None}
            ],
        },
    ]
    built = llm._build_messages("sys", messages)
    assert built[0] == {"role": "system", "content": "sys"}
    assert built[1] == {"role": "tool", "tool_call_id": "t1", "content": '{"ok": true}'}
    assert built[2] == {"role": "tool", "tool_call_id": "t2", "content": "[error] boom"}
    assert built[3] == {"role": "user", "content": "请查"}
    assistant = built[4]
    assert assistant["role"] == "assistant" and assistant["content"] == "好"
    call = assistant["tool_calls"][0]
    assert call["id"] == "t1" and call["type"] == "function"
    assert call["function"]["name"] == "set_switch"
    assert json.loads(call["function"]["arguments"]) == {
        "target": "light",
        "on": True,
    }
    assert "思考" not in json.dumps(assistant, ensure_ascii=False)
    assert built[5] == {"role": "user", "content": "普通文本"}
    assert built[6] == {"role": "assistant", "content": ""}


def test_openai_payload_flags_and_tool_conversion() -> None:
    disabled = OpenAICompatLLM(
        base_url="https://example.invalid/v1/",
        model="m",
        client=object(),
        supports_tools=False,
        supports_tool_choice=False,
        strict_tools=True,
        max_tokens_field="max_completion_tokens",
        max_tokens=123,
        temperature=0.2,
        system_role="user",
    )
    tools = [{"name": "skill", "description": "d", "input_schema": {"type": "object"}}]
    payload = disabled._payload("sys", [{"role": "user", "content": "hi"}], tools)
    assert payload["max_completion_tokens"] == 123
    assert payload["temperature"] == 0.2
    assert "tools" not in payload and "tool_choice" not in payload
    assert payload["messages"][0] == {"role": "user", "content": "sys"}

    enabled = OpenAICompatLLM(
        base_url="https://example.invalid/v1",
        model="m",
        client=object(),
        supports_tools=True,
        supports_tool_choice=False,
        strict_tools=True,
    )
    converted = [
        {"type": "function", "function": {"name": "already", "parameters": {}}}
    ]
    payload2 = enabled._payload("", [], [*tools, *converted])
    assert "tool_choice" not in payload2
    assert "temperature" not in payload2
    functions = [tool["function"] for tool in payload2["tools"]]
    assert functions[0]["strict"] is True
    assert functions[1]["name"] == "already"


async def test_openai_complete_error_shapes_and_content_list() -> None:
    async def get_error(responses: list[httpx.Response]) -> tuple[Any, int]:
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return responses.pop(0)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        llm = OpenAICompatLLM(
            base_url="https://example.invalid/v1",
            model="m",
            client=client,
            max_retries=0,
        )
        try:
            with pytest.raises(LLMError) as excinfo:
                await llm.complete(
                    system="sys", messages=[{"role": "user", "content": "hi"}], tools=[]
                )
            return excinfo.value, calls["n"]
        finally:
            await client.aclose()

    cases = [
        (httpx.Response(200, content=b"not-json"), "不是 JSON"),
        (httpx.Response(200, json=[1, 2]), "响应形状"),
        (httpx.Response(200, json={"error": "bad", "choices": []}), "返回错误"),
        (httpx.Response(200, json={"choices": []}), "没有 choices"),
        (httpx.Response(400, text="bad request body"), "HTTP 400"),
    ]
    for response, message in cases:
        error, calls = await get_error([response])
        assert message in str(error)
        assert calls == 1

    def content_list(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "a"},
                                {"type": "text", "text": "b"},
                            ],
                        },
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(content_list))
    try:
        llm = OpenAICompatLLM(
            base_url="https://example.invalid/v1", model="m", client=client
        )
        turn = await llm.complete(
            system="", messages=[{"role": "user", "content": "hi"}], tools=[]
        )
        assert turn.text == "ab"
        assert turn.stop_reason == "end_turn"
    finally:
        await client.aclose()


def test_openai_tool_call_argument_parsing_errors() -> None:
    llm = OpenAICompatLLM(
        base_url="https://example.invalid/v1", model="m", client=object()
    )
    calls = llm._tool_calls_of(
        {
            "tool_calls": [
                {"id": "c1", "function": {"name": "a", "arguments": '{"x": 1}'}},
                {"id": "c2", "function": {"name": "b", "arguments": "{bad"}},
                {"id": "c3", "function": {"name": "c", "arguments": "[1, 2]"}},
                {"id": "c4", "function": {"name": "d", "arguments": ""}},
                {"id": "c5", "function": {"name": "e"}},
            ]
        }
    )
    assert calls[0].id == "c1" and calls[0].arguments == {"x": 1}
    assert calls[0].arguments_error is None
    assert calls[1].arguments == {} and calls[1].arguments_error is not None
    assert calls[2].arguments == {} and calls[2].arguments_error is not None
    assert calls[3].arguments == {} and calls[3].arguments_error is None
    assert calls[4].arguments == {} and calls[4].arguments_error is None

