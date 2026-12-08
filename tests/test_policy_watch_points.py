"""`PolicyEngine.watch_points()`（harness-plan M1.2）。

该方法的契约：返回所有 `InterlockRule.when` 引用到的 `(device, point)`，
去重；没有互锁时为空集。后台 poller 用它决定至少刷新哪些点，
漏掉一个就可能在空闲后让互锁 fail-closed 误拦正常操作。
"""

from __future__ import annotations

from support import make_rig

from switchboard.policy.engine import PolicyConfig


def config_with_rules(rules: list[dict]) -> PolicyConfig:
    return PolicyConfig.model_validate({"rules": rules})


def watch_points(config: PolicyConfig) -> frozenset[tuple[str, str]]:
    gateway, _, _ = make_rig(config)
    return gateway.policy.watch_points()


def test_watch_points_empty_without_rules() -> None:
    assert watch_points(PolicyConfig()) == frozenset()


def test_watch_points_empty_when_no_interlock_rules() -> None:
    """range / min_interval / require_confirm 引用的点不需要后台订阅。"""
    config = config_with_rules(
        [
            {"id": "RG-dim", "type": "range", "device": "board", "points": ["dim"], "max": 80},
            {
                "id": "MI-r1",
                "type": "min_interval",
                "device": "board",
                "points": ["r1"],
                "seconds": 1,
            },
            {
                "id": "RC-r1",
                "type": "require_confirm",
                "device": "board",
                "points": ["r1"],
                "risk_at_least": "high",
            },
        ]
    )

    assert watch_points(config) == frozenset()


def test_watch_points_dedupes_and_returns_exact_condition_points() -> None:
    config = config_with_rules(
        [
            # 两条互锁引用同一个条件点：只应出现一次
            {
                "id": "IL-gate-r1",
                "type": "interlock",
                "when": {"device": "board", "point": "gate", "equals": True},
                "deny": {"device": "board", "points": ["r1"]},
            },
            {
                "id": "IL-gate-r2",
                "type": "interlock",
                "when": {"device": "board", "point": "gate", "equals": True},
                "deny": {"device": "board", "points": ["r2"]},
            },
            {
                "id": "IL-dim",
                "type": "interlock",
                "when": {"device": "board", "point": "dim", "above": 70},
                "deny": {"device": "board", "points": ["r1"]},
            },
            # 非互锁规则引用的点不应混进来
            {"id": "RG-dim", "type": "range", "device": "board", "points": ["dim"], "min": 0},
        ]
    )

    assert watch_points(config) == frozenset(
        {("board", "gate"), ("board", "dim")}
    )
    assert ("board", "r1") not in watch_points(config), "deny 目标不是条件点"
