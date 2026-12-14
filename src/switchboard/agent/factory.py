"""按配置构造 LLM 客户端。

`agent/loop.py` 只依赖 `LLMClient` 协议；这里负责把 `llm.yaml` 里的 provider
翻译成具体适配器。新增厂商 = 新增一个 kind + 一个适配器，循环不改。
"""

from __future__ import annotations

from switchboard.agent.llm import AnthropicLLM, LLMClient
from switchboard.agent.openai_compat import OpenAICompatLLM
from switchboard.errors import SettingsError
from switchboard.settings import LLMConfig, ProviderConfig, resolve_api_key


def build_llm(
    config: LLMConfig,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> LLMClient:
    """构造客户端。`provider` 缺省用 `llm.yaml` 的 default。

    密钥按 `resolve_api_key()` 取：环境变量优先，其次本地覆盖层里的值。
    """
    name = config.resolve_name(provider)
    if not name:
        raise SettingsError(
            "没有配置任何模型 provider；请在 config/llm.yaml 定义并设置 "
            "default，或运行 `switchboard models` 查看当前配置"
        )
    spec = config.provider(name)
    return _build_one(spec, model or spec.model, resolve_api_key(config, name))


def _build_one(spec: ProviderConfig, model: str, api_key: str | None) -> LLMClient:
    if spec.kind == "anthropic":
        return AnthropicLLM(
            model=model,
            effort=spec.effort,
            max_tokens=spec.max_tokens,
            timeout_s=spec.timeout_s,
            api_key=api_key,
        )
    if spec.kind == "openai_compat":
        return OpenAICompatLLM(
            base_url=spec.base_url or "",
            model=model,
            api_key_env=spec.api_key_env,
            api_key=api_key,
            max_tokens=spec.max_tokens,
            temperature=spec.temperature,
            timeout_s=spec.timeout_s,
            supports_tools=spec.supports_tools,
            supports_tool_choice=spec.supports_tool_choice,
            strict_tools=spec.strict_tools,
            system_role=spec.system_role,
            max_tokens_field=spec.max_tokens_field,
            extra_headers=spec.extra_headers,
        )
    raise SettingsError(f"未知 provider kind: {spec.kind}")


def build_one(
    spec: ProviderConfig, model: str | None = None, *, api_key: str | None = None
) -> LLMClient:
    """按单个 provider spec 构造客户端：设置界面的连通性探测用它，
    不需要先落盘成完整 `LLMConfig`。"""
    return _build_one(spec, model or spec.model, api_key)


def describe_llm(
    config: LLMConfig,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> str:
    """一行描述，CLI 启动时展示。不要在这里读取或打印 key 的值。"""
    name = config.resolve_name(provider)
    if not name:
        return "（未配置模型 provider）"
    spec = config.provider(name)
    resolved = model or spec.model
    detail = f"{name}/{resolved}（{spec.kind}"
    if spec.kind == "openai_compat" and spec.base_url:
        detail += f"，{spec.base_url}"
    return detail + "）"
