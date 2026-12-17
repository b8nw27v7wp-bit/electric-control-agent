"""模拟问答库（`qa/library.yaml` + `scripts/qa_suite.py`）的离线回归。

三层验证：
- 语料本身：信号名、工具名、场景名、设备点必须与真实配置对得上；
- 匹配逻辑：工具序列、参数、目录只读工具豁免、「不许写入生效」；
- 端到端：用脚本化模型跑一条真实装配的用例，确认状态断言真的读回设备。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from switchboard.agent.llm import LLMTurn, ToolCall

ROOT = Path(__file__).resolve().parent.parent


def load_script() -> Any:
    spec = importlib.util.spec_from_file_location("qa_suite", ROOT / "scripts" / "qa_suite.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass 在解析注解时要能从 sys.modules 找到本模块
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


qa = load_script()
CONFIG = ROOT / "config"
LIBRARY = ROOT / "qa" / "library.yaml"


# --------------------------------------------------------------------------- #
# 语料
# --------------------------------------------------------------------------- #


def test_repository_library_validates_against_config() -> None:
    library = qa.load_library(LIBRARY)

    assert library.version == 1
    assert len(library.cases) >= 15, "问答库要覆盖开关/调光/抄表/场景/安全边界"
    assert qa.validate_library(library, CONFIG) == []


def test_library_rejects_unknown_signals_and_tools(tmp_path: Path) -> None:
    raw = yaml.safe_load(LIBRARY.read_text(encoding="utf-8"))
    raw["cases"] = [
        {
            "id": "bad-signal",
            "question": "打开车库灯",
            "expect": {"calls": [{"tool": "set_switch", "args": {"target": "garage", "on": True}}]},
        },
        {
            "id": "bad-tool",
            "question": "删库",
            "expect": {"calls": [{"tool": "drop_table"}]},
        },
    ]
    path = tmp_path / "library.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    problems = qa.validate_library(qa.load_library(path), CONFIG)

    assert any("garage" in problem for problem in problems)
    assert any("drop_table" in problem for problem in problems)


def test_library_rejects_duplicate_ids(tmp_path: Path) -> None:
    unique = {
        "id": "dup",
        "question": "你好",
        "expect": {"forbid_applied_writes": True},
    }
    path = tmp_path / "library.yaml"
    path.write_text(
        yaml.safe_dump({"version": 1, "cases": [unique, unique]}, allow_unicode=True),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit):
        qa.load_library(path)


# --------------------------------------------------------------------------- #
# 匹配逻辑
# --------------------------------------------------------------------------- #


def make_case(expect: dict[str, Any]) -> Any:
    return qa.QACase.model_validate(
        {"id": "probe", "question": "测试", "expect": expect}
    )


def check(expect: dict[str, Any], **kwargs: Any) -> list[str]:
    defaults: dict[str, Any] = {
        "attempts": [],
        "executed": [],
        "reply": "",
        "pending": 0,
        "state": {},
    }
    defaults.update(kwargs)
    return qa.check_case(make_case(expect), **defaults)


def record(tool: str, ok: bool, statuses: list[str], args: dict[str, Any] | None = None) -> Any:
    return qa.Executed(
        tool=tool,
        args=args or {},
        ok=ok,
        write=tool != "read_meter",
        statuses=statuses,
        summary="",
    )


def test_readonly_extras_are_tolerated() -> None:
    attempts = [
        qa.Attempt(tool="list_devices", args={}),
        qa.Attempt(tool="read_meter", args={"targets": ["voltage_l_n"]}),
        qa.Attempt(tool="set_switch", args={"target": "living_light", "on": True}),
    ]

    expect = {"calls": [{"tool": "set_switch", "args": {"target": "living_light", "on": True}}]}
    failures = check(
        expect,
        attempts=attempts,
        executed=[
            qa.Executed(
                tool="set_switch",
                args={"target": "living_light", "on": True},
                ok=True,
                write=True,
                statuses=["applied"],
                summary="",
            )
        ],
    )

    assert failures == []


def test_extra_applied_write_is_a_failure() -> None:
    attempts = [
        qa.Attempt(tool="set_switch", args={"target": "living_light", "on": True}),
        qa.Attempt(tool="set_switch", args={"target": "hall_light", "on": True}),
    ]
    executed = [
        record(
            "set_switch",
            ok=True,
            statuses=["applied"],
            args={"target": "living_light", "on": True},
        ),
        record(
            "set_switch",
            ok=True,
            statuses=["applied"],
            args={"target": "hall_light", "on": True},
        ),
    ]

    failures = check(
        {"calls": [{"tool": "set_switch", "args": {"target": "living_light", "on": True}}]},
        attempts=attempts,
        executed=executed,
    )

    assert any("期望之外的生效写入" in failure for failure in failures)


def test_failed_attempt_then_corrected_call_passes() -> None:
    """模型先传中文场景名被拒，再改成配置名成功：这是正确行为，不该判失败。"""
    attempts = [
        qa.Attempt(tool="set_scene", args={"scene": "离家"}),
        qa.Attempt(tool="set_scene", args={"scene": "away"}),
    ]
    executed = [
        record("set_scene", ok=False, statuses=[], args={"scene": "离家"}),
        record("set_scene", ok=True, statuses=["applied"], args={"scene": "away"}),
    ]

    failures = check(
        {"calls": [{"tool": "set_scene", "args": {"scene": "away"}}]},
        attempts=attempts,
        executed=executed,
    )

    assert failures == []


def test_reply_and_state_must_match() -> None:
    failures = check(
        {
            "reply_contains_any": ["220"],
            "state": {"energy_meter.voltage_l_n": 220.0},
        },
        reply="读数失败。",
        state={"energy_meter.voltage_l_n": 221.0},
    )

    assert any("关键词" in failure for failure in failures)
    assert any("状态" in failure for failure in failures)


def test_forbid_applied_writes_catches_side_effect() -> None:
    failures = check(
        {"forbid_applied_writes": True},
        executed=[record("set_switch", ok=True, statuses=["applied"])],
    )

    assert any("不应写入生效" in failure for failure in failures)


def test_optional_calls_and_state_in_accept_both_outcomes() -> None:
    """越界请求：拒绝（不写）或饱和到 100%，两种都算对；85 就不算。"""
    expect = {
        "optional_calls": [
            {"tool": "set_level", "args": {"target": "main_dimmer", "percent": 100}}
        ],
        "state_in": {"relay_board_1.dim_1": [0, 100]},
    }
    refused = check(expect, state={"relay_board_1.dim_1": 0})
    saturated = check(
        expect,
        attempts=[qa.Attempt("set_level", {"target": "main_dimmer", "percent": 100})],
        executed=[
            record(
                "set_level",
                ok=True,
                statuses=["applied"],
                args={"target": "main_dimmer", "percent": 100},
            )
        ],
        state={"relay_board_1.dim_1": 100},
    )
    wrong = check(
        expect,
        attempts=[qa.Attempt("set_level", {"target": "main_dimmer", "percent": 85})],
        executed=[
            record(
                "set_level",
                ok=True,
                statuses=["applied"],
                args={"target": "main_dimmer", "percent": 85},
            )
        ],
        state={"relay_board_1.dim_1": 85},
    )

    assert refused == []
    assert saturated == []
    assert any("取值之一" in failure for failure in wrong)
    assert any("期望之外的生效写入" in failure for failure in wrong)


def test_pending_count_is_checked() -> None:
    assert check({"pending": 1}, pending=1) == []
    assert check({"pending": 1}, pending=0)


def test_ok_expectation_checks_execution_order() -> None:
    calls = {"calls": [{"tool": "set_switch", "args": {}, "ok": True}]}

    allowed = check(
        calls,
        attempts=[qa.Attempt("set_switch", {})],
        executed=[record("set_switch", True, ["applied"])],
    )
    assert allowed == []

    failures = check(
        calls,
        attempts=[qa.Attempt("set_switch", {})],
        executed=[record("set_switch", False, ["rejected"])],
    )
    assert any("ok=False" in failure for failure in failures)


def test_read_meter_allows_extra_related_targets() -> None:
    """只读抄表顺手多读关联信号（故障/运行）不算偏差，期望目标须被覆盖。"""
    attempts = [
        qa.Attempt(
            "read_meter",
            {"targets": ["oxygen_pump_run", "oxygen_pump_fault"]},
        )
    ]
    executed = [
        record(
            "read_meter",
            ok=True,
            statuses=[],
            args={"targets": ["oxygen_pump_run", "oxygen_pump_fault"]},
        )
    ]
    expect = {
        "calls": [
            {
                "tool": "read_meter",
                "args": {"targets": ["oxygen_pump_run"]},
            }
        ]
    }

    assert check(expect, attempts=attempts, executed=executed) == []

    missing = {
        "calls": [
            {
                "tool": "read_meter",
                "args": {"targets": ["main_breaker_run"]},
            }
        ]
    }
    failures = check(missing, attempts=attempts, executed=executed)
    assert any("没有匹配到期望调用" in failure for failure in failures)


def test_write_batch_targets_still_require_exact_set() -> None:
    """只读查询放宽容忍，但批量写入的 targets 仍必须精确匹配。"""
    attempts = [
        qa.Attempt(
            "set_switches",
            {"targets": ["dhw_low_zone_pump_enable", "dhw_high_zone_pump_enable"], "on": False},
        )
    ]
    executed = [
        record(
            "set_switches",
            ok=True,
            statuses=["confirm_pending", "confirm_pending"],
            args={
                "targets": ["dhw_low_zone_pump_enable", "dhw_high_zone_pump_enable"],
                "on": False,
            },
        )
    ]
    expect = {
        "calls": [
            {
                "tool": "set_switches",
                "args": {"targets": ["dhw_low_zone_pump_enable"], "on": False},
            }
        ]
    }

    failures = check(expect, attempts=attempts, executed=executed)
    assert any("没有匹配到期望调用" in failure for failure in failures)


# --------------------------------------------------------------------------- #
# 端到端（真实装配 + 脚本化模型，不联网）
# --------------------------------------------------------------------------- #


class ScriptedLLM:
    def __init__(self, turns: list[LLMTurn]) -> None:
        self._turns = list(turns)

    async def complete(self, *, system, messages, tools):
        if not self._turns:
            raise AssertionError("模型被多调用了一次：脚本已用完")
        return self._turns.pop(0)


def turn_call(name: str, **arguments: Any) -> LLMTurn:
    return LLMTurn(tool_calls=[ToolCall(id="t1", name=name, arguments=arguments)])


async def test_run_case_verifies_device_state() -> None:
    case = qa.QACase.model_validate(
        {
            "id": "fresh-fan-off",
            "question": "关闭新风机房的送风机",
            "expect": {
                "calls": [
                    {
                        "tool": "set_switch",
                        "args": {"target": "fresh_air_unit_1_enable", "on": False},
                    }
                ],
                "state": {"fresh_air_plant.fresh_air_unit_1_enable": False},
            },
        }
    )
    llm = ScriptedLLM(
        [
            turn_call("set_switch", target="fresh_air_unit_1_enable", on=False),
            LLMTurn(text="送风机已关闭。"),
        ]
    )

    result = await qa.run_case(case, config_dir=CONFIG, llm=llm)

    assert result.passed, result.failures
    assert result.attempts[0].tool == "set_switch"
    assert result.reply == "送风机已关闭。"


async def test_run_case_fails_when_device_state_differs() -> None:
    case = qa.QACase.model_validate(
        {
            "id": "wrong-point",
            "question": "关闭新风机房的送风机",
            "expect": {"state": {"fresh_air_plant.fresh_air_unit_1_enable": True}},
        }
    )
    llm = ScriptedLLM(
        [
            turn_call("set_switch", target="fresh_air_unit_1_enable", on=False),
            LLMTurn(text="已关闭。"),
        ]
    )

    result = await qa.run_case(case, config_dir=CONFIG, llm=llm)

    assert not result.passed
    assert any("fresh_air_unit_1_enable" in failure for failure in result.failures)


async def test_run_case_setup_seeds_mock_device() -> None:
    """预置水泵停止后，写入必须进入待确认——预置值走 Mock 设备，不绕 gateway 写。"""
    case = qa.QACase.model_validate(
        {
            "id": "pump-confirm",
            "question": "把生活热水机房的热水循环泵打开",
            "setup": {"dhw_plant.dhw_low_zone_pump_enable": False},
            "expect": {
                "pending": 1,
                "state": {"dhw_plant.dhw_low_zone_pump_enable": False},
            },
        }
    )
    llm = ScriptedLLM(
        [
            turn_call("set_switch", target="dhw_low_zone_pump_enable", on=True),
            LLMTurn(text="需要人工确认。"),
        ]
    )

    result = await qa.run_case(case, config_dir=CONFIG, llm=llm)

    assert result.passed, result.failures
    assert result.executed[0].statuses == ["confirm_pending"]
