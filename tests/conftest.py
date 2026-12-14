"""全局测试隔离。

测试默认**不碰真实系统凭据库**：开发机上设置界面用的是 Windows Credential Manager /
macOS Keychain，如果测试直接走真实后端，会在用户机器上留下 `switchboard` 服务下的条目。
默认注入 `NullStore`（回落 `llm.local.yaml` 明文，即降级路径）；
需要验证凭据库行为的用例自己 `set_secret_store(MemoryStore())`。
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from switchboard import secrets


@pytest.fixture(autouse=True)
def _isolate_secret_store() -> Iterator[None]:
    secrets.set_secret_store(secrets.NullStore())
    yield
    secrets.reset_secret_store()
