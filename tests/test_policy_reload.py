"""策略热更新的契约（`PolicyEngine.reload` / `Runtime.reload_policy_async`）。

要证明三件事：

1. 新规则立即对后续判定生效——不需要重启、不重连设备；
2. 合法的新 `policy.yaml` 能通过 `Runtime` 端到端装载，并出现在健康摘要里；
3. 解析或引用校验失败时旧策略**原样保留**：热更新出错不能让现场瞬间无规则。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from support import command, make_rig

from switchboard.config import build_runtime
from switchboard.errors import PolicyConfigError
from switchboard.models import DeviceCommand, PolicyVerdict
from switchboard.policy.engine import PolicyConfig, PolicyContext
from switchboard.settings import AuditSettings, RuntimeSettings, StateRefreshSettings
from switchboard.transport.mock import MockTransportFactory

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _runtime_settings() -> RuntimeSettings:
    """pull + 审计关闭：热更新只关心策略装载，不需要后台轮询或落盘。"""
    return RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
    )


@pytest.fixture
def runtime(tmp_path: Path):
    """拷贝真实 `config/` 到临时目录，避免动到仓库里的策略文件。"""
    config_dir = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", config_dir)
    (config_dir / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\naudit:\n  enabled: false\n",
        encoding="utf-8",
    )
    return build_runtime(
        config_dir, factory=MockTransportFactory(), settings=_runtime_settings()
    )


def _policy_path(runtime) -> Path:
    return Path(runtime.config_dir) / "policy.yaml"


def _append_rule(runtime, rule: dict) -> None:
    path = _policy_path(runtime)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["rules"].append(rule)
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
# 引擎层：reload 是原子的、立即生效的
# --------------------------------------------------------------------------- #


async def test_reload_applies_new_range_rule_immediately() -> None:
    gateway, registry, _ = make_rig()
    await registry.connect_all()
    ctx = PolicyContext(snapshot={})

    before = gateway.policy.evaluate(command("dim", 60), ctx)
    assert before.verdict is PolicyVerdict.ALLOW

    gateway.policy.reload(
        PolicyConfig.model_validate(
            {
                "rules": [
                    {
                        "id": "R-dim50",
                        "type": "range",
                        "device": "board",
                        "points": ["dim"],
                        "min": 0,
                        "max": 50,
                        "reason": "热更新收紧调光上限",
                    }
                ]
            }
        )
    )

    after = gateway.policy.evaluate(command("dim", 60), ctx)

    assert after.verdict is PolicyVerdict.DENY
    assert after.rule_id == "R-dim50"
    assert "调光上限" in after.reason


# --------------------------------------------------------------------------- #
# Runtime 层：异步端到端装载
# --------------------------------------------------------------------------- #


async def test_reload_policy_async_picks_up_new_rule(runtime) -> None:
    before = runtime.policy_summary()
    _append_rule(
        runtime,
        {
            "id": "R-hot",
            "type": "range",
            "device": "heat_exchanger_plant",
            "points": ["valve_opening_setpoint"],
            "min": 0,
            "max": 40,
            "reason": "热更新收紧阀位上限",
        },
    )

    reloaded = await runtime.reload_policy_async()

    assert "R-hot" in [rule.id for rule in reloaded.rules]
    summary = runtime.policy_summary()
    assert "R-hot" in summary["rule_ids"]
    assert len(summary["rule_ids"]) == len(before["rule_ids"]) + 1
    assert summary["rule_ids"][: len(before["rule_ids"])] == before["rule_ids"]

    # 新规则已经能影响判定（策略判定在设备状态检查之前做量程检查，
    # 因此这里不需要连接设备）。
    decision = runtime.policy.evaluate(
        DeviceCommand(
            device_id="heat_exchanger_plant",
            point="valve_opening_setpoint",
            value=80,
            actor="test",
        ),
        PolicyContext(snapshot={}),
    )
    assert decision.verdict is PolicyVerdict.DENY
    assert decision.rule_id == "R-hot"


async def test_reload_with_bad_reference_keeps_old_policy(runtime) -> None:
    before = runtime.policy_summary()
    _append_rule(
        runtime,
        {
            "id": "R-bad",
            "type": "range",
            "device": "relay_board_1",
            "points": ["nope"],
            "min": 0,
            "max": 10,
        },
    )

    with pytest.raises(PolicyConfigError):
        await runtime.reload_policy_async()

    assert runtime.policy_summary() == before, "装载失败不能替换旧策略"


async def test_reload_with_invalid_yaml_keeps_old_policy(runtime) -> None:
    before = runtime.policy_summary()
    _policy_path(runtime).write_text("rules: [\n", encoding="utf-8")

    with pytest.raises(PolicyConfigError):
        await runtime.reload_policy_async()

    assert runtime.policy_summary() == before, "解析失败不能替换旧策略"


async def test_reload_with_missing_policy_file_keeps_old_policy(runtime) -> None:
    """文件不见了是事故，不是「清空规则」：旧策略必须原样保留并记失败事件。"""
    before = runtime.policy_summary()
    _policy_path(runtime).unlink()

    with pytest.raises(PolicyConfigError):
        await runtime.reload_policy_async()

    assert runtime.policy_summary() == before, "缺失文件不能让互锁/确认规则消失"
    assert list(runtime.audit)[-1].event == "policy_reload_failed"


async def test_reload_with_empty_rules_keeps_old_policy(runtime) -> None:
    """从 N 条规则重载成 0 条会 fail-open，必须拒绝。"""
    before = runtime.policy_summary()
    assert before["rules"] > 0
    _policy_path(runtime).write_text("rules: []\n", encoding="utf-8")

    with pytest.raises(PolicyConfigError):
        await runtime.reload_policy_async()

    assert runtime.policy_summary() == before


async def test_reload_with_non_utf8_policy_keeps_old_policy(runtime) -> None:
    """非法 UTF-8 是配置错误（400），不能漏成未捕获异常（500）。"""
    before = runtime.policy_summary()
    _policy_path(runtime).write_bytes(b"rules:\n  - id: \xff\xfe\n")

    with pytest.raises(PolicyConfigError):
        await runtime.reload_policy_async()

    assert runtime.policy_summary() == before
