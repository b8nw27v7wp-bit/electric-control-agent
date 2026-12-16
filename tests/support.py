"""测试共用的装配夹具：一块 8 路继电器 + 一个调光寄存器 + 一个只读总闸。

刻意**不**连硬件：全部走 `MockTransportFactory`，与 `docs/harness-plan.md` §0 决定 1 一致。
"""

from __future__ import annotations

from switchboard.agent.llm import LLMTurn
from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver, SignalConfig
from switchboard.gateway import CommandGateway
from switchboard.models import DeviceCommand, SceneConfig
from switchboard.policy.audit import AuditLog
from switchboard.policy.engine import PolicyConfig, PolicyEngine
from switchboard.settings import LLMConfig, ProviderConfig
from switchboard.skills.base import SkillContext
from switchboard.state.shadow import ShadowState
from switchboard.transport.mock import MockTransportFactory

PROFILE = {
    "id": "board",
    "transport": {
        "kind": "mock",
        "initial": {"r1": False, "r2": False, "gate": True},
    },
    "points": {
        "r1": {"kind": "coil", "address": 0, "dtype": "bool", "min_interval": "200ms"},
        "r2": {"kind": "coil", "address": 1, "dtype": "bool", "min_interval": "200ms"},
        "dim": {
            "kind": "holding_register",
            "address": 10,
            "dtype": "uint16",
            "min_value": 0,
            "max_value": 100,
            "unit": "%",
        },
        "gate": {"kind": "coil", "address": 5, "dtype": "bool", "writable": False},
    },
}

SIGNALS = {
    "signals": {
        "light": {"device": "board", "point": "r1", "label": "测试灯"},
        "lamp": {"device": "board", "point": "r2"},
        "dimmer": {"device": "board", "point": "dim"},
    }
}

SCENES = {
    "scenes": {
        "away": {
            "label": "离家",
            "steps": [
                {"signal": "light", "state": False},
                {"signal": "dimmer", "percent": 0},
            ],
        },
        "night": {
            "label": "夜间",
            "steps": [
                {"signal": "light", "state": False},
                {"signal": "lamp", "state": True},
                {"signal": "dimmer", "percent": 30},
            ],
        },
    }
}


def make_rig(
    policy_config: PolicyConfig | None = None,
    audit: AuditLog | None = None,
    profile: dict | None = None,
):
    """返回 `(gateway, registry, factory)`；调用方负责 `await registry.connect_all()`。

    `profile` 可覆盖默认档案，用于验证字序、非独占写入等档案级开关。
    """
    profile_model = DeviceProfile.model_validate(profile or PROFILE)
    factory = MockTransportFactory()
    registry = DeviceRegistry.build({"board": profile_model}, factory)
    policy = PolicyEngine(policy_config or PolicyConfig(), registry)
    gateway = CommandGateway(
        registry, policy, ShadowState(), audit if audit is not None else AuditLog()
    )
    return gateway, registry, factory


def make_resolver(registry: DeviceRegistry) -> DeviceResolver:
    return DeviceResolver(SignalConfig.model_validate(SIGNALS), registry)


def make_context(
    gateway: CommandGateway,
    registry: DeviceRegistry,
    *,
    scenes: SceneConfig | None = None,
    session_id: str = "test",
    history=None,
) -> SkillContext:
    return SkillContext(
        gateway,
        gateway.shadow,
        registry,
        make_resolver(registry),
        scenes=scenes,
        session_id=session_id,
        history=history,
    )


def scene_config() -> SceneConfig:
    return SceneConfig.model_validate(SCENES)


def command(point: str, value) -> DeviceCommand:
    return DeviceCommand(device_id="board", point=point, value=value, actor="test")


def interlock_config() -> PolicyConfig:
    """`gate` 闭合时禁止写 `r1`（总闸互锁）。"""
    return PolicyConfig.model_validate(
        {
            "rules": [
                {
                    "id": "IL-gate",
                    "type": "interlock",
                    "when": {"device": "board", "point": "gate", "equals": True},
                    "deny": {"device": "board", "points": ["r1"]},
                    "reason": "总闸闭合",
                }
            ]
        }
    )


# --------------------------------------------------------------------------- #
# 模型替身
# --------------------------------------------------------------------------- #


class StaticLLM:
    """固定答复的假模型：只验证会话/HTTP 骨架，不联网、不读 key。"""

    def __init__(self, text: str = "（测试）已收到。") -> None:
        self.text = text
        self.calls = 0

    async def complete(self, *, system, messages, tools):
        self.calls += 1
        return LLMTurn(text=self.text)


def fake_llm_config(name: str = "fake") -> LLMConfig:
    """带一个 provider 的最小模型配置；`StaticLLM` 负责真正的答复。"""
    return LLMConfig(
        default=name,
        providers={
            name: ProviderConfig(
                kind="openai_compat",
                base_url="https://fake.invalid/v1",
                model="fake-model",
                api_key_env="FAKE_KEY",
            )
        },
    )
