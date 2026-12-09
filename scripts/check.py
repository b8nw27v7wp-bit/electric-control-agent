"""一键质量门：pytest → ruff → ruff format → mypy（可选 selftest）。

用法::

    .venv/Scripts/python scripts/check.py            # 静态检查与测试
    .venv/Scripts/python scripts/check.py --full     # 追加 switchboard selftest
    .venv/Scripts/python scripts/check.py -k audit   # 参数透传给 pytest

为什么是脚本而不是 CI 配置：本机没有 CI，一个能复现全部检查的入口比 YAML 有用。
每一步都用**当前解释器**（`sys.executable`）跑，避免 PATH 里 3.14 和项目 3.12 混用。
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_step(name: str, cmd: list[str]) -> tuple[bool, float]:
    print(f"\n=== {name} ===", flush=True)
    print("$ " + " ".join(cmd), flush=True)
    started = time.monotonic()
    proc = subprocess.run(cmd, cwd=ROOT, check=False)
    elapsed = time.monotonic() - started
    ok = proc.returncode == 0
    print(f"--- {name}: {'PASS' if ok else 'FAIL'} ({elapsed:.1f}s)", flush=True)
    return ok, elapsed


def main(argv: list[str]) -> int:
    full = "--full" in argv
    # 除 --full 外的参数原样透传：`-k audit` 的取值不是以 - 开头，
    # 只按前缀筛选会把值丢掉，pytest 收到孤立的 `-k` 直接报参数错误。
    extra_pytest = [a for a in argv if a != "--full"]

    steps: list[tuple[str, list[str]]] = [
        ("pytest", [sys.executable, "-m", "pytest", "-q", *extra_pytest]),
        ("ruff", [sys.executable, "-m", "ruff", "check", "src", "tests", "scripts"]),
        (
            "format",
            [
                sys.executable,
                "-m",
                "ruff",
                "format",
                "--check",
                "src",
                "tests",
                "scripts",
            ],
        ),
        ("mypy", [sys.executable, "-m", "mypy", "src/switchboard"]),
    ]
    if full:
        steps.append(("selftest", [sys.executable, "-m", "switchboard.cli", "selftest"]))

    results: list[tuple[str, bool, float]] = []
    for name, cmd in steps:
        ok, elapsed = run_step(name, cmd)
        results.append((name, ok, elapsed))

    print("\n=== 汇总 ===")
    for name, ok, elapsed in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<10} {elapsed:5.1f}s")

    failed = [name for name, ok, _ in results if not ok]
    if failed:
        print(f"\n失败: {', '.join(failed)}")
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
