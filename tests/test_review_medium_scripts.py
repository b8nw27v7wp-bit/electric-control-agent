"""中优先级 code review 脚本修复的回归测试。

覆盖：sim_device --emit-config 安全覆盖与敏感文件过滤、hardware_check
fail-fast/确认 token/原始字范围、qa_suite 默认参数对齐与未执行调用假阳性、
soak 参数校验、word_order_probe None 比较、field_rehearsal 清理超时、
check.py 前端构建同步检查。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# sim_device
# --------------------------------------------------------------------------- #


def _make_emit_source(root: Path) -> Path:
    source = root / "source"
    (source / "devices").mkdir(parents=True)
    (source / "devices" / "d.yaml").write_text("id: d\n", encoding="utf-8")
    (source / "runtime.yaml").write_text(
        "state_refresh: {mode: poll}\naudit: {enabled: false}\n", encoding="utf-8"
    )
    (source / "llm.yaml").write_text("default: mock\n", encoding="utf-8")
    (source / "llm.local.yaml").write_text("api_key: sk-secret\n", encoding="utf-8")
    (source / "extra.local.yml").write_text("secret: nope\n", encoding="utf-8")
    (source / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
    return source


def test_emit_config_excludes_local_secrets_and_disables_scheduler(tmp_path: Path) -> None:
    sim = _load("sim_device_medium_test", "sim_device.py")
    source = _make_emit_source(tmp_path)
    target = tmp_path / "emitted"

    sim.emit_config(
        source, target, host="127.0.0.1", port=15020, units={"d": 1}, force=False
    )

    assert (target / "devices" / "d.yaml").is_file()
    assert (target / "runtime.yaml").is_file()
    assert not (target / "llm.local.yaml").exists()
    assert not (target / "extra.local.yml").exists()
    assert not (target / ".env").exists()
    runtime = yaml.safe_load((target / "runtime.yaml").read_text(encoding="utf-8"))
    assert runtime["state_refresh"]["mode"] == "pull"
    assert runtime["scheduler"]["enabled"] is False


def test_emit_config_force_rejects_dangerous_and_foreign_dirs(tmp_path: Path) -> None:
    sim = _load("sim_device_medium_test2", "sim_device.py")
    source = _make_emit_source(tmp_path)

    # 项目根 / 当前目录 / 源目录的上级都不能被 --force 删除
    for dangerous in (sim.ROOT, Path.cwd()):
        with pytest.raises(SystemExit):
            sim.emit_config(
                source, dangerous, host="127.0.0.1", port=1, units={}, force=True
            )
        assert dangerous.exists()

    # 源目录内部目标
    with pytest.raises(SystemExit):
        sim.emit_config(
            source,
            source / "nested",
            host="127.0.0.1",
            port=1,
            units={},
            force=True,
        )

    # 非空且不像模拟器生成目录的普通目录必须保留
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    marker = foreign / "important.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(SystemExit):
        sim.emit_config(
            source, foreign, host="127.0.0.1", port=1, units={}, force=True
        )
    assert marker.read_text(encoding="utf-8") == "keep"

    # 之前由 emit_config 生成的目录可以安全覆盖
    emitted = tmp_path / "emitted"
    sim.emit_config(source, emitted, host="127.0.0.1", port=1, units={}, force=False)
    sim.emit_config(source, emitted, host="127.0.0.1", port=2, units={}, force=True)
    assert (emitted / "devices" / "d.yaml").is_file()


# --------------------------------------------------------------------------- #
# hardware_check
# --------------------------------------------------------------------------- #


def _copy_config(tmp_path: Path) -> Path:
    target = tmp_path / "config"
    shutil.copytree(ROOT / "config", target, ignore=shutil.ignore_patterns("*.local.yaml"))
    runtime_path = target / "runtime.yaml"
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    runtime["state_refresh"]["mode"] = "pull"
    runtime["audit"]["enabled"] = False
    runtime.setdefault("scheduler", {})["enabled"] = False
    runtime_path.write_text(
        yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return target


def _run_hardware_check(
    config_dir: Path, *args: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", **(env_extra or {})}
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "hardware_check.py"),
            "--config",
            str(config_dir),
            "--json",
            *args,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )


@pytest.mark.parametrize("token", ["0x10000", "-1", "65536"])
def test_hardware_check_rejects_out_of_range_raw_words(token: str) -> None:
    script = _load("hardware_check_medium_test", "hardware_check.py")
    with pytest.raises(SystemExit):
        script._parse_raw_words(token)
    assert script._parse_raw_words("0x449E, 0x6800") == [0x449E, 0x6800]


def test_hardware_check_fail_fast_skips_writes_when_checks_fail(tmp_path: Path) -> None:
    config_dir = _copy_config(tmp_path)
    proc = _run_hardware_check(
        config_dir,
        "--device",
        "fresh_air_plant",
        "--expect",
        "fresh_air_plant.air_valve_1_setpoint=999",
        "--write",
        "fresh_air_plant.air_valve_1_setpoint=50",
    )

    assert proc.returncode == 1, proc.stderr
    report = json.loads(proc.stdout)
    assert report["writes"] == []
    assert any(
        "写入前置检查" in item["name"] and not item["ok"]
        for item in report["checks"]
    )


def test_hardware_check_high_risk_returns_confirm_token_and_replays(tmp_path: Path) -> None:
    config_dir = _copy_config(tmp_path)
    secret = {"SWITCHBOARD_CONFIRM_SECRET": "x" * 40}
    args = (
        "--device",
        "fresh_air_plant",
        "--risk",
        "high",
        "--write",
        "fresh_air_plant.air_valve_1_setpoint=50",
    )

    first = _run_hardware_check(config_dir, *args, env_extra=secret)
    assert first.returncode == 1, first.stderr
    report = json.loads(first.stdout)
    receipt = report["writes"][0]
    assert receipt["status"] == "confirm_pending"
    token = receipt["decision"]["confirm_token"]
    assert token
    assert any(
        "confirm_pending" in item["detail"] and "--confirm-token" in item["detail"]
        for item in report["checks"]
    )

    second = _run_hardware_check(
        config_dir, *args, "--confirm-token", token, env_extra=secret
    )
    assert second.returncode == 0, second.stderr + second.stdout
    confirmed = json.loads(second.stdout)
    assert confirmed["ok"] is True
    assert confirmed["writes"][0]["status"] == "applied"
    assert confirmed["writes"][0]["verified"] is True


# --------------------------------------------------------------------------- #
# qa_suite
# --------------------------------------------------------------------------- #


def _qa_module() -> ModuleType:
    return _load("qa_suite_medium_test", "qa_suite.py")


def test_qa_alignment_supports_defaulted_skill_args() -> None:
    qa = _qa_module()
    attempts = [
        qa.Attempt(tool="create_schedule", args={"skill": "set_switch"}),
    ]
    executed = [
        qa.Executed(
            tool="create_schedule",
            args={
                "skill": "set_switch",
                "when": "0 8 * * *",
                "name": "晨间开关",
            },
            ok=True,
            write=True,
            statuses=["applied"],
            summary="ok",
        )
    ]
    results = qa._align_results(attempts, executed)
    assert results == executed

    case = qa.QACase.model_validate(
        {
            "id": "probe",
            "question": "测试",
            "expect": {
                "calls": [
                    {
                        "tool": "create_schedule",
                        "args": {"skill": "set_switch"},
                        "ok": True,
                    }
                ]
            },
        }
    )
    failures = qa.check_case(
        case,
        attempts=attempts,
        executed=executed,
        reply="",
        pending=0,
        state={},
    )
    assert failures == []


def test_qa_unexecuted_attempt_does_not_satisfy_expected_call() -> None:
    qa = _qa_module()
    args = {"target": "fresh_air_unit_1_enable", "on": False}
    case = qa.QACase.model_validate(
        {
            "id": "probe",
            "question": "测试",
            "expect": {"calls": [{"tool": "set_switch", "args": args}]},
        }
    )
    failures = qa.check_case(
        case,
        attempts=[qa.Attempt(tool="set_switch", args=args)],
        executed=[],
        reply="",
        pending=0,
        state={"fresh_air_plant.fresh_air_unit_1_enable": True},
    )
    assert failures
    assert any("没有执行记录" in failure for failure in failures)


def test_qa_validate_checks_optional_calls_args(tmp_path: Path) -> None:
    qa = _qa_module()
    library_path = tmp_path / "library.yaml"
    library_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "cases": [
                    {
                        "id": "bad-optional",
                        "question": "测试",
                        "expect": {
                            "optional_calls": [
                                {
                                    "tool": "set_level",
                                    "args": {"target": "garage", "percent": 10},
                                }
                            ]
                        },
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    problems = qa.validate_library(qa.load_library(library_path), ROOT / "config")
    assert any("optional_calls" in problem and "garage" in problem for problem in problems)


def test_qa_retry_only_for_transient_vendor_errors() -> None:
    qa = _qa_module()
    assert qa._should_retry_error("LLMError: HTTP 500 upstream")
    assert qa._should_retry_error("TimeoutError: 模型调用超时")
    assert not qa._should_retry_error("ValueError: boom")
    assert not qa._should_retry_error(None)


# --------------------------------------------------------------------------- #
# soak / word_order_probe / field_rehearsal
# --------------------------------------------------------------------------- #


def test_soak_rejects_write_target_without_positive_interval() -> None:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "soak.py"),
            "--config",
            str(ROOT / "config"),
            "--duration",
            "0.2",
            "--write-every",
            "0",
            "--write-target",
            "fresh_air_plant.fresh_air_unit_1_enable",
            "--json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "--write-target" in proc.stderr or "--write-target" in proc.stdout
    assert "--write-every" in proc.stderr or "--write-every" in proc.stdout


def test_word_order_values_equal_handles_none() -> None:
    script = _load("word_order_probe_medium_test", "word_order_probe.py")
    assert script._values_equal(1.0, None) is False
    assert script._values_equal(None, 1.0) is False
    assert script._values_equal(None, None) is False
    assert script._values_equal(1.0, 1.0) is True


def test_field_rehearsal_stop_simulator_kills_on_timeout() -> None:
    script = _load("field_rehearsal_medium_test", "field_rehearsal.py")

    class FakeProc:
        returncode = None
        pid = 4242

        def __init__(self) -> None:
            self.terminated = False
            self.killed = False

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            if self.returncode is not None:
                return self.returncode
            await asyncio.sleep(999)
            return 0

    fake = FakeProc()
    warning = asyncio.run(script._stop_simulator(fake, timeout=0.05))  # type: ignore[arg-type]
    assert fake.terminated is True
    assert fake.killed is True
    assert warning is not None and "强制终止" in warning


# --------------------------------------------------------------------------- #
# check.py 前端同步检查
# --------------------------------------------------------------------------- #


def _touch(path: Path, content: str, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.utime(path, (mtime, mtime))


def test_frontend_sync_problem_detects_missing_asset_and_stale_build(tmp_path: Path) -> None:
    check = _load("check_medium_test", "check.py")
    frontend = tmp_path / "frontend"
    web = tmp_path / "web"
    _touch(frontend / "src" / "App.vue", "<template/>", 1_000)
    _touch(frontend / "index.html", "<html></html>", 1_000)
    _touch(
        web / "index.html",
        '<script src="/static/assets/app.js"></script>',
        2_000,
    )
    _touch(web / "assets" / "app.js", "console.log(1)", 2_000)
    assert check.frontend_sync_problem(frontend, web) is None

    # 源码比产物新 → 不同步
    os.utime(frontend / "src" / "App.vue", (3_000, 3_000))
    problem = check.frontend_sync_problem(frontend, web)
    assert problem is not None and "源码比" in problem

    # index.html 引用的资源缺失 → 不同步
    (web / "assets" / "app.js").unlink()
    problem = check.frontend_sync_problem(frontend, web)
    assert problem is not None and "缺少" in problem
