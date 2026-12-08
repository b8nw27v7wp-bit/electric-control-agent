"""P3 交付归档脚本的离线回归。

只验证归档内容与 manifest，不重复构建 wheel（构建在 P3.1 记录里手工验证）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_archive_contains_config_docs_and_manifest(tmp_path) -> None:
    output = tmp_path / "release.zip"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(ROOT / "src")}

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "archive_release.py"),
            "--output",
            str(output),
            "--no-dist",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stderr
    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("manifest.json"))

    assert "config/runtime.yaml" in names
    assert "docs/advance-plan.md" in names
    assert "pyproject.toml" in names
    assert "manifest.json" in names
    assert not any(name.startswith(".git/") for name in names)
    assert not any(name.startswith(".venv/") for name in names)
    assert manifest["count"] == len(manifest["files"])
    assert manifest["git_commit"], "manifest 必须带 git 提交"
    assert all(item["sha256"] for item in manifest["files"])
