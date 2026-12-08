# P3.1 打包与安装记录

- 日期：2026-12-08
- 环境：Windows 11 / CPython 3.12.14 / uv 0.12.5
- 分支：`claude/suspicious-swirles-b8d17b`
- 质量门：`scripts/check.py --full` 全绿（pytest 175、ruff、mypy 41 文件、selftest 8/8）

## 1. 构建

```powershell
uv build --out-dir dist
```

产物：

| 文件 | 大小 |
|---|---|
| `dist/switchboard-0.1.0-py3-none-any.whl` | 110,278 B |
| `dist/switchboard-0.1.0.tar.gz` | 125,608 B |

wheel 内容包含 `switchboard/web/` 的 `index.html`、`app.js`、`style.css`，
以及 `switchboard-0.1.0.dist-info/entry_points.txt` 里的 `switchboard` 控制台入口。

## 2. wheel 安装（干净 venv）

```powershell
uv venv dist/p3venv --python 3.12
uv pip install --offline --no-deps --python dist/p3venv/Scripts/python.exe `
    dist/switchboard-0.1.0-py3-none-any.whl
```

结果：

| 检查 | 结果 |
|---|---|
| `import switchboard` | 解析到 `dist/p3venv/Lib/site-packages/switchboard/__init__.py` |
| `switchboard --help` | 列出 9 个子命令（devices/read/set/stop/audit/selftest/chat/models/serve） |
| `switchboard selftest --config <repo>/config` | **8/8 通过** |

说明：本机无法访问包索引，`pydantic` / `pydantic-core` / `PyYAML` 是从已验证的项目
venv 复制进干净 venv 的，wheel 本身用 `--no-deps` 安装。这仍然验证了 wheel 的入口、
包数据与导入；依赖解析本身没有改动，联网环境下 `pip install dist/*.whl` 会正常解析
`pydantic>=2.7` 与 `PyYAML>=6.0`。

## 3. sdist 安装（干净 venv）

```powershell
uv venv dist/p3venv-sdist --python 3.12
uv pip install --offline --no-deps --python dist/p3venv-sdist/Scripts/python.exe `
    dist/switchboard-0.1.0.tar.gz
```

结果：构建隔离从缓存拿到 setuptools/wheel，源码包成功构建并安装；
`switchboard selftest` 同样 **8/8 通过**。

## 4. 交付归档

```powershell
python scripts/archive_release.py --include-audit
```

归档内容：`config/`、`docs/`、`README.md`、`CLAUDE.md`、`pyproject.toml`、`uv.lock`、
可选的 `audit/*.jsonl` 与 `dist/` 构建产物，以及 `manifest.json`（git 提交/描述、
每个文件的 SHA256 与大小）。

演练结果：43 个文件（含 `audit/` 样例与 `dist/` 构建产物），zip 约 383 KiB；
manifest 记录归档时的 git describe、分支与每个文件的 SHA256，与清单一致。
归档 zip 在 `dist/`（git 忽略），manifest 格式由 `tests/test_p3_delivery.py` 回归。

## 5. 未覆盖

- 在有网络的全新机器上做一次真实 `pip install`（本机索引不可达）。
- 带 `[modbus]` / `[http]` / `[llm]` extras 的安装验证。
- Windows 服务化（NSSM/计划任务）与 Linux systemd 单元的实际部署。

这些属于 P3.1/P3.2 的现场交付动作，不影响 wheel/sdist 本身的可用性。
