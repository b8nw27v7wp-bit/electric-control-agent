"""模型密钥的存放后端。

优先用**系统凭据库**：Windows Credential Manager / macOS Keychain /
Linux SecretService。不可用时退回 `config/llm.local.yaml` 的明文字段
（该文件已 gitignore，但同机其它进程能直接读，属于降级而非等价方案）。

为什么要有这一层：设置界面需要「填了就生效、重启还在」的入口，
而把明文 key 长期摊在项目目录里是弱点。凭据库由操作系统按用户会话加密保管，
默认位置更合适。

降级不静默：`settings.key_source()` 会把来源标成 `env` / `keyring` / `file` / `none`，
Web 设置界面与 `switchboard models` 都按它显示。

约定：
- 读失败（后端异常）当作「未设置」并记 warning，不打断请求；
- 写/删失败抛 `SecretStoreError`——用户明确要求存进凭据库时，
  静默改成明文写盘是最不该做的事。
"""

from __future__ import annotations

import logging
from typing import Protocol, runtime_checkable

from switchboard.errors import SecretStoreError

logger = logging.getLogger(__name__)

#: 凭据库里的服务名；条目形如 service=switchboard, account=llm:deepseek
SERVICE_NAME = "switchboard"


@runtime_checkable
class SecretStore(Protocol):
    """密钥存取后端。`kind` 决定界面显示的来源标签。"""

    #: "keyring" 表示真正的系统凭据库；"none" 表示没有可用后端（调用方回落文件）。
    kind: str

    def get(self, provider: str) -> str | None: ...

    def set(self, provider: str, value: str) -> None: ...

    def delete(self, provider: str) -> None: ...


class NullStore:
    """没有可用凭据库。读永远是 None，写直接失败，让调用方走文件降级。"""

    kind = "none"

    def get(self, provider: str) -> str | None:
        return None

    def set(self, provider: str, value: str) -> None:
        raise SecretStoreError("没有可用的系统凭据库")

    def delete(self, provider: str) -> None:
        return None


class KeyringStore:
    """`keyring` 包封装。每次操作都重新 import，避免模块级硬依赖。"""

    kind = "keyring"

    def __init__(self, service: str = SERVICE_NAME) -> None:
        self._service = service

    @staticmethod
    def _account(provider: str) -> str:
        return f"llm:{provider}"

    def get(self, provider: str) -> str | None:
        import keyring

        try:
            value = keyring.get_password(self._service, self._account(provider))
        except Exception as exc:  # noqa: BLE001 - 后端异常多种多样，统一降级为未设置
            logger.warning("读取系统凭据库失败（%s）：%s", provider, exc)
            return None
        return value or None

    def set(self, provider: str, value: str) -> None:
        import keyring

        try:
            keyring.set_password(self._service, self._account(provider), value)
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreError(f"写入系统凭据库失败：{exc}") from exc

    def delete(self, provider: str) -> None:
        import keyring
        from keyring.errors import PasswordDeleteError

        try:
            keyring.delete_password(self._service, self._account(provider))
        except PasswordDeleteError:
            return  # 本来就没有，视为成功
        except Exception as exc:  # noqa: BLE001
            raise SecretStoreError(f"删除系统凭据失败：{exc}") from exc


class MemoryStore:
    """测试替身：冒充凭据库（`kind="keyring"`），数据只在进程内。"""

    kind = "keyring"

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def get(self, provider: str) -> str | None:
        return self.data.get(provider)

    def set(self, provider: str, value: str) -> None:
        self.data[provider] = value

    def delete(self, provider: str) -> None:
        self.data.pop(provider, None)


_store: SecretStore | None = None


def _build_store() -> SecretStore:
    try:
        import keyring
        from keyring.backends import fail
    except Exception:  # noqa: BLE001 - 未安装 keyring 属于正常情况
        logger.info(
            "未安装 keyring：密钥将存到 llm.local.yaml 明文（pip install keyring 可启用凭据库）"
        )
        return NullStore()

    try:
        backend = keyring.get_keyring()
    except Exception as exc:  # noqa: BLE001
        logger.warning("系统凭据库后端初始化失败：%s", exc)
        return NullStore()

    if isinstance(backend, fail.Keyring) or getattr(backend, "priority", 0) <= 0:
        logger.warning("系统凭据库后端不可用（%s），回落到明文文件", type(backend).__name__)
        return NullStore()
    return KeyringStore()


def secret_store() -> SecretStore:
    """进程级单例。测试用 `set_secret_store()` 替换成内存实现。"""
    global _store
    if _store is None:
        _store = _build_store()
    return _store


def set_secret_store(store: SecretStore) -> None:
    global _store
    _store = store


def reset_secret_store() -> None:
    """丢弃缓存的后端选择，下次调用重新探测。"""
    global _store
    _store = None
