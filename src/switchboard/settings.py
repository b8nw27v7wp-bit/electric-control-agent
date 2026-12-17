"""运行时设置：模型厂商、状态刷新、审计、Web 服务。

和设备档案分开，因为它们的变更频率与责任方不同：
- `config/devices/*.yaml` 描述现场硬件，现场工程师维护；
- `config/llm.yaml` / `config/runtime.yaml` 描述运行环境，部署者维护。

约定：
- 密钥**只**从环境变量读（`api_key_env` 指向变量名），配置文件和仓库里不出现明文。
- 设置界面写入的覆盖项与明文 key 统一落在 `llm.local.yaml`：它是**本地覆盖层**
  （已 gitignore），字段级覆盖 `llm.yaml`；`api_key` 环境变量优先于它。
  `llm.yaml` 保持人工维护，界面不回写它，避免 pyyaml 重排/丢注释。
- 文件缺失时返回空配置（没有 provider），由调用方在需要模型时报错；
  设备侧 selftest 不依赖模型配置。
- 非法配置在装载期抛 `SettingsError`，不要等到第一次调用模型才炸。
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from switchboard.errors import SettingsError
from switchboard.secrets import secret_store

LLM_FILENAME = "llm.yaml"
#: 设置界面生成的本地覆盖层（含可选明文 key）。不进版本库。
LOCAL_LLM_FILENAME = "llm.local.yaml"
RUNTIME_FILENAME = "runtime.yaml"

#: 设置界面允许编辑并写入 `llm.local.yaml` 的字段。白名单式：未知键直接拒绝，
#: 免得手误把内部字段写穿（`api_key` 不走这里，单独处理）。
EDITABLE_PROVIDER_FIELDS = frozenset(
    {
        "kind",
        "model",
        "base_url",
        "api_key_env",
        "supports_tools",
        "supports_tool_choice",
        "strict_tools",
        "system_role",
        "max_tokens_field",
        "extra_headers",
        "max_tokens",
        "temperature",
        "timeout_s",
        "effort",
    }
)


# --------------------------------------------------------------------------- #
# 模型
# --------------------------------------------------------------------------- #


class ProviderConfig(BaseModel):
    """一个模型提供方。`kind` 决定用哪个适配器。"""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    kind: Literal["anthropic", "openai_compat"] = "openai_compat"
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
        if not self.model:
            raise ValueError("provider 必须提供 model")
        if self.kind == "openai_compat" and not self.base_url:
            raise ValueError("openai_compat 必须提供 base_url（含 /v1）")
        return self


class LLMConfig(BaseModel):
    """`config/llm.yaml` + `config/llm.local.yaml` 合并后的模型配置。"""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    #: 空字符串只在「一个 provider 都没有」时合法；调用模型前必须配置。
    default: str = ""
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    #: 来自 `llm.local.yaml` 的明文密钥，只在进程内用于发请求。
    #: `exclude=True` + `repr=False`：`model_dump()` 与日志都不会带出它。
    #: 取值一律走 `resolve_api_key()`（环境变量优先），不要直接读这个字典。
    api_keys: dict[str, str] = Field(default_factory=dict, repr=False, exclude=True)

    @model_validator(mode="after")
    def _check(self) -> LLMConfig:
        if not self.providers:
            if self.default:
                raise ValueError("providers 为空时 default 必须为空")
            return self
        if not self.default:
            raise ValueError("必须指定 default provider")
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
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    mode: Literal["pull", "poll"] = "poll"
    interval_s: float = Field(default=1.0, gt=0.05)
    max_consecutive_errors: int = Field(default=3, ge=1)


class AuditSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    enabled: bool = True
    path: str = "audit/audit.jsonl"
    rotate_mb: float = Field(default=32.0, gt=0)
    keep: int = Field(default=10, ge=1)


class HistorySettings(BaseModel):
    """对话记录与用电历史的持久化。

    默认关闭：测试与库调用不应因为装配 Runtime 就写盘；随仓库发布的
    `runtime.yaml` 显式打开。路径语义与 `audit.path` 一致——相对路径以配置
    目录的上一级（项目根）为基准。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    enabled: bool = False
    dir: str = Field(default="history", min_length=1)
    #: 后台采样间隔。采样越密，图表越细，磁盘写入越多。
    sample_interval_s: float = Field(default=5.0, ge=0.2)
    #: 对话记录保留的会话数；超出后删除最久未更新的。
    chat_keep: int = Field(default=100, ge=1)
    #: 用电采样按天分片保留的天数。
    retention_days: int = Field(default=30, ge=1)


class SchedulerSettings(BaseModel):
    """定时任务运行参数（`runtime.yaml` 的 `scheduler` 段）。

    只有启用调度器的运行时（`switchboard serve`）才开始执行任务；任务表独立落
    SQLite，不依赖使用历史是否开启。待执行任务必须由人显式批准，批准后到点按
    保存的 Skill 参数执行，不调用 LLM。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    enabled: bool = False
    path: str = Field(default="schedules/schedules.db", min_length=1)
    timezone: str = "Asia/Shanghai"
    poll_interval_s: float = Field(default=5.0, ge=0.2, le=300)
    #: 服务停机错过计划时刻后，在宽限期内启动时补跑一次；超过则只记错过。
    default_catch_up_grace_s: int = Field(default=1800, ge=0, le=86400)
    #: 任务授权有效期上限；到期后任务不再执行，需要重新批准。
    approval_ttl_days: int = Field(default=30, ge=1, le=365)
    #: `serve` 启动时按 `weather.yaml` 的 `auto_plan` 幂等规划一条待批准的天气调温
    #: 任务（绝不自动批准）。默认关闭，需与 `weather.yaml` 的 `auto_plan.enabled`
    #: 同时为真才生效；测试与嵌入运行不会产生调度库副作用。
    auto_plan_weather: bool = False

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"未知时区 {value!r}") from exc
        return value


class ServerSettings(BaseModel):
    """Web 服务。默认只监听本机，个人开箱即用。

    一旦 bind 不是回环地址，启动时必须提供 token，否则拒绝启动——
    这是刻意的 fail-closed，避免“以为只在本机，其实暴露到局域网”。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    bind: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    token_env: str = "SWITCHBOARD_TOKEN"

    @property
    def is_loopback(self) -> bool:
        return self.bind in {"127.0.0.1", "::1", "localhost"}


class EstopStateSettings(BaseModel):
    """跨进程共享急停状态（`estop_state.db`）。

    默认启用且独立于 `scheduler.enabled`：即使调度器关闭，`switchboard stop`
    与运行中的 `serve` 也必须共享同一个急停闩锁/代次。`path` 为空时沿用调度
    库同目录的 `estop_state.db`（即 `scheduler.path` 所在目录）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    enabled: bool = True
    path: str = ""


class RuntimeSettings(BaseModel):
    """`config/runtime.yaml` 的模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    state_refresh: StateRefreshSettings = Field(default_factory=StateRefreshSettings)
    audit: AuditSettings = Field(default_factory=AuditSettings)
    history: HistorySettings = Field(default_factory=HistorySettings)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)
    server: ServerSettings = Field(default_factory=ServerSettings)
    estop_state: EstopStateSettings = Field(default_factory=EstopStateSettings)


# --------------------------------------------------------------------------- #
# 装载
# --------------------------------------------------------------------------- #


def format_validation_error(exc: BaseException) -> str:
    """把校验异常格式化成**不含原始输入**的可回显文本。

    契约：pydantic 默认 `str(ValidationError)` 会打印 `input_value={...}`，
    里面可能带回 `extra_headers` 密钥或 `api_keys` 明文。设置界面、HTTP 响应
    与日志一律使用本函数，只保留字段位置与错误消息（不序列化 input/url/ctx）。
    非 ValidationError 只返回异常类型名，避免把任意内部对象文本带出去。
    """
    if not isinstance(exc, ValidationError):
        return type(exc).__name__
    parts: list[str] = []
    for error in exc.errors(
        include_url=False, include_input=False, include_context=False
    ):
        loc = ".".join(str(item) for item in error.get("loc", ()))
        msg = str(error.get("msg", "")).strip()
        parts.append(f"{loc}: {msg}" if loc else msg)
    text = "; ".join(parts) or "配置不合法"
    return text[:1000]


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError, OSError) as exc:
        raise SettingsError(f"{path.name} 读取或解析失败: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SettingsError(f"{path.name} 顶层必须是映射（mapping）")
    return raw


def _providers_mapping(raw: dict[str, Any], source: str) -> dict[str, Any]:
    """取 `providers` 段并确认它是映射；格式不对统一抛 SettingsError。"""
    providers = raw.get("providers")
    if providers is None:
        return {}
    if not isinstance(providers, dict):
        raise SettingsError(f"{source}: providers 必须是映射")
    return providers


def list_provider_origins(config_dir: str | Path) -> dict[str, Literal["base", "local", "both"]]:
    """每个 provider 的定义来源：基线、本地覆盖，还是两者都有。

    设置界面用它决定能否删除（只有纯 local 的才能删）。
    """
    root = Path(config_dir)
    base_path = root / LLM_FILENAME
    base: dict[str, Any] = _read_yaml(base_path) if base_path.exists() else {}
    local = _read_local_raw(config_dir)
    base_names = set(_providers_mapping(base, LLM_FILENAME))
    local_names = set(_providers_mapping(local, LOCAL_LLM_FILENAME))
    origins: dict[str, Literal["base", "local", "both"]] = {}
    for name in base_names | local_names:
        if name in base_names and name in local_names:
            origins[name] = "both"
        elif name in base_names:
            origins[name] = "base"
        else:
            origins[name] = "local"
    return origins


def local_settings_path(config_dir: str | Path) -> Path:
    """设置界面的覆盖层路径。调用方拿它做提示与备份，不要直接读里面的 key。"""
    return Path(config_dir) / LOCAL_LLM_FILENAME


def _merge_llm(
    base: dict[str, Any], local: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    """字段级合并 `llm.yaml` 与本地覆盖层，返回 (合并后配置, 明文密钥表)。"""
    if not local:
        return base, {}

    local_providers = _providers_mapping(local, LOCAL_LLM_FILENAME)
    base_providers = _providers_mapping(base, LLM_FILENAME)

    providers: dict[str, Any] = dict(base_providers)
    api_keys: dict[str, str] = {}
    for name, overlay in local_providers.items():
        if not isinstance(overlay, dict):
            raise SettingsError(f"{LOCAL_LLM_FILENAME}: providers.{name} 必须是映射")
        existing = providers.get(name)
        if existing is not None and not isinstance(existing, dict):
            raise SettingsError(f"{LLM_FILENAME}: providers.{name} 必须是映射")
        current: dict[str, Any] = dict(existing or {})
        for field_name, value in overlay.items():
            if field_name == "api_key":
                if isinstance(value, str) and value.strip():
                    api_keys[name] = value.strip()
                continue
            if field_name not in EDITABLE_PROVIDER_FIELDS:
                raise SettingsError(
                    f"{LOCAL_LLM_FILENAME}: providers.{name}.{field_name} 不是可编辑字段"
                )
            current[field_name] = value
        providers[name] = current

    merged: dict[str, Any] = dict(base)
    merged["providers"] = providers
    if local.get("default"):
        merged["default"] = local["default"]
    return merged, api_keys


def load_llm_config(config_dir: str | Path) -> LLMConfig:
    """装载模型配置：`llm.yaml` 是基线，`llm.local.yaml` 按字段覆盖。

    两个文件都不存在时返回空配置（没有 provider）；`build_llm` 会给明确报错。
    """
    root = Path(config_dir)
    base_path = root / LLM_FILENAME
    local_path = root / LOCAL_LLM_FILENAME

    base: dict[str, Any] = _read_yaml(base_path) if base_path.exists() else {}
    local: dict[str, Any] = _read_yaml(local_path) if local_path.exists() else {}

    merged, api_keys = _merge_llm(base, local)
    try:
        return LLMConfig.model_validate({**merged, "api_keys": api_keys})
    except ValidationError as exc:
        where = LOCAL_LLM_FILENAME if local else LLM_FILENAME
        raise SettingsError(f"{where} 非法: {format_validation_error(exc)}") from None
    except Exception as exc:
        where = LOCAL_LLM_FILENAME if local else LLM_FILENAME
        raise SettingsError(f"{where} 非法: {format_validation_error(exc)}") from None


def resolve_api_key(config: LLMConfig, name: str) -> str | None:
    """取实际生效的密钥：环境变量 → 系统凭据库 → 本地文件里的明文（降级）。

    返回值**只**用于发请求，不要放进 API 响应、日志或异常文本。
    """
    spec = config.providers[name]
    env_key = os.environ.get(spec.api_key_env, "").strip()
    if env_key:
        return env_key
    stored = secret_store().get(name)
    if stored:
        return stored
    return config.api_keys.get(name) or None


def key_source(config: LLMConfig, name: str) -> Literal["env", "keyring", "file", "none"]:
    """密钥来源，供设置界面显示「已设置」而不回显明文。

    `file` 是降级状态：系统凭据库不可用时，key 只能躺在 `llm.local.yaml` 里。
    """
    spec = config.providers[name]
    if os.environ.get(spec.api_key_env, "").strip():
        return "env"
    if secret_store().get(name):
        return "keyring"
    if config.api_keys.get(name):
        return "file"
    return "none"


def _dump_local(local: dict[str, Any]) -> str:
    header = (
        "# switchboard 本地模型覆盖 —— 设置界面生成，请勿提交到版本库。\n"
        "# 这里只放与 llm.yaml 不同的非密字段；密钥优先存系统凭据库，\n"
        "# 仅当凭据库不可用时才降级为这里的 api_key 明文（此时同名的环境变量仍然优先）。\n"
    )
    body = yaml.safe_dump(local, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return header + body


def _write_local(config_dir: str | Path, local: dict[str, Any]) -> None:
    """原子写本地覆盖层；内容为空时删掉文件，避免留下空壳。"""
    path = local_settings_path(config_dir)
    if not local.get("providers") and not local.get("default"):
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(_dump_local(local), encoding="utf-8")
    # Windows 上 chmod 只影响只读位，做不到真正的 0600；尽力而为，不因失败中断。
    with contextlib.suppress(OSError):
        tmp.chmod(0o600)
    os.replace(tmp, path)


def _validate_local(config_dir: str | Path, local: dict[str, Any]) -> None:
    """只做校验、不写文件：失败抛 SettingsError，供凭据库变更前预演。"""
    root = Path(config_dir)
    base_path = root / LLM_FILENAME
    base: dict[str, Any] = _read_yaml(base_path) if base_path.exists() else {}
    try:
        merged, api_keys = _merge_llm(base, local)
        LLMConfig.model_validate({**merged, "api_keys": api_keys})
    except SettingsError:
        raise
    except Exception as exc:
        raise SettingsError(
            f"配置未通过校验，未写入: {format_validation_error(exc)}"
        ) from None


def _commit_local(config_dir: str | Path, local: dict[str, Any]) -> LLMConfig:
    """写前校验 → 原子写 → 回读校验；回读失败则恢复旧文件内容。

    与设备写入同一条纪律：改配置也要能证实结果，不能「写进去就算成功」。
    """
    _validate_local(config_dir, local)

    path = local_settings_path(config_dir)
    previous = path.read_text(encoding="utf-8") if path.exists() else None

    _write_local(config_dir, local)
    try:
        return load_llm_config(config_dir)
    except SettingsError:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(previous, encoding="utf-8")
        raise


def _read_local_raw(config_dir: str | Path) -> dict[str, Any]:
    path = local_settings_path(config_dir)
    return _read_yaml(path) if path.exists() else {}


def _check_provider_name(name: str) -> None:
    if not name or not name.replace("_", "").replace("-", "").isalnum():
        raise SettingsError(f"provider 名 {name!r} 不合法：只允许字母、数字、下划线与连字符")


def save_provider(
    config_dir: str | Path,
    name: str,
    patch: dict[str, Any],
    *,
    api_key: str | None = None,
) -> LLMConfig:
    """写入单个 provider 的覆盖项（含可选 key），返回重新装载后的配置。

    契约：
    - `patch` 只接受 `EDITABLE_PROVIDER_FIELDS` 里的键，未知键抛 `SettingsError`。
    - `api_key=None` 表示「不改动」；空字符串表示「清除」；其它值原样保存。
    - 保存前后各校验一次；失败不落盘，已落盘则回滚。
    """
    _check_provider_name(name)
    unknown = set(patch) - EDITABLE_PROVIDER_FIELDS
    if unknown:
        raise SettingsError(f"不可编辑的字段: {', '.join(sorted(unknown))}")

    local = _read_local_raw(config_dir)
    providers = dict(_providers_mapping(local, LOCAL_LLM_FILENAME))
    existing_overlay = providers.get(name)
    if existing_overlay is not None and not isinstance(existing_overlay, dict):
        raise SettingsError(f"{LOCAL_LLM_FILENAME}: providers.{name} 必须是映射")
    overlay: dict[str, Any] = dict(existing_overlay or {})
    overlay.update(patch)

    store = secret_store()
    key_op: tuple[str, str] | None = None
    if api_key is not None:
        value = api_key.strip()
        if store.kind == "keyring":
            # 凭据库可用时明文绝不落文件；先记录操作，等配置校验通过再执行。
            overlay.pop("api_key", None)
            key_op = ("set", value) if value else ("delete", "")
        elif value:
            overlay["api_key"] = value
        else:
            overlay.pop("api_key", None)
    providers[name] = overlay
    # 只改了密钥时覆盖项会是空壳（`providers.deepseek: {}`），没意义，清掉
    if not overlay:
        providers.pop(name, None)
    if providers:
        local["providers"] = providers
    else:
        local.pop("providers", None)

    # 1) 先预校验：配置非法时绝不动凭据库，也不写文件
    _validate_local(config_dir, local)

    # 2) 配置合法后才改凭据库；落盘失败时恢复原密钥
    previous_key: str | None = None
    if key_op is not None:
        previous_key = store.get(name)
        if key_op[0] == "set":
            store.set(name, key_op[1])
        else:
            store.delete(name)
    try:
        return _commit_local(config_dir, local)
    except Exception:
        if key_op is not None:
            with contextlib.suppress(Exception):
                if previous_key is None:
                    store.delete(name)
                else:
                    store.set(name, previous_key)
        raise


def migrate_plaintext_keys(config_dir: str | Path) -> list[str]:
    """把 `llm.local.yaml` 里的明文密钥迁进系统凭据库并删除明文字段。

    这是给「先用了降级存法、后来装上 keyring」的场景准备的；凭据库不可用时
    什么都不做（返回空列表），明文保持原样，界面会继续标 `file`。
    返回迁移过的 provider 名，供启动日志说明发生了什么。
    """
    store = secret_store()
    if store.kind != "keyring":
        return []

    local = _read_local_raw(config_dir)
    providers = local.get("providers") or {}
    if not isinstance(providers, dict):
        return []

    moved: list[str] = []
    for provider_name, overlay in providers.items():
        if not isinstance(overlay, dict):
            continue
        value = overlay.get("api_key")
        if isinstance(value, str) and value.strip():
            store.set(provider_name, value.strip())
            overlay.pop("api_key", None)
            moved.append(provider_name)
    if moved:
        _commit_local(config_dir, local)
    return moved


def delete_provider(config_dir: str | Path, name: str) -> LLMConfig:
    """删除覆盖层里的 provider。

    基线 `llm.yaml` 里定义的 provider 不能从界面删除——那会让「删掉」看起来生效、
    重启后又复活。要下线基线项，改 `llm.yaml`。
    """
    root = Path(config_dir)
    base_path = root / LLM_FILENAME
    base: dict[str, Any] = _read_yaml(base_path) if base_path.exists() else {}
    if name in _providers_mapping(base, LLM_FILENAME):
        raise SettingsError(
            f"{name!r} 定义在 {LLM_FILENAME} 基线上，界面无法删除；请编辑该文件"
        )

    local = _read_local_raw(config_dir)
    providers = dict(_providers_mapping(local, LOCAL_LLM_FILENAME))
    if name not in providers:
        raise SettingsError(f"没有可删除的 provider {name!r}")
    providers.pop(name)
    if providers:
        local["providers"] = providers
    else:
        local.pop("providers", None)
    if local.get("default") == name:
        local.pop("default", None)

    # 校验删除后的配置仍然合法；失败时既不改文件也不删凭据库
    _validate_local(config_dir, local)

    store = secret_store()
    removed_key: str | None = None
    if store.kind == "keyring":
        removed_key = store.get(name)
        store.delete(name)
    try:
        return _commit_local(config_dir, local)
    except Exception:
        if store.kind == "keyring" and removed_key is not None:
            with contextlib.suppress(Exception):
                store.set(name, removed_key)
        raise


def save_default(config_dir: str | Path, name: str) -> LLMConfig:
    """把 `name` 设为默认 provider（写进覆盖层，不改 `llm.yaml`）。"""
    config = load_llm_config(config_dir)
    if name not in config.providers:
        known = "、".join(sorted(config.providers))
        raise SettingsError(f"没有 provider {name!r}；已配置: {known}")
    local = _read_local_raw(config_dir)
    local["default"] = name
    return _commit_local(config_dir, local)


def load_runtime_settings(config_dir: str | Path) -> RuntimeSettings:
    """装载运行时配置。文件缺失时使用保守默认（poll 1s、本机 Web、审计落盘）。"""
    path = Path(config_dir) / RUNTIME_FILENAME
    if not path.exists():
        return RuntimeSettings()
    try:
        return RuntimeSettings.model_validate(_read_yaml(path))
    except SettingsError:
        raise
    except Exception as exc:
        raise SettingsError(
            f"{RUNTIME_FILENAME} 非法: {format_validation_error(exc)}"
        ) from None
