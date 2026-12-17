"""一键质量门：pytest → ruff → mypy → qa 语料（可选 selftest 与前端检查）。

用法::

    .venv/Scripts/python scripts/check.py            # 静态/测试步骤 + 前端测试/同步检查
    .venv/Scripts/python scripts/check.py --full     # 追加 switchboard selftest
    .venv/Scripts/python scripts/check.py --rebuild-web  # 先重建 Web 产物再做同步检查
    .venv/Scripts/python scripts/check.py -k audit   # 参数透传给 pytest

为什么是脚本而不是 CI 配置：本机没有 CI，一个能复现全部检查的入口比 YAML 有用。
每一步都用**当前解释器**（`sys.executable`）跑，避免 PATH 里 3.14 和项目 3.12 混用。
前端测试与重建要求 `frontend/node_modules` 已安装，未安装时提示跳过；
构建同步检查只读静态文件与源码 mtime，不依赖 npm，始终执行。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
WEB_DIR = ROOT / "src" / "switchboard" / "web"
_FRONTEND_SOURCE_FILES = (
    "index.html",
    "package.json",
    "vite.config.ts",
    "tsconfig.json",
    "tsconfig.app.json",
    "tsconfig.node.json",
)


def _newest_mtime(paths: list[Path]) -> float:
    newest = 0.0
    for path in paths:
        if path.is_file():
            newest = max(newest, path.stat().st_mtime)
        elif path.is_dir():
            for child in path.rglob("*"):
                if child.is_file() and "node_modules" not in child.parts:
                    newest = max(newest, child.stat().st_mtime)
    return newest


def frontend_sync_problem(
    frontend_dir: Path = FRONTEND, web_dir: Path = WEB_DIR
) -> str | None:
    """Web 构建产物与前端源码是否同步；同步返回 None，否则返回可读原因。"""
    index = web_dir / "index.html"
    if not index.is_file():
        return f"缺少 Web 构建产物 {index}；运行 cd frontend && npm run build"
    html = index.read_text(encoding="utf-8")
    for rel in re.findall(r'(?:src|href)="/static/([^"]+)"', html):
        if not (web_dir / rel).is_file():
            return f"Web 构建产物缺少 index.html 引用的资源 {rel}"
    source_paths = [frontend_dir / name for name in _FRONTEND_SOURCE_FILES]
    source_paths.append(frontend_dir / "src")
    newest_src = _newest_mtime(source_paths)
    newest_web = _newest_mtime([web_dir])
    if newest_src > newest_web:
        return (
            "frontend/ 源码比 src/switchboard/web 构建产物新："
            "运行 cd frontend && npm run build 重新构建"
        )
    return None


def run_step(name: str, cmd: list[str], *, cwd: Path = ROOT) -> tuple[bool, float]:
    print(f"\n=== {name} ===", flush=True)
    print("$ " + " ".join(cmd), flush=True)
    started = time.monotonic()
    proc = subprocess.run(cmd, cwd=cwd, check=False)
    elapsed = time.monotonic() - started
    ok = proc.returncode == 0
    print(f"--- {name}: {'PASS' if ok else 'FAIL'} ({elapsed:.1f}s)", flush=True)
    return ok, elapsed


def _build_steps(argv: list[str]) -> list[tuple[str, list[str], Path]]:
    """构造检查步骤列表（纯函数，便于离线测试）。"""
    full = "--full" in argv
    rebuild_web = "--rebuild-web" in argv
    # 除开关参数外的参数原样透传：`-k audit` 的取值不是以 - 开头，
    # 只按前缀筛选会把值丢掉，pytest 收到孤立的 `-k` 直接报参数错误。
    extra_pytest = [a for a in argv if a not in {"--full", "--rebuild-web"}]

    steps: list[tuple[str, list[str], Path]] = [
        ("pytest", [sys.executable, "-m", "pytest", "-q", *extra_pytest], ROOT),
        ("ruff", [sys.executable, "-m", "ruff", "check", "src", "tests", "scripts"], ROOT),
        ("mypy", [sys.executable, "-m", "mypy", "src/switchboard"], ROOT),
        # 问答库语料与配置的一致性（不调用模型、不连设备）
        ("qa-corpus", [sys.executable, "scripts/qa_suite.py", "--dry-run"], ROOT),
    ]
    if full:
        steps.append(
            ("selftest", [sys.executable, "-m", "switchboard.cli", "selftest"], ROOT)
        )

    npm = shutil.which("npm")
    has_node_modules = (FRONTEND / "node_modules").is_dir()
    if npm and has_node_modules:
        if rebuild_web:
            steps.append(("web-build", [npm, "run", "build"], FRONTEND))
        steps.append(("frontend-test", [npm, "test"], FRONTEND))
    else:
        print(
            "\n[skip] 未找到 npm 或 frontend/node_modules，跳过前端测试/构建"
            "（构建同步检查仍会执行）",
            flush=True,
        )
    # 构建同步检查只读仓库里的静态文件与源码 mtime，不依赖 npm/node_modules，
    # 干净检出也必须执行，避免打包过期前端。
    steps.append(
        (
            "frontend-sync",
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, 'scripts'); import check; "
                    "problem = check.frontend_sync_problem(); "
                    "print(problem) if problem else None; "
                    "sys.exit(1 if problem else 0)"
                ),
            ],
            ROOT,
        )
    )
    return steps


def main(argv: list[str]) -> int:
    steps = _build_steps(argv)

    results: list[tuple[str, bool, float]] = []
    for name, cmd, cwd in steps:
        ok, elapsed = run_step(name, cmd, cwd=cwd)
        results.append((name, ok, elapsed))

    print("\n=== 汇总 ===")
    for name, ok, elapsed in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<12} {elapsed:5.1f}s")

    failed = [name for name, ok, _ in results if not ok]
    if failed:
        print(f"\n失败: {', '.join(failed)}")
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
