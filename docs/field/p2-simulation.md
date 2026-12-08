# P2 稳定性与验收模拟

- 日期：2026-12-08
- 目的：在无硬件条件下把 P2.1–P2.4 中可模拟的部分跑一遍，提前发现 Task 泄漏、
  审计轮转/导出问题和急停路径问题。
- 边界：**8h 真机连续运行、物理急停按钮、现场磁盘/权限与真实设备故障仍需现场证据**，
  模拟结果不能关闭这些现场任务。

## 1. P2.1 加速浸泡

```powershell
$env:PYTHONIOENCODING = "utf-8"
python scripts/soak.py --config config --duration 60 `
    --poll-interval 0.1 --sample-every 1 --write-every 1 `
    --write-target relay_board_1.relay_8 `
    --audit-path docs/field/evidence/soak-mock-audit.jsonl `
    --rotate-kb 16 `
    --json --output docs/field/evidence/soak-mock.json
```

结果（60 秒，poll 100ms，每秒翻转一次 `relay_8`）：

| 项目 | 观察值 |
|---|---|
| 写入 | 60 次，全部 `applied` |
| Task | 开始 1，结束 1，无泄漏 |
| 内存（tracemalloc） | 111.1 KiB → 200.6 KiB，峰值 219.2 KiB |
| 审计 | 2 个文件（发生 1 次轮转），60 条记录，未降级，无坏行 |
| 采样 | 60 次，报告 `ok=true` |

报告见 [`evidence/soak-mock.json`](evidence/soak-mock.json)。

说明：

- 加速比：现场 poll 1s、8h ≈ 28,800 个轮询周期；这里 poll 0.1s、60s ≈ 600 个周期。
  它能发现明显的 Task 泄漏、轮转问题和随写入增长的错误，**不能**证明 8h 无泄漏。
- 内存数字来自 `tracemalloc`（Python 分配），不是进程 RSS；现场 8h 记录应同时观察 RSS。

## 2. P2.2 故障注入

| 场景 | 覆盖位置 | 观察 |
|---|---|---|
| 设备离线 | `tests/test_fault_drills.py`、`tests/test_p1_simulation.py` | 读 `quality=error`；写被 `device_state` 拒绝或 `failed` |
| 从站异常码 | 同上 | 读 `quality=error`；直接写返回 `failed` + 异常码 |
| 写成功但值不变 | `tests/test_fault_drills.py`、`tests/test_p1_simulation.py` | `verify_mismatch`；非独占时 `warning` |
| 审计目录不可写 | `tests/test_fault_drills.py` | 写入仍 `applied`，`audit_ok=false`，`degraded=true` |
| 二次确认重放 | `tests/test_fault_drills.py` | 重放 `rejected`，`rule_id=confirm_token` |
| 多主站并发写 | `tests/test_p1_simulation.py` | `verify_mismatch` + `warning`，审计带同一告警 |

现场仍需按 `docs/p1-runbook.md` 的故障排查表做一次真实注入，并记录回执与审计片段。

## 3. P2.3 审计抽查与导出

浸泡产生的审计：

- 轮转文件 51 条 + 当前文件 9 条 = 60 条，与写入次数一致。
- 抽查最后 10 条：全部 `applied`、设备/点一致、`command_id` 唯一、时间戳单调。
- 导出当前文件：

```powershell
switchboard audit --file docs/field/evidence/soak-mock-audit.jsonl `
    --tail 0 --export docs/field/evidence/soak-mock-export.jsonl
```

结果：导出 9 条，与当前文件逐条一致。轮转文件可分别用 `--file` 查询。

## 4. P2.4 急停路径

| 路径 | 模拟状态 | 证据 |
|---|---|---|
| 物理按钮 | **仅现场** | 无法模拟 |
| CLI `switchboard stop` | 通过 | `tests/test_p2_drills.py::test_cli_estop_opens_every_writable_output`：9 个回路（8 路继电器 + 调光归零）全部 `applied` |
| HTTP `POST /api/estop` | 通过 | `tests/test_server.py::test_estop_works_without_any_model`：回执全部 `verified`、`final=false`，审计含 `emergency` |

三条路径的共同要求：不调模型、不排队、不要求确认。CLI/HTTP 已由测试覆盖；
物理按钮必须现场验证。

## 5. 仍需现场完成

- P2.1：8h 真机连续运行，记录 RSS、Task 数、审计文件大小与轮转。
- P2.2：真实设备/总线故障注入，确认回执与告警语义。
- P2.3：现场审计抽查 10 条与操作日志对照，确认导出可读。
- P2.4：物理急停按钮验证。

在以上证据齐备前，P2 任务保持未关闭。
