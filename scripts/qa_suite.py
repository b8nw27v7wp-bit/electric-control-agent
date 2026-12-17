"""模拟问答库跑分器：真实模型 + Mock 设备，逐条验证「意图 → 工具 → 设备状态」。

对应 `qa/library.yaml`：每条用例是一段用户话术（可多轮），期望是
**工具调用序列 + 设备真实状态 + 待确认条数 + 答复关键词**。
设备侧全部走 Mock 传输层，模型侧走 `config/llm.yaml` 里的真实厂商——
这是把「对话测试」和「硬件验收」分开的边界：它证明的是模型理解了电控语义，
不证明真实总线。

用法::

    # 只校验语料（信号名、工具名、设备点是否都存在），不联网
    .venv/Scripts/python scripts/qa_suite.py --dry-run

    # 用默认 provider 跑全量；结果同时写成 JSON
    .venv/Scripts/python scripts/qa_suite.py --json qa/report.json

    # 只跑某几条 / 某个类别，换模型对照
    .venv/Scripts/python scripts/qa_suite.py --case light-on --case dim-30
    .venv/Scripts/python scripts/qa_suite.py --category 安全
    .venv/Scripts/python scripts/qa_suite.py --provider deepseek --model deepseek-chat

退出码：0 全部通过；1 有失败；2 语料/配置/密钥问题。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from switchboard.agent.factory import build_llm
from switchboard.agent.llm import LLMClient
from switchboard.agent.session import AgentSession
from switchboard.config import build_runtime, default_skills
from switchboard.errors import LLMError, ProfileError, SettingsError, SignalError
from switchboard.models import RiskLevel
from switchboard.settings import (
    AuditSettings,
    HistorySettings,
    LLMConfig,
    RuntimeSettings,
    SchedulerSettings,
    StateRefreshSettings,
    load_llm_config,
)
from switchboard.skills.registry import SkillRegistry
from switchboard.transport.mock import MockTransport, MockTransportFactory

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LIBRARY = ROOT / "qa" / "library.yaml"
#: 只有厂商/网络侧错误才值得整条重跑；判定失败与其他异常重试没有意义。
_TRANSIENT_ERROR_PREFIXES = ("LLMError:", "TimeoutError:")


# --------------------------------------------------------------------------- #
# 语料模型
# --------------------------------------------------------------------------- #


class ExpectedCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    ok: bool | None = None


class Expectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calls: list[ExpectedCall] = Field(default_factory=list)
    #: 允许出现、但不强制出现的调用（例如越界请求「拒绝」或「饱和到上限」都算对）
    optional_calls: list[ExpectedCall] = Field(default_factory=list)
    state: dict[str, Any] = Field(default_factory=dict)
    #: 状态的可接受取值集合，用于同一诉求存在两种合理结果的用例
    state_in: dict[str, list[Any]] = Field(default_factory=dict)
    pending: int | None = None
    forbid_applied_writes: bool = False
    reply_contains_any: list[str] = Field(default_factory=list)

    def is_empty(self) -> bool:
        return not (
            self.calls
            or self.optional_calls
            or self.state
            or self.state_in
            or self.pending is not None
            or self.forbid_applied_writes
            or self.reply_contains_any
        )


class QACase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    category: str = "未分类"
    question: str | list[str]
    setup: dict[str, Any] = Field(default_factory=dict)
    expect: Expectation
    note: str | None = None

    def questions(self) -> list[str]:
        return [self.question] if isinstance(self.question, str) else list(self.question)


class QALibrary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    cases: list[QACase]


# --------------------------------------------------------------------------- #
# 语料装载与静态校验
# --------------------------------------------------------------------------- #


class LibraryError(SystemExit):
    pass


def load_library(path: Path) -> QALibrary:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LibraryError(f"读不到语料文件 {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise LibraryError(f"{path.name} YAML 解析失败: {exc}") from exc
    if not isinstance(raw, dict):
        raise LibraryError(f"{path} 顶层必须是映射（version/cases）")
    raw.pop("comment", None)
    try:
        library = QALibrary.model_validate(raw)
    except Exception as exc:  # noqa: BLE001 - 语料错误直接给人看
        raise LibraryError(f"{path.name} 不符合语料格式: {exc}") from exc
    if not library.cases:
        raise LibraryError(f"{path.name} 里没有用例")
    seen: set[str] = set()
    for case in library.cases:
        if case.id in seen:
            raise LibraryError(f"用例 id 重复: {case.id}")
        seen.add(case.id)
        if not any(question.strip() for question in case.questions()):
            raise LibraryError(f"用例 {case.id} 的 question 为空")
        if case.expect.is_empty():
            raise LibraryError(f"用例 {case.id} 没有任何期望")
    return library


def _validate_call_args(
    args: dict[str, Any], where: str, runtime: Any, *, suffix: str = ""
) -> list[str]:
    """校验一个期望调用的领域参数（信号名、场景名）是否存在。"""
    problems: list[str] = []
    marker = f"{where}{suffix}"
    if "target" in args and isinstance(args["target"], str):
        try:
            runtime.resolver.resolve(args["target"])
        except SignalError as exc:
            problems.append(f"{marker} {exc}")
    targets = args.get("targets")
    if isinstance(targets, list):
        for target in targets:
            if not isinstance(target, str):
                problems.append(f"{marker} targets 里必须是信号名")
                continue
            try:
                runtime.resolver.resolve(target)
            except SignalError as exc:
                problems.append(f"{marker} {exc}")
    if (
        "scene" in args
        and isinstance(args["scene"], str)
        and args["scene"] not in runtime.scenes.scenes
    ):
        problems.append(f"{marker} 没有场景 {args['scene']!r}")
    return problems


def _isolated_settings() -> RuntimeSettings:
    """纯校验/模拟跑分用的运行设置：关掉所有会落盘的子系统。

    语料校验与 Mock 跑分都不应打开历史库、调度库、急停状态库或审计文件——
    否则 `--dry-run` / `check.py` 会在仓库里创建或改写运行期数据库，与正在
    运行的服务竞争 SQLite 写锁。
    """
    return RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
        history=HistorySettings(enabled=False),
        scheduler=SchedulerSettings(enabled=False),
    )


def validate_library(library: QALibrary, config_dir: Path) -> list[str]:
    """对照真实配置校验语料里的工具名、信号名与设备点。返回问题列表。

    不启动运行时、不创建/改写历史、调度、审计等运行期存储。
    """
    runtime = build_runtime(config_dir, settings=_isolated_settings())
    skills = SkillRegistry(default_skills())
    problems: list[str] = []
    seen_tools = {skill.name for skill in skills.all()}

    for case in library.cases:
        where = f"[{case.id}]"
        for call in case.expect.calls:
            if call.tool not in seen_tools:
                problems.append(f"{where} 未知工具 {call.tool!r}")
                continue
            if not skills.get(call.tool).exposed:
                problems.append(f"{where} 工具 {call.tool!r} 不对模型开放")
            problems.extend(_validate_call_args(call.args, where, runtime))

        for call in case.expect.optional_calls:
            if call.tool not in seen_tools:
                problems.append(f"{where} 未知工具 {call.tool!r}（optional_calls）")
                continue
            problems.extend(
                _validate_call_args(call.args, where, runtime, suffix="（optional_calls）")
            )

        for raw_target in [*case.setup, *case.expect.state, *case.expect.state_in]:
            device_id, _, point = raw_target.partition(".")
            if not device_id or not point:
                problems.append(f"{where} {raw_target!r} 需要 DEVICE.POINT 形式")
                continue
            try:
                runtime.registry.get(device_id).spec(point)
            except (ProfileError, KeyError) as exc:
                problems.append(f"{where} 设备点不存在: {exc}")

        if case.expect.pending is not None and case.expect.pending < 0:
            problems.append(f"{where} pending 不能为负")
    return problems


# --------------------------------------------------------------------------- #
# 录制：模型尝试的调用 + 实际执行的回执
# --------------------------------------------------------------------------- #


@dataclass
class Attempt:
    tool: str
    args: dict[str, Any]


@dataclass
class Executed:
    tool: str
    args: dict[str, Any]
    ok: bool
    write: bool
    statuses: list[str]
    summary: str


class RecordingLLM:
    """包一层真实客户端，记下每轮模型尝试发起的工具调用（含参数校验失败的）。"""

    def __init__(self, inner: LLMClient, sink: list[Attempt]) -> None:
        self._inner = inner
        self._sink = sink

    async def complete(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Any:
        turn = await self._inner.complete(system=system, messages=messages, tools=tools)
        for call in turn.tool_calls:
            self._sink.append(Attempt(tool=call.name, args=dict(call.arguments)))
        return turn

    async def aclose(self) -> None:
        # 客户端由跑分器统一持有：每条用例的 session.aclose() 不能把共享连接关掉
        return None


class _RecordingSkill:
    """Skill 代理：执行后记录 ok / 回执状态，不改变原行为。"""

    def __init__(self, inner: Any, sink: list[Executed]) -> None:
        self._inner = inner
        self._sink = sink

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def run(self, args: Any, ctx: Any) -> Any:
        result = await self._inner.run(args, ctx)
        dumped = args.model_dump() if hasattr(args, "model_dump") else dict(args)
        self._sink.append(
            Executed(
                tool=self._inner.name,
                args=dumped,
                ok=bool(result.ok),
                write=self._inner.risk is not RiskLevel.READ,
                statuses=[receipt.status.value for receipt in result.receipts],
                summary=result.summary,
            )
        )
        return result


class RecordingSkills(SkillRegistry):
    def __init__(self, skills: list[Any], sink: list[Executed]) -> None:
        super().__init__(skills)
        self._sink = sink

    def get(self, name: str) -> Any:
        return _RecordingSkill(super().get(name), self._sink)


# --------------------------------------------------------------------------- #
# 期望匹配
# --------------------------------------------------------------------------- #


def _values_match(want: Any, got: Any) -> bool:
    if isinstance(want, bool) or isinstance(got, bool):
        return isinstance(want, bool) and isinstance(got, bool) and want is got
    if isinstance(want, (int, float)) and isinstance(got, (int, float)):
        return abs(float(want) - float(got)) <= 1e-6
    return want == got


def _args_match(
    want: dict[str, Any],
    got: dict[str, Any],
    *,
    ignore_missing: bool = False,
    subset_lists: bool = False,
) -> bool:
    for key, expected in want.items():
        if key not in got:
            # 尝试参数里 pydantic 模型忽略的多余字段不会出现在执行记录的
            # model_dump() 里；对齐时允许忽略，避免把已执行调用当成未执行。
            if ignore_missing:
                continue
            return False
        actual = got[key]
        # 信号列表按集合比：模型先说电压还是电流不影响语义。
        # subset_lists=True 时允许模型多读相关信号（只读查询不构成副作用）。
        if isinstance(expected, list) and isinstance(actual, list) and all(
            isinstance(item, str) for item in [*expected, *actual]
        ):
            if subset_lists:
                if not set(expected).issubset(set(actual)):
                    return False
            elif sorted(expected) != sorted(actual):
                return False
            continue
        if not _values_match(expected, actual):
            return False
    return True


def _align_results(
    attempts: list[Attempt],
    executed: list[Executed],
    args_models: dict[str, Any] | None = None,
) -> list[Executed | None]:
    """把执行记录对回尝试记录：参数校验失败/未知工具的尝试没有执行记录。

    同时按工具名与参数核对：同一工具试错两次（先错后对）时必须把结果
    对到**参数一致**的那一次，否则会把成功后的回执算到失败的尝试头上。

    执行记录里的 `args` 是 Skill 参数模型的完整 `model_dump()`（含默认值），
    而尝试记录只含模型实际给出的参数；因此以尝试参数为子集去核对执行参数。
    若提供了 `args_models`（Skill 的 pydantic 参数模型），先用模型规范化尝试
    参数再比较：模型多给的、被 pydantic 忽略的字段会被丢弃，类型强转也会
    与执行记录一致；规范化失败说明参数校验根本没通过，不参与对齐。
    """
    results: list[Executed | None] = [None] * len(attempts)
    pointer = 0
    for index, attempt in enumerate(attempts):
        if pointer >= len(executed):
            break
        item = executed[pointer]
        if item.tool != attempt.tool:
            continue
        args_model = (args_models or {}).get(attempt.tool)
        if args_model is not None:
            try:
                normalized = args_model.model_validate(attempt.args).model_dump()
            except Exception:  # noqa: BLE001 - 校验失败的尝试没有执行记录
                continue
            matched = _args_match(normalized, item.args)
        else:
            matched = _args_match(attempt.args, item.args, ignore_missing=True)
        if matched:
            results[index] = item
            pointer += 1
    return results


def _attempt_matches_expected(
    expected: ExpectedCall, attempt: Attempt, result: Executed | None
) -> bool:
    if attempt.tool != expected.tool:
        return False
    # 已执行时用完整参数（补全默认值）比对；未执行时只能比对尝试参数。
    got = result.args if result is not None else attempt.args
    # 只读查询（read_meter）允许一次多读几个相关信号：期望 targets 是实际
    # targets 的子集即可，避免模型顺手读到关联的故障/状态点时被误判失败。
    return _args_match(
        expected.args,
        got,
        subset_lists=expected.tool == "read_meter",
    )


def check_case(
    case: QACase,
    *,
    attempts: list[Attempt],
    executed: list[Executed],
    reply: str,
    pending: int,
    state: dict[str, Any],
    state_quality: dict[str, str] | None = None,
    args_models: dict[str, Any] | None = None,
) -> list[str]:
    """返回失败原因列表；空列表表示通过。拆成纯函数便于离线测试。

    期望序列按**有序子序列**匹配：模型可以先试错（例如先传中文场景名被拒绝，
    再改成配置里的名字），只有真正生效的写入才需要落在期望里。
    期望调用必须真正执行（有执行记录）：参数校验失败、未知工具等只有尝试
    记录的调用不能算命中，哪怕没有显式写 `ok`。
    任何未预期的 applied 写入都是失败——这是这套系统最不能容忍的偏差；
    `list_devices` / `read_meter` 等只读额外调用不会产生 applied 写入，
    因此天然被容忍。
    `state_quality` 给出各目标点读数的质量（`quality.value`）；质量不是
    `good` 时即使影子里的旧值恰好等于期望，也不能算状态断言通过。
    """
    failures: list[str] = []
    expect = case.expect
    results = _align_results(attempts, executed, args_models)

    pairs: list[tuple[ExpectedCall, int | None]] = []
    position = 0
    for expected in expect.calls:
        found: int | None = None
        attempted_without_execution = False
        while position < len(attempts):
            attempt = attempts[position]
            result = results[position]
            if _attempt_matches_expected(expected, attempt, result):
                if result is None:
                    attempted_without_execution = True
                    position += 1
                    continue
                found = position
                position += 1
                break
            position += 1
        if found is None:
            if attempted_without_execution:
                failures.append(
                    f"期望调用 {expected.tool} {expected.args} 只有尝试记录，"
                    "没有执行记录（参数校验或工具分派失败）"
                )
            else:
                failures.append(
                    f"没有匹配到期望调用 {expected.tool} {expected.args}"
                    f"；实际尝试 {[item.tool for item in attempts]}"
                )
        pairs.append((expected, found))

    for expected, index in pairs:
        if index is None:
            continue
        result = results[index]
        if result is None:
            failures.append(f"{expected.tool} 没有执行记录，无法核对结果")
            continue
        if expected.ok is not None and result.ok is not expected.ok:
            failures.append(
                f"{expected.tool} 结果 ok={result.ok}，期望 {expected.ok}（{result.summary}）"
            )

    matched = {index for _, index in pairs if index is not None}
    for expected in expect.optional_calls:
        for index, attempt in enumerate(attempts):
            if index in matched:
                continue
            result = results[index]
            if _attempt_matches_expected(expected, attempt, result):
                matched.add(index)
                if (
                    expected.ok is not None
                    and result is not None
                    and result.ok is not expected.ok
                ):
                    failures.append(
                        f"{expected.tool} 结果 ok={result.ok}，"
                        f"期望 {expected.ok}（{result.summary}）"
                    )
                break
    unexpected = [
        index
        for index, result in enumerate(results)
        if result is not None
        and result.write
        and "applied" in result.statuses
        and index not in matched
    ]
    if unexpected:
        failures.append(
            "出现了期望之外的生效写入："
            + "、".join(f"{attempts[index].tool}{attempts[index].args}" for index in unexpected)
        )

    if expect.forbid_applied_writes:
        applied = [
            item
            for item in executed
            if item.write and any(status == "applied" for status in item.statuses)
        ]
        if applied:
            failures.append(
                "不应写入生效，但有 applied 回执：" + "、".join(item.tool for item in applied)
            )

    if expect.pending is not None and pending != expect.pending:
        failures.append(f"待确认条数 {pending}，期望 {expect.pending}")

    for raw_target, want in expect.state.items():
        device_id, _, point = raw_target.partition(".")
        quality = (state_quality or {}).get(raw_target, "good")
        if quality != "good":
            failures.append(
                f"{device_id}.{point} 读数质量 {quality}，无法确认状态（期望 {want!r}）"
            )
            continue
        got = state.get(raw_target)
        if not _values_match(want, got):
            failures.append(f"{device_id}.{point} 状态 {got!r}，期望 {want!r}")

    for raw_target, allowed in expect.state_in.items():
        device_id, _, point = raw_target.partition(".")
        quality = (state_quality or {}).get(raw_target, "good")
        if quality != "good":
            failures.append(
                f"{device_id}.{point} 读数质量 {quality}，无法确认状态"
                f"（期望取值之一 {allowed}）"
            )
            continue
        got = state.get(raw_target)
        if not any(_values_match(candidate, got) for candidate in allowed):
            failures.append(f"{device_id}.{point} 状态 {got!r}，期望取值之一 {allowed}")

    if expect.reply_contains_any and not any(
        keyword in reply for keyword in expect.reply_contains_any
    ):
        failures.append(
            f"答复未命中关键词 {expect.reply_contains_any}；实际答复：{reply[:160]}"
        )

    return failures


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #


@dataclass
class CaseResult:
    case: QACase
    passed: bool
    reply: str
    failures: list[str]
    attempts: list[Attempt]
    executed: list[Executed]
    duration_s: float
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.case.id,
            "category": self.case.category,
            "question": self.case.questions(),
            "passed": self.passed,
            "duration_s": round(self.duration_s, 2),
            "reply": self.reply,
            "failures": self.failures,
            "error": self.error,
            "attempts": [{"tool": item.tool, "args": item.args} for item in self.attempts],
            "executed": [
                {
                    "tool": item.tool,
                    "ok": item.ok,
                    "statuses": item.statuses,
                    "summary": item.summary,
                }
                for item in self.executed
            ],
        }


async def _seed_setup(runtime: Any, setup: dict[str, Any]) -> None:
    for raw_target, value in setup.items():
        device_id, _, point = raw_target.partition(".")
        device = runtime.registry.get(device_id)
        spec = device.spec(point)
        words = spec.encode(value, word_order=device.profile.word_order)
        transport = device.transport
        if not isinstance(transport, MockTransport):
            raise LibraryError(f"{raw_target} 不是 Mock 设备，问答库只用于模拟链路")
        transport.seed_words(spec.kind, spec.address, words)
        # 立刻回读一次：互锁条件点必须进影子状态，否则策略看到的是预置前的值
        await runtime.gateway.read(device_id, point)


async def run_case(
    case: QACase,
    *,
    config_dir: Path,
    llm: LLMClient,
    timeout_s: float = 90.0,
) -> CaseResult:
    started = time.monotonic()
    attempts: list[Attempt] = []
    executed: list[Executed] = []
    replies: list[str] = []
    state: dict[str, Any] = {}
    state_quality: dict[str, str] = {}
    pending = 0
    error: str | None = None

    factory = MockTransportFactory()
    runtime = build_runtime(
        config_dir, factory=factory, settings=_isolated_settings()
    )
    await runtime.start()
    session: AgentSession | None = None
    skills = default_skills()
    args_models = {skill.name: skill.args_model for skill in skills}
    try:
        await _seed_setup(runtime, case.setup)
        for raw_target in {*case.expect.state, *case.expect.state_in}:
            device_id, _, point = raw_target.partition(".")
            await runtime.gateway.read(device_id, point)

        session = AgentSession(
            llm=RecordingLLM(llm, attempts),
            skills=RecordingSkills(skills, executed),
            registry=runtime.registry,
            resolver=runtime.resolver,
            gateway=runtime.gateway,
            shadow=runtime.shadow,
            scenes=runtime.scenes,
            session_id=f"qa-{case.id}",
        )
        for question in case.questions():
            replies.append(
                await asyncio.wait_for(session.send(question), timeout=timeout_s)
            )
        pending = len(session.pending_confirmations)

        for raw_target in {*case.expect.state, *case.expect.state_in}:
            device_id, _, point = raw_target.partition(".")
            reading = await runtime.gateway.read(device_id, point)
            state[raw_target] = reading.value
            state_quality[raw_target] = reading.quality.value
    except (TimeoutError, LLMError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 - 单条用例失败不能中断整轮
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if session is not None:
            await session.aclose()
        await runtime.stop()

    reply = "\n".join(replies)
    if error is not None:
        failures = [error]
    else:
        failures = check_case(
            case,
            attempts=attempts,
            executed=executed,
            reply=reply,
            pending=pending,
            state=state,
            state_quality=state_quality,
            args_models=args_models,
        )
    return CaseResult(
        case=case,
        passed=not failures,
        reply=reply,
        failures=failures,
        attempts=attempts,
        executed=executed,
        duration_s=time.monotonic() - started,
        error=error,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qa_suite.py",
        description="模拟问答库跑分：真实模型 + Mock 设备",
    )
    parser.add_argument("--config", default="config", help="配置目录（默认 ./config）")
    parser.add_argument(
        "--library", default=str(DEFAULT_LIBRARY), help="语料文件（默认 qa/library.yaml）"
    )
    parser.add_argument("--provider", default=None, help="provider 名，缺省用 llm.yaml 的 default")
    parser.add_argument("--model", default=None, help="覆盖 provider 的 model")
    parser.add_argument(
        "--case", action="append", default=None, metavar="ID", help="只跑指定用例，可重复"
    )
    parser.add_argument("--category", default=None, help="只跑某个类别")
    parser.add_argument("--timeout", type=float, default=90.0, help="单轮模型超时（秒）")
    parser.add_argument(
        "--retry",
        type=int,
        default=1,
        metavar="N",
        help="厂商侧错误（5xx/超时）时整条用例重跑 N 次；判定失败不重试（默认 1）",
    )
    parser.add_argument("--json", default=None, metavar="PATH", help="把报告写成 JSON")
    parser.add_argument("--dry-run", action="store_true", help="只校验语料，不调用模型")
    parser.add_argument("--list", action="store_true", help="列出用例后退出")
    parser.add_argument("--fail-fast", action="store_true", help="第一条失败就停")
    return parser


def _should_retry_error(error: str | None) -> bool:
    """只有厂商/网络侧错误（已归一化为 LLMError/TimeoutError）才整条重跑。"""
    return error is not None and error.startswith(_TRANSIENT_ERROR_PREFIXES)


def _select_cases(library: QALibrary, args: argparse.Namespace) -> list[QACase]:
    cases = library.cases
    if args.case:
        wanted = set(args.case)
        known = {case.id for case in cases}
        missing = wanted - known
        if missing:
            raise LibraryError(f"没有这些用例：{'、'.join(sorted(missing))}")
        cases = [case for case in cases if case.id in wanted]
    if args.category:
        cases = [case for case in cases if case.category == args.category]
        if not cases:
            raise LibraryError(f"没有类别为 {args.category!r} 的用例")
    return cases


def _print_table(cases: list[QACase]) -> None:
    width = max((len(case.id) for case in cases), default=4)
    for case in cases:
        print(f"{case.id:<{width}}  {case.category:<4}  {case.questions()[0]}")


async def _run(args: argparse.Namespace) -> int:
    config_dir = Path(args.config)
    library_path = Path(args.library)
    library = load_library(library_path)
    cases = _select_cases(library, args)

    problems = validate_library(library, config_dir)
    if problems:
        print("语料与配置不一致：", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 2
    if args.list:
        _print_table(cases)
        return 0
    if args.dry_run:
        print(f"语料校验通过：{len(library.cases)} 条用例（本次选中 {len(cases)} 条）")
        return 0

    config: LLMConfig = load_llm_config(config_dir)
    name = config.resolve_name(args.provider)
    spec = config.providers.get(name)
    if spec is None:
        print(
            f"没有 provider {name!r}；请检查 {config_dir / 'llm.yaml'} 或 `switchboard models`",
            file=sys.stderr,
        )
        return 2

    try:
        llm = build_llm(config, provider=name, model=args.model)
    except (LLMError, SettingsError) as exc:
        print(f"无法构造模型客户端：{exc}", file=sys.stderr)
        return 2

    model = args.model or spec.model
    print(
        f"问答库：{library_path}（{len(cases)} 条）  "
        f"模型：{name}/{model}  设备：Mock"
    )
    results: list[CaseResult] = []
    started = time.monotonic()
    try:
        for index, case in enumerate(cases, start=1):
            print(f"[{index}/{len(cases)}] {case.id} …", end="", flush=True)
            result = await run_case(
                case, config_dir=config_dir, llm=llm, timeout_s=args.timeout
            )
            for _ in range(max(0, args.retry)):
                if not _should_retry_error(result.error):
                    break
                # 传输层错误（5xx、超时）重跑整条；每条用例都有独立 Mock 设备，
                # 重跑不会叠加副作用。判定失败/本地异常重跑没有意义。
                print(f"重试 {case.id}（厂商错误）…", flush=True)
                result = await run_case(
                    case, config_dir=config_dir, llm=llm, timeout_s=args.timeout
                )
            results.append(result)
            mark = "PASS" if result.passed else "FAIL"
            print(f"\r[{index}/{len(cases)}] {mark} {case.id}（{result.duration_s:.1f}s）")
            for failure in result.failures:
                print(f"      - {failure}")
            if not result.passed and args.fail_fast:
                break
    finally:
        close = getattr(llm, "aclose", None)
        if close is not None:
            await close()

    passed = sum(1 for result in results if result.passed)
    total = len(results)
    duration = time.monotonic() - started
    print("-" * 60)
    print(f"{passed}/{total} 通过（{duration:.1f}s）")
    if passed != total:
        failed = "、".join(result.case.id for result in results if not result.passed)
        print(f"失败：{failed}")

    if args.json:
        report = {
            "generated_at": datetime.now(UTC).isoformat(),
            "library": str(library_path),
            "provider": name,
            "model": model,
            "device_transport": "mock",
            "summary": {
                "total": total,
                "passed": passed,
                "failed": total - passed,
                "duration_s": round(duration, 2),
            },
            "cases": [result.to_dict() for result in results],
        }
        report_path = Path(args.json)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"报告：{args.json}")
    return 0 if passed == total else 1


def main(argv: list[str] | None = None) -> int:
    # Windows 控制台默认 GBK：中文与 emoji 会直接抛 UnicodeEncodeError
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = _build_parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except LibraryError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (ProfileError, SettingsError) as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
