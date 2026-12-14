"""系统凭据库路径：keyring 生效时不落明文、能迁移旧明文、删除时清条目。"""

from __future__ import annotations

from pathlib import Path

import pytest

from switchboard import secrets
from switchboard.errors import SecretStoreError
from switchboard.settings import (
    delete_provider,
    key_source,
    load_llm_config,
    migrate_plaintext_keys,
    resolve_api_key,
    save_provider,
)

BASE_YAML = """\
default: echo
providers:
  echo:
    kind: echo
    model: echo
  fake:
    kind: openai_compat
    base_url: https://example.invalid/v1
    model: fake-model
    api_key_env: FAKE_KEY
"""

LOCAL = "llm.local.yaml"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FAKE_KEY", raising=False)


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    (tmp_path / "llm.yaml").write_text(BASE_YAML, encoding="utf-8")
    return tmp_path


@pytest.fixture
def memory() -> secrets.MemoryStore:
    """冒充凭据库（kind="keyring"），数据只在内存里。"""
    store = secrets.MemoryStore()
    secrets.set_secret_store(store)
    return store


# --------------------------------------------------------------------------- #
# 保存 / 读取 / 清除
# --------------------------------------------------------------------------- #


def test_save_writes_keyring_and_never_plaintext(
    cfg: Path, memory: secrets.MemoryStore
) -> None:
    save_provider(cfg, "fake", {"model": "fake-2"}, api_key="sk-secret-1")

    written = (cfg / LOCAL).read_text(encoding="utf-8")
    assert "sk-secret-1" not in written, "凭据库可用时，明文绝不能落文件"
    assert memory.data["fake"] == "sk-secret-1"

    config = load_llm_config(cfg)
    assert key_source(config, "fake") == "keyring"
    assert resolve_api_key(config, "fake") == "sk-secret-1"


def test_env_still_wins_over_keyring(
    cfg: Path, memory: secrets.MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_provider(cfg, "fake", {}, api_key="sk-in-keyring")
    monkeypatch.setenv("FAKE_KEY", "sk-in-env")
    config = load_llm_config(cfg)

    assert key_source(config, "fake") == "env"
    assert resolve_api_key(config, "fake") == "sk-in-env"


def test_clear_deletes_keyring_entry(cfg: Path, memory: secrets.MemoryStore) -> None:
    save_provider(cfg, "fake", {}, api_key="sk-temp")
    config = save_provider(cfg, "fake", {}, api_key="")

    assert "fake" not in memory.data
    assert key_source(config, "fake") == "none"


def test_delete_provider_removes_keyring_entry(
    cfg: Path, memory: secrets.MemoryStore
) -> None:
    save_provider(
        cfg,
        "extra",
        {"kind": "openai_compat", "base_url": "https://x.invalid/v1", "model": "m"},
        api_key="sk-extra",
    )
    assert memory.data["extra"] == "sk-extra"

    delete_provider(cfg, "extra")
    assert "extra" not in memory.data, "删掉 provider 后密钥不该继续留在系统里"


# --------------------------------------------------------------------------- #
# 明文迁移
# --------------------------------------------------------------------------- #


def test_migrate_moves_plaintext_into_keyring(
    cfg: Path, memory: secrets.MemoryStore
) -> None:
    # 模拟旧版本留下的明文覆盖层
    (cfg / LOCAL).write_text(
        "providers:\n  fake:\n    api_key: sk-legacy\n    model: old-model\n",
        encoding="utf-8",
    )

    moved = migrate_plaintext_keys(cfg)

    assert moved == ["fake"]
    assert memory.data["fake"] == "sk-legacy"
    after = (cfg / LOCAL).read_text(encoding="utf-8")
    assert "sk-legacy" not in after
    assert "old-model" in after, "非密的覆盖项要保留"
    assert key_source(load_llm_config(cfg), "fake") == "keyring"


def test_migrate_is_noop_without_keyring(cfg: Path) -> None:
    (cfg / LOCAL).write_text(
        "providers:\n  fake:\n    api_key: sk-legacy\n", encoding="utf-8"
    )

    assert migrate_plaintext_keys(cfg) == []
    assert "sk-legacy" in (cfg / LOCAL).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 后端本身
# --------------------------------------------------------------------------- #


def test_null_store_write_raises() -> None:
    with pytest.raises(SecretStoreError):
        secrets.NullStore().set("x", "y")


def test_keyring_store_uses_service_and_account() -> None:
    """真的走 keyring 包，只把全局 backend 换成内存实现。"""
    import keyring
    from keyring.backend import KeyringBackend
    from keyring.errors import PasswordDeleteError

    class FakeBackend(KeyringBackend):
        priority = 10  # type: ignore[assignment]

        def __init__(self) -> None:
            self.store: dict[tuple[str, str], str] = {}

        def set_password(self, service: str, username: str, password: str) -> None:
            self.store[(service, username)] = password

        def get_password(self, service: str, username: str) -> str | None:
            return self.store.get((service, username))

        def delete_password(self, service: str, username: str) -> None:
            if (service, username) not in self.store:
                raise PasswordDeleteError(username)
            del self.store[(service, username)]

    backend = FakeBackend()
    original = keyring.get_keyring()
    keyring.set_keyring(backend)
    try:
        secrets.set_secret_store(secrets.KeyringStore())
        store = secrets.secret_store()

        store.set("deepseek", "sk-abc")
        assert backend.store[("switchboard", "llm:deepseek")] == "sk-abc"
        assert store.get("deepseek") == "sk-abc"

        store.delete("deepseek")
        assert store.get("deepseek") is None
        store.delete("deepseek")  # 重复删除不应抛
    finally:
        keyring.set_keyring(original)
        secrets.reset_secret_store()


def test_unusable_backend_falls_back_to_null() -> None:
    import keyring
    from keyring.backends import fail

    original = keyring.get_keyring()
    keyring.set_keyring(fail.Keyring())
    try:
        secrets.reset_secret_store()
        assert secrets.secret_store().kind == "none"
    finally:
        keyring.set_keyring(original)
        secrets.reset_secret_store()
