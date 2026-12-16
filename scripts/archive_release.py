"""交付归档：把配置、文档、证据与构建产物打成一个带 manifest 的 zip。

对应 `docs/advance-plan.md` P3.4。归档内容：

- `config/`：现场配置快照（不含运行期审计）
- `docs/`：规格、计划、runbook、现场证据
- `audit/`：可选，`--include-audit` 时带上审计样例
- `dist/*.whl` / `dist/*.tar.gz`：可选，`--no-dist` 时跳过
- `manifest.json`：git 提交/描述、每个文件的 SHA256 与大小

用法::

    python scripts/archive_release.py
    python scripts/archive_release.py --output dist/release.zip --include-audit
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
INCLUDE_DIRS = ("config", "docs")
INCLUDE_FILES = ("README.md", "CLAUDE.md", "pyproject.toml", "uv.lock")
EXCLUDE_DIRS = {
    ".git",
    ".venv",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "audit",
}
#: 本地覆盖层/敏感文件绝不进发布包。`config/llm.local.yaml` 在凭据库不可用
#: 时含明文 API key（见 settings.py）；按文件名后缀一并兜住同类本地覆盖。
EXCLUDE_RELATIVE_PATHS = frozenset({Path("config/llm.local.yaml")})
LOCAL_OVERRIDE_SUFFIXES = (".local.yaml", ".local.yml")


def _git(*args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _has_symlink_component(path: Path) -> bool:
    """路径上任何一段是符号链接都返回 True。

    不能只查 `path.is_symlink()`：`config/` 下指向仓库外的目录链接会让
    `rglob` 跟进去，把目标内容打进发布包。
    """
    current = ROOT
    for part in path.relative_to(ROOT).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _is_excluded(path: Path) -> bool:
    """按仓库相对路径判断是否排除（目录名、本地覆盖/敏感文件）。"""
    rel = path.relative_to(ROOT)
    if any(part in EXCLUDE_DIRS for part in rel.parts):
        return True
    if rel in EXCLUDE_RELATIVE_PATHS:
        return True
    name = rel.name.lower()
    return bool(
        rel.parts and rel.parts[0] == "config" and name.endswith(LOCAL_OVERRIDE_SUFFIXES)
    )


def _is_safe_file(path: Path) -> bool:
    """普通文件、路径上无符号链接，且解析后仍在仓库根内。"""
    if _has_symlink_component(path) or path.is_symlink() or not path.is_file():
        return False
    try:
        path.resolve().relative_to(ROOT.resolve())
    except ValueError:
        return False
    return True


def _iter_files(include_audit: bool, include_dist: bool) -> Iterator[Path]:
    for name in INCLUDE_DIRS:
        base = ROOT / name
        if not base.exists() or base.is_symlink():
            continue
        for path in sorted(base.rglob("*")):
            if not _is_safe_file(path):
                continue
            if _is_excluded(path):
                continue
            yield path
    for name in INCLUDE_FILES:
        path = ROOT / name
        if _is_safe_file(path) and not _is_excluded(path):
            yield path
    if include_audit:
        audit_dir = ROOT / "audit"
        if audit_dir.exists() and not _has_symlink_component(audit_dir):
            for path in sorted(audit_dir.glob("*.jsonl")):
                if _is_safe_file(path):
                    yield path
    if include_dist:
        dist_dir = ROOT / "dist"
        if dist_dir.exists() and not _has_symlink_component(dist_dir):
            for pattern in ("switchboard-*.whl", "switchboard-*.tar.gz"):
                for path in sorted(dist_dir.glob(pattern)):
                    if _is_safe_file(path):
                        yield path


def build_archive(output: Path, *, include_audit: bool, include_dist: bool) -> dict[str, Any]:
    resolved_output = output.resolve()
    # 输出文件若落在被归档目录里（如 docs/release.zip），不能把"正在写的自己"
    # 收进清单：先算哈希、再以 "w" 截断，manifest 与内容会不一致。
    files = [
        path
        for path in _iter_files(include_audit, include_dist)
        if path.resolve() != resolved_output
    ]
    manifest_files = [
        {
            "path": path.relative_to(ROOT).as_posix(),
            "size": path.stat().st_size,
            "sha256": _sha256(path),
        }
        for path in files
    ]
    manifest = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "git_commit": _git("rev-parse", "HEAD"),
        "git_describe": _git("describe", "--tags", "--always", "--dirty"),
        "git_branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "files": manifest_files,
        "count": len(manifest_files),
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    # 先写临时文件再原子替换：中途失败不会留下一个半截的发布包。
    temporary = output.with_name(f".{output.name}.tmp")
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(ROOT).as_posix())
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )
    temporary.replace(output)
    return manifest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="archive_release",
        description="把配置、文档、证据与构建产物归档成带 manifest 的 zip",
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="输出 zip 路径（默认 dist/switchboard-archive-<时间>.zip）",
    )
    parser.add_argument(
        "--include-audit", action="store_true", help="把 audit/*.jsonl 审计样例一起归档"
    )
    parser.add_argument("--no-dist", action="store_true", help="不包含 dist/ 下的构建产物")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output = Path(args.output or ROOT / "dist" / f"switchboard-archive-{stamp}.zip")
    if not output.is_absolute():
        output = ROOT / output
    manifest = build_archive(
        output,
        include_audit=args.include_audit,
        include_dist=not args.no_dist,
    )
    print(f"已归档 {manifest['count']} 个文件 → {output}")
    print(f"git: {manifest['git_describe'] or manifest['git_commit'] or '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
