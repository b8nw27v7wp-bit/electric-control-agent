"""中优先级修复回归：设置、配置校验、确认 token 与预演、审计契约。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError
from support import PROFILE, command, make_rig

from switchboard import secrets
from switchboard.config import build_runtime
from switchboard.devices.profile import PointSpec
from switchboard.devices.resolver import SignalConfig
from switchboard.errors import ProfileError, SettingsError
from switchboard.models import (
    DeviceCommand,
    PolicyVerdict,
    Quality,
    ReceiptStatus,
    WriteGrant,
)
from switchboard.policy.audit import AuditRecord, JsonlSink
from switchboard.policy.engine import PolicyConfig
from switchboard.settings import (
    AuditSettings,
    LLMConfig,
    RuntimeSettings,
    StateRefreshSettings,
    delete_provider,
    load_llm_config,
    save_provider,
)
from switchboard.transport.mock import MockTransportFactory

BASE_YAML = """\
default: fake
providers:
  fake:
    kind: openai_compat
    base_url: https://example.invalid/v1
    model: fake-model
    api_key_env: FAKE_KEY
"""


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    (tmp_path / "llm.yaml").write_text(BASE_YAML, encoding="utf-8")
    return tmp_path


# --------------------------------------------------------------------------- #
# [中4] 凭据库变更发生在配置校验之后
# --------------------------------------------------------------------------- #


def test_save_provider_invalid_config_does_not_touch_keyring(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = secrets.MemoryStore()
    store.data["fake"] = "old-key"
    secrets.set_secret_store(store)
    try:
        with pytest.raises(SettingsError):
            save_provider(cfg, "fake", {"base_url": ""}, api_key="new-key")
        assert store.data["fake"] == "old-key"
    finally:
        secrets.reset_secret_store()


def test_save_provider_clearing_key_invalid_config_keeps_key(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = secrets.MemoryStore()
    store.data["fake"] = "old-key"
    secrets.set_secret_store(store)
    try:
        with pytest.raises(SettingsError):
            save_provider(cfg, "fake", {"base_url": ""}, api_key="")
        assert store.data["fake"] == "old-key"
    finally:
        secrets.reset_secret_store()


def test_delete_provider_invalid_result_keeps_key_and_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 基线 default 指向本地覆盖层定义的 provider：删除该 provider 会使
    # 合并后的配置非法（default 不存在）。此时既不能写文件也不能删 key。
    (tmp_path / "llm.yaml").write_text(
        """\
default: extra
providers:
  base:
    kind: openai_compat
    base_url: https://example.invalid/v1
    model: base-model
""",
        encoding="utf-8",
    )
    store = secrets.MemoryStore()
    store.data["extra"] = "extra-key"
    secrets.set_secret_store(store)
    try:
        save_provider(
            tmp_path,
            "extra",
            {"kind": "openai_compat", "base_url": "https://x.invalid/v1", "model": "m"},
        )
        local_before = (tmp_path / "llm.local.yaml").read_text(encoding="utf-8")
        with pytest.raises(SettingsError):
            delete_provider(tmp_path, "extra")
        assert store.data.get("extra") == "extra-key"
        assert (tmp_path / "llm.local.yaml").read_text(encoding="utf-8") == local_before
    finally:
        secrets.reset_secret_store()


def test_save_provider_keyring_success_still_works(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = secrets.MemoryStore()
    secrets.set_secret_store(store)
    try:
        config = save_provider(cfg, "fake", {"model": "fake-2"}, api_key="sk-new")
        assert store.data["fake"] == "sk-new"
        assert config.providers["fake"].model == "fake-2"
        import yaml

        written = yaml.safe_load((cfg / "llm.local.yaml").read_text(encoding="utf-8"))
        assert "api_key" not in written["providers"]["fake"]
    finally:
        secrets.reset_secret_store()


# --------------------------------------------------------------------------- #
# [中21] 配置读取/校验缺口
# --------------------------------------------------------------------------- #


def test_non_utf8_llm_yaml_raises_settings_error(tmp_path: Path) -> None:
    (tmp_path / "llm.yaml").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(SettingsError):
        load_llm_config(tmp_path)


def test_non_mapping_providers_raises_settings_error(tmp_path: Path) -> None:
    (tmp_path / "llm.yaml").write_text("providers: [1, 2]\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_llm_config(tmp_path)
    (tmp_path / "llm.yaml").write_text(BASE_YAML, encoding="utf-8")
    (tmp_path / "llm.local.yaml").write_text("providers: abc\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_llm_config(tmp_path)


def test_provider_config_rejects_unknown_fields(cfg: Path) -> None:
    with pytest.raises(SettingsError):
        save_provider(cfg, "fake", {"model": "m"})  # sanity: valid first
        (cfg / "llm.yaml").write_text(
            BASE_YAML + "    bogus_option: true\n", encoding="utf-8"
        )
        load_llm_config(cfg)
    with pytest.raises(ValidationError):
        LLMConfig.model_validate({"bogus": 1})


def test_bit_point_rejects_scale_offset() -> None:
    for extra in ({"scale": 0.5}, {"offset": 1.0}):
        with pytest.raises(ValidationError):
            PointSpec.model_validate(
                {"kind": "coil", "address": 0, "dtype": "bool", **extra}
            )


def test_stale_after_must_be_positive_finite() -> None:
    for bad in (0, -1, "0s", float("inf"), float("nan")):
        with pytest.raises((ValidationError, ValueError)):
            PointSpec.model_validate(
                {
                    "kind": "coil",
                    "address": 0,
                    "dtype": "bool",
                    "stale_after": bad,
                }
            )


def test_bool_encode_rejects_non_bool() -> None:
    spec = PointSpec.model_validate(
        {"name": "r1", "kind": "coil", "address": 0, "dtype": "bool"}
    )
    assert spec.encode(True) == [1]
    with pytest.raises(ProfileError):
        spec.encode("false")  # type: ignore[arg-type]


def test_signal_config_rejects_name_key_mismatch() -> None:
    with pytest.raises(ValidationError):
        SignalConfig.model_validate(
            {
                "signals": {
                    "a": {"name": "b", "device": "board", "point": "r1"},
                }
            }
        )


def test_audit_record_sanitizes_non_finite_event_data() -> None:
    record = AuditRecord(
        command_id="evt-1",
        actor="test",
        status="event",
        event="x",
        event_data={
            "nan": float("nan"),
            "inf": float("inf"),
            "nested": [1.5, float("-inf"), {"v": float("nan")}],
            "ok": "text",
        },
    )
    line = record.to_jsonl()
    assert "NaN" not in line and "Infinity" not in line

    def _reject(constant: str) -> None:
        raise AssertionError(f"非法 JSON 常量: {constant}")

    parsed = json.loads(line, parse_constant=_reject)
    assert parsed["event_data"]["nan"] is None
    assert parsed["event_data"]["inf"] is None
    assert parsed["event_data"]["nested"] == [1.5, None, {"v": None}]


# --------------------------------------------------------------------------- #
# [中22] 审计轮转保留刚切出的分片
# --------------------------------------------------------------------------- #


def test_prune_protects_rotated_shard_even_with_older_mtime(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(path, rotate_bytes=1024, keep=1)
    old_shard = tmp_path / "audit-20260101-000000-0001.jsonl"
    newer_shard = tmp_path / "audit-20260101-000000-0002.jsonl"
    old_shard.write_text("old\n", encoding="utf-8")
    newer_shard.write_text("new\n", encoding="utf-8")
    os.utime(old_shard, (1_000_000, 1_000_000))
    os.utime(newer_shard, (2_000_000, 2_000_000))

    sink._prune(protect=old_shard)

    assert old_shard.exists(), "被保护的分片（刚轮转出）不能被删"
    assert not newer_shard.exists(), "超额时从其余分片里淘汰最旧的"


def test_rotate_keeps_newly_rotated_shard(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("active-old-content\n", encoding="utf-8")
    os.utime(path, (1_000_000, 1_000_000))
    existing = tmp_path / "audit-20260101-000000-0001.jsonl"
    existing.write_text("existing\n", encoding="utf-8")
    os.utime(existing, (2_000_000, 2_000_000))

    sink = JsonlSink(path, rotate_bytes=1024, keep=1)
    sink._open()
    sink._rotate()
    sink._close()

    rotated = sorted(tmp_path.glob("audit-*.jsonl"))
    assert rotated, "必须留下刚轮转出的分片"
    assert path.exists()


# --------------------------------------------------------------------------- #
# [中8] token 绑定 actor/reason、preview token 不可执行、preview 支持 grant
# --------------------------------------------------------------------------- #


def _confirm_policy() -> PolicyConfig:
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "CF-r1",
                    "type": "require_confirm",
                    "device": "board",
                    "points": ["r1"],
                    "risk_at_least": "low",
                }
            ]
        }
    )


def _cmd(actor: str, reason: str) -> DeviceCommand:
    return DeviceCommand(
        device_id="board", point="r1", value=True, actor=actor, reason=reason
    )


async def test_token_bound_to_actor_and_reason() -> None:
    gateway, registry, _ = make_rig(_confirm_policy())
    await registry.connect_all()
    await gateway.refresh()
    try:
        original = _cmd("alice", "开灯")
        pending = await gateway.write(original)
        assert pending.status is ReceiptStatus.CONFIRM_PENDING
        token = pending.decision.confirm_token
        assert token

        wrong_actor = await gateway.confirm(_cmd("bob", "开灯"), token)
        assert wrong_actor.status is ReceiptStatus.REJECTED
        assert wrong_actor.decision.rule_id == "confirm_token"

        wrong_reason = await gateway.confirm(_cmd("alice", "另一个理由"), token)
        assert wrong_reason.status is ReceiptStatus.REJECTED
        assert wrong_reason.decision.rule_id == "confirm_token"

        applied = await gateway.confirm(original, token)
        assert applied.status is ReceiptStatus.APPLIED
    finally:
        await registry.close_all()


async def test_preview_token_cannot_be_confirmed() -> None:
    gateway, registry, factory = make_rig(_confirm_policy())
    await registry.connect_all()
    await gateway.refresh()
    try:
        cmd = _cmd("cli", "预演")
        decision = await gateway.preview(cmd)
        assert decision.verdict is PolicyVerdict.CONFIRM
        assert decision.confirm_token
        assert gateway.policy.verify_token(decision.confirm_token, cmd) is None

        receipt = await gateway.confirm(cmd, decision.confirm_token)
        assert receipt.status is ReceiptStatus.REJECTED
        assert receipt.decision.rule_id == "confirm_token"
        transport = registry.get("board").transport
        assert getattr(transport, "write_log", []) == []
    finally:
        await registry.close_all()


async def test_preview_respects_valid_grant() -> None:
    gateway, registry, _ = make_rig(_confirm_policy())
    await registry.connect_all()
    await gateway.refresh()
    try:
        grant = WriteGrant(
            grant_id="g-1",
            task_id="task-1",
            confirm_policy_hash=gateway.policy.confirm_policy_fingerprint(),
            estop_generation=gateway.estop_generation,
        )
        gateway.set_grant_verifier(lambda gid: grant if gid == "g-1" else None)
        cmd = _cmd("scheduler:task-1", "无人值守")
        plain = await gateway.preview(cmd)
        assert plain.verdict is PolicyVerdict.CONFIRM
        granted = await gateway.preview(cmd, grant_id="g-1")
        assert granted.verdict is PolicyVerdict.ALLOW
    finally:
        await registry.close_all()


# --------------------------------------------------------------------------- #
# [中23] 回读/预读解码头异常不穿出 write()
# --------------------------------------------------------------------------- #


async def test_readback_profile_error_becomes_unverified_with_audit() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    await gateway.refresh()
    try:
        device = registry.get("board")

        async def _boom(point: str):
            raise ProfileError(f"{point}: 回读解码失败")

        device.read_point = _boom  # type: ignore[method-assign]
        receipt = await gateway.write(command("r1", True))
        assert receipt.status is ReceiptStatus.UNVERIFIED
        assert receipt.verified is None
        assert "回读失败" in receipt.detail
        assert len(gateway.audit) == 1
    finally:
        await registry.close_all()


async def test_gateway_read_decode_error_returns_error_quality() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    try:
        device = registry.get("board")

        async def _boom(point: str):
            raise ProfileError(f"{point}: 解码失败")

        device.read_point = _boom  # type: ignore[method-assign]
        reading = await gateway.read("board", "r1")
        assert reading.quality is Quality.ERROR
        assert reading.error == "ProfileError"
    finally:
        await registry.close_all()


# --------------------------------------------------------------------------- #
# 低优先级：start(prewarm=False) 之后再 start(prewarm=True) 补做预热
# --------------------------------------------------------------------------- #


async def test_start_after_estop_only_start_prewarms_and_starts_poller(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    devices_dir = config_dir / "devices"
    devices_dir.mkdir(parents=True)
    import yaml

    (devices_dir / "board.yaml").write_text(
        yaml.safe_dump(PROFILE, allow_unicode=True), encoding="utf-8"
    )
    runtime = build_runtime(
        config_dir,
        factory=MockTransportFactory(),
        settings=RuntimeSettings(
            state_refresh=StateRefreshSettings(mode="poll", interval_s=0.2),
            audit=AuditSettings(enabled=False),
        ),
    )
    try:
        await runtime.start(prewarm=False)
        assert runtime.poller is not None and not runtime.poller.running
        assert runtime.shadow.get("board", "r1") is None

        await runtime.start(prewarm=True)
        assert runtime.poller is not None and runtime.poller.running
        assert runtime.shadow.get("board", "r1") is not None
    finally:
        await runtime.stop()
