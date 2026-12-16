"""回归：发布归档不得打包本地敏感配置与符号链接指向的仓库外文件。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path
from types import ModuleType

import pytest


def _load_script() -> ModuleType:
    path = Path(__file__).resolve().parent.parent / "scripts" / "archive_release.py"
    spec = importlib.util.spec_from_file_location("archive_release_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_workspace(root: Path) -> None:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "audit").mkdir(parents=True, exist_ok=True)
    (root / "dist").mkdir(parents=True, exist_ok=True)
    (root / "config" / "runtime.yaml").write_text("server: {}\n", encoding="utf-8")
    (root / "config" / "llm.yaml").write_text("provider: mock\n", encoding="utf-8")
    (root / "config" / "llm.local.yaml").write_text(
        "api_key: sk-secret-must-not-leak\n", encoding="utf-8"
    )
    (root / "config" / "other.local.yaml").write_text("secret: nope\n", encoding="utf-8")
    (root / "config" / "other.local.yml").write_text("secret: nope\n", encoding="utf-8")
    (root / "docs" / "readme.md").write_text("hello\n", encoding="utf-8")
    (root / "README.md").write_text("root readme\n", encoding="utf-8")
    (root / "audit" / "audit.jsonl").write_text('{"kind":"command"}\n', encoding="utf-8")
    (root / "dist" / "switchboard-1.0.0.whl").write_bytes(b"whl")
    (root / "dist" / "switchboard-1.0.0.tar.gz").write_bytes(b"tar")


def test_archive_excludes_local_override_and_hashes_match(tmp_path, monkeypatch) -> None:
    module = _load_script()
    workspace = tmp_path / "repo"
    _make_workspace(workspace)
    monkeypatch.setattr(module, "ROOT", workspace)

    output = tmp_path / "release.zip"
    manifest = module.build_archive(output, include_audit=True, include_dist=True)

    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
        assert "config/runtime.yaml" in names
        assert "config/llm.yaml" in names
        assert "config/llm.local.yaml" not in names
        assert "config/other.local.yaml" not in names
        assert "config/other.local.yml" not in names
        assert "docs/readme.md" in names
        assert "README.md" in names
        assert "audit/audit.jsonl" in names
        assert "dist/switchboard-1.0.0.whl" in names
        assert "dist/switchboard-1.0.0.tar.gz" in names
        assert "manifest.json" in names

        raw_zip = output.read_bytes()
        assert b"sk-secret-must-not-leak" not in raw_zip

        manifest_in_zip = json.loads(archive.read("manifest.json"))
        assert manifest_in_zip["count"] == len(manifest_in_zip["files"])
        assert {item["path"] for item in manifest_in_zip["files"]} == names - {"manifest.json"}
        for item in manifest_in_zip["files"]:
            digest = hashlib.sha256(archive.read(item["path"])).hexdigest()
            assert digest == item["sha256"], item["path"]
            assert len(archive.read(item["path"])) == item["size"], item["path"]

    assert manifest["count"] == len(manifest["files"])


def test_archive_skips_symlinks_even_in_audit_and_dist(tmp_path, monkeypatch) -> None:
    module = _load_script()
    workspace = tmp_path / "repo"
    _make_workspace(workspace)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret_doc = outside / "secret.md"
    secret_doc.write_text("outside-secret\n", encoding="utf-8")
    secret_audit = outside / "secret.jsonl"
    secret_audit.write_text("outside-audit\n", encoding="utf-8")
    secret_whl = outside / "switchboard-evil.whl"
    secret_whl.write_bytes(b"outside-whl")

    links = [
        (workspace / "docs" / "linked.md", secret_doc),
        (workspace / "audit" / "linked.jsonl", secret_audit),
        (workspace / "dist" / "switchboard-evil.whl", secret_whl),
    ]
    for link, target in links:
        try:
            link.symlink_to(target)
        except OSError as exc:  # Windows 无开发者模式/管理员权限时无法建符号链接
            pytest.skip(f"当前环境无法创建符号链接: {exc}")

    monkeypatch.setattr(module, "ROOT", workspace)
    output = tmp_path / "release.zip"
    module.build_archive(output, include_audit=True, include_dist=True)

    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
    assert "docs/linked.md" not in names
    assert "audit/linked.jsonl" not in names
    assert "dist/switchboard-evil.whl" not in names
    assert "docs/readme.md" in names


def test_archive_skips_files_when_is_symlink_reports_true(tmp_path, monkeypatch) -> None:
    """无需系统权限也能覆盖符号链接过滤分支（与真实 symlink 测试互补）。"""
    module = _load_script()
    workspace = tmp_path / "repo"
    _make_workspace(workspace)
    monkeypatch.setattr(module, "ROOT", workspace)

    flagged = {
        (workspace / "docs" / "readme.md").resolve(),
        (workspace / "audit" / "audit.jsonl").resolve(),
        (workspace / "dist" / "switchboard-1.0.0.whl").resolve(),
    }
    original = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        return self.resolve() in flagged or original(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    output = tmp_path / "release.zip"
    module.build_archive(output, include_audit=True, include_dist=True)

    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
    assert "docs/readme.md" not in names
    assert "audit/audit.jsonl" not in names
    assert "dist/switchboard-1.0.0.whl" not in names
    assert "config/runtime.yaml" in names
