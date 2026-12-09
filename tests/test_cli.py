"""CLI 端到端行为（R1 / R2 / R3 / R8）。

这些用例直接调用 `cli.main()`，用临时 config 目录跑 mock 传输层：
验证退出码、`read --raw` 的输出字段、`chat --offline` 的真实工具分发，
以及 `selftest` 对审计降级的 fail-closed。
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from switchboard import cli
from switchboard.agent.llm import EchoLLM, LLMTurn, ToolCall

ROOT = Path(__file__).resolve().parent.parent


def make_config(tmp_path: Path) -> Path:
    """复制仓库 config，改成 pull 刷新 + 关闭审计，避免测试写仓库 audit/。"""
    target = tmp_path / "config"
    shutil.copytree(ROOT / "config", target)
    runtime_path = target / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime["state_refresh"]["mode"] = "pull"
    runtime["audit"]["enabled"] = False
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return target


def make_little_config(tmp_path: Path) -> Path:
    config_dir = tmp_path / "little"
    devices = config_dir / "devices"
    devices.mkdir(parents=True)
    (devices / "little.yaml").write_text(
        """
id: little
transport:
  kind: mock
  initial:
    power: 3.2
word_order: little
points:
  power: {kind: holding_register, address: 0, dtype: float32, unit: kW}
""",
        encoding="utf-8",
    )
    (config_dir / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\naudit:\n  enabled: false\n",
        encoding="utf-8",
    )
    return config_dir


# --------------------------------------------------------------------------- #
# R1：跳过回读必须非零退出
# --------------------------------------------------------------------------- #


def test_set_no_verify_exits_nonzero(tmp_path, capsys) -> None:
    code = cli.main(
        [
            "set",
            "relay_board_1",
            "relay_3",
            "on",
            "--no-verify",
            "--config",
            str(make_config(tmp_path)),
        ]
    )

    captured = capsys.readouterr()
    assert code == 1, "没有回读证据不能按成功退出"
    assert "回读未校验" in captured.out


def test_set_with_verify_exits_zero(tmp_path, capsys) -> None:
    code = cli.main(
        [
            "set",
            "relay_board_1",
            "relay_3",
            "on",
            "--config",
            str(make_config(tmp_path)),
        ]
    )

    assert code == 0
    assert "已执行" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# R8：read --raw
# --------------------------------------------------------------------------- #


def test_read_raw_prints_address_dtype_and_word_order(tmp_path, capsys) -> None:
    code = cli.main(
        [
            "read",
            "energy_meter",
            "power_total",
            "--raw",
            "--config",
            str(make_config(tmp_path)),
        ]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "address=100" in out
    assert "dtype=float32" in out
    assert "word_order=big" in out
    assert "read_at=" in out
    assert "raw=[0x404C 0xCCCD]" in out, "big 字序：高字在前"


def test_read_raw_reports_little_word_order(tmp_path, capsys) -> None:
    code = cli.main(
        ["read", "little", "power", "--raw", "--config", str(make_little_config(tmp_path))]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "word_order=little" in out
    assert "raw=[0xCCCD 0x404C]" in out, "little 字序：低字在前"


# --------------------------------------------------------------------------- #
# R8：chat --offline 的真实工具分发
# --------------------------------------------------------------------------- #


@pytest.fixture
def stdin_lines(monkeypatch) -> Iterator[None]:
    lines = iter(["读一下总功率", "exit"])

    def fake_input(_prompt: str = "") -> str:
        return next(lines)

    monkeypatch.setattr("builtins.input", fake_input)
    yield


def test_chat_offline_dispatches_skill_through_gateway(
    tmp_path, capsys, stdin_lines, monkeypatch
) -> None:
    """离线模式也必须真的走一次 skill → gateway → tool_result。"""

    def scripted() -> EchoLLM:
        return EchoLLM(
            turns=[
                LLMTurn(
                    tool_calls=[
                        ToolCall(
                            id="t1",
                            name="read_meter",
                            arguments={"targets": ["total_power"]},
                        )
                    ]
                )
            ]
        )

    monkeypatch.setattr(cli, "EchoLLM", scripted)

    code = cli.main(["chat", "--offline", "--config", str(make_config(tmp_path))])

    out = capsys.readouterr().out
    assert code == 0
    assert "[echo]" in out
    assert "total_power = 3.2" in out, "工具结果必须来自真实读数，而不是回显输入"
    assert '"quality": "good"' in out


# --------------------------------------------------------------------------- #
# R2：selftest 对审计降级 fail-closed
# --------------------------------------------------------------------------- #


def test_selftest_fails_when_audit_is_degraded(tmp_path, capsys) -> None:
    config_dir = make_config(tmp_path)
    runtime_path = config_dir / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    bad_path = tmp_path / "audit-blocked"
    bad_path.mkdir()  # 目录不能被当作文件打开
    runtime["audit"] = {"enabled": True, "path": str(bad_path)}
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    code = cli.main(["selftest", "--config", str(config_dir)])

    out = capsys.readouterr().out
    assert code == 1, "审计落盘降级时 selftest 必须失败"
    assert "[FAIL] 审计记录完整且未降级" in out
    assert "审计降级" in out


def test_selftest_passes_with_healthy_audit(tmp_path, capsys) -> None:
    config_dir = make_config(tmp_path)
    runtime_path = config_dir / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime["audit"] = {"enabled": True, "path": str(tmp_path / "audit" / "a.jsonl")}
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    code = cli.main(["selftest", "--config", str(config_dir)])

    out = capsys.readouterr().out
    assert code == 0
    assert "8/8 通过" in out


def test_selftest_fails_when_audit_degrades_during_stop(tmp_path, capsys, monkeypatch) -> None:
    """排空阶段才暴露的审计降级也必须让 selftest 失败：检查必须发生在 stop 之后。"""
    from switchboard.policy.audit import JsonlSink

    original_stop = JsonlSink.stop

    async def stop_then_degrade(self) -> None:
        await original_stop(self)
        self._mark_degraded("模拟排空超时")

    monkeypatch.setattr(JsonlSink, "stop", stop_then_degrade)

    config_dir = make_config(tmp_path)
    runtime_path = config_dir / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime["audit"] = {"enabled": True, "path": str(tmp_path / "audit" / "a.jsonl")}
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    code = cli.main(["selftest", "--config", str(config_dir)])

    out = capsys.readouterr().out
    assert code == 1
    assert "[FAIL] 审计记录完整且未降级" in out
    assert "模拟排空超时" in out
