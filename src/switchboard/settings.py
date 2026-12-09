"""运行时设置：模型厂商、状态刷新、审计、Web 服务。

和设备档案分开，因为它们的变更频率与责任方不同：
- `config/devices/*.yaml` 描述现场硬件，现场工程师维护；
- `config/llm.yaml` / `config/runtime.yaml` 描述运行环境，部署者维护。

约定：
- 密钥**只**从环境变量读（`api_key_env` 指向变量名），配置文件和仓库里不出现明文。
- 文件缺失时返回安全的默认值，让 `switchboard selftest` 与离线演示开箱即用。
- 非法配置在装载期抛 `SettingsError`，不要等到第一次调用模型才炸。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from switchboard.errors import SettingsError

LLM_FILENAME = "llm.yaml"
RUNTIME_FILENAME = "runtime.yaml"


# --------------------------------------------------------------------------- #
# 模型
# --------------------------------------------------------------------------- #


class ProviderConfig(BaseModel):
    """一个模型提供方。`kind` 决定用哪个适配器。"""

    model_config = ConfigDict(frozen=True)

    kind: Literal["echo", "anthropic", "openai_compat"] = "openai_compat"
    model: str = ""

    # --- OpenAI 兼容 ---
    base_url: str | None = Field(
        default=None,
        description="包含版本段，如 https://api.deepseek.com/v1；不含 /chat/completions",
    )
    api_key_env: str = "OPENAI_API_KEY"
    supports_tools: bool = True
    supports_tool_choice: bool = True
    strict_tools: bool = Field(
        default=False,
        description="是否发送 function.strict；多数第三方网关不支持",
    )
    system_role: Literal["system", "user"] = Field(
        default="system",
        description="少数推理模型不接受 system 角色，可退化成 user 前缀",
    )
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    extra_headers: dict[str, str] = Field(default_factory=dict)

    # --- 公共 ---
    max_tokens: int = Field(default=4000, gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    timeout_s: float = Field(default=60.0, gt=0)

    # --- Anthropic 原生 ---
    effort: str = "medium"

    @model_validator(mode="after")
    def _check(self) -> ProviderConfig:
        if self.kind == "echo":
            return self
        if not self.model:
            raise ValueError("非 echo 的 provider 必须提供 model")
        if self.kind == "openai_compat" and not self.base_url:
            raise ValueError("openai_compat 必须提供 base_url（含 /v1）")
        return self


class LLMConfig(BaseModel):
    """`config/llm.yaml` 的模型。"""

    model_config = ConfigDict(frozen=True)

    default: str = "echo"
    providers: dict[str, ProviderConfig] = Field(
        default_factory=lambda: {"echo": ProviderConfig(kind="echo", model="echo")}
    )

    @model_validator(mode="after")
    def _check(self) -> LLMConfig:
        if not self.providers:
            raise ValueError("providers 不能为空")
        if self.default not in self.providers:
            known = "、".join(sorted(self.providers))
            raise ValueError(f"default={self.default!r} 未在 providers 中定义；已配置: {known}")
        return self

    def provider(self, name: str) -> ProviderConfig:
        try:
            return self.providers[name]
        except KeyError:
            known = "、".join(sorted(self.providers)) or "（无）"
            raise SettingsError(f"没有 provider {name!r}；已配置: {known}") from None

    def resolve_name(self, name: str | None) -> str:
        return name or self.default


# --------------------------------------------------------------------------- #
# 运行时
# --------------------------------------------------------------------------- #


class StateRefreshSettings(BaseModel):
    """影子状态刷新。

    `poll` 由后台任务周期刷新，Web 状态区与互锁条件点保持新鲜；
    `pull` 保持旧行为，只在读写发生时更新。

    点数超过 `max_full_poll_points` 时不再全量刷新，只刷互锁条件点与可写点
    （见 `config.build_runtime`）；被跳过的点按 `stale_after` 自然判陈旧。
    """

    model_config = ConfigDict(frozen=True)

    mode: Literal["pull", "poll"] = "poll"
    interval_s: float = Field(default=1.0, gt=0.05)
    max_consecutive_errors: int = Field(default=3, ge=1)
    max_full_poll_points: int = Field(
        default=200,
        ge=1,
        description="全量轮询的点数上限；超过后只刷新互锁条件点与可写点",
    )


class AuditSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = True
    path: str = "audit/audit.jsonl"
    rotate_mb: float = Field(default=32.0, gt=0)
    keep: int = Field(default=10, ge=1)


class ServerSettings(BaseModel):
    """Web 服务。默认只监听本机，个人开箱即用。

    一旦 bind 不是回环地址，启动时必须提供 token，否则拒绝启动——
    这是刻意的 fail-closed，避免“以为只在本机，其实暴露到局域网”。
    """

    model_config = ConfigDict(frozen=True)

    bind: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    token_env: str = "SWITCHBOARD_TOKEN"

    @property
    def is_loopback(self) -> bool:
        return self.bind in {"127.0.0.1", "::1", "localhost"}


class RuntimeSettings(BaseModel):
    """`config/runtime.yaml` 的模型。"""

    model_config = ConfigDict(frozen=True)

    state_refresh: StateRefreshSettings = Field(default_factory=StateRefreshSettings)
    audit: AuditSettings = Field(default_factory=AuditSettings)
    server: ServerSettings = Field(default_factory=ServerSettings)


# --------------------------------------------------------------------------- #
# 装载
# --------------------------------------------------------------------------- #


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise SettingsError(f"{path.name} YAML 解析失败: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SettingsError(f"{path.name} 顶层必须是映射（mapping）")
    return raw


def load_llm_config(config_dir: str | Path) -> LLMConfig:
    """装载模型配置。文件缺失时返回仅含 echo 的默认配置。"""
    path = Path(config_dir) / LLM_FILENAME
    if not path.exists():
        return LLMConfig()
    try:
        return LLMConfig.model_validate(_read_yaml(path))
    except Exception as exc:
        raise SettingsError(f"{LLM_FILENAME} 非法: {exc}") from exc


def load_runtime_settings(config_dir: str | Path) -> RuntimeSettings:
    """装载运行时配置。文件缺失时使用保守默认（poll 1s、本机 Web、审计落盘）。"""
    path = Path(config_dir) / RUNTIME_FILENAME
    if not path.exists():
        return RuntimeSettings()
    try:
        return RuntimeSettings.model_validate(_read_yaml(path))
    except Exception as exc:
        raise SettingsError(f"{RUNTIME_FILENAME} 非法: {exc}") from exc
