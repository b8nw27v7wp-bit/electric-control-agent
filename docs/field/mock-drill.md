# hardware_check mock 演练记录（P0.3）

- 日期：2026-12-08
- 配置：仓库自带 mock 档案（`config/devices/*.yaml`，`transport.kind: mock`）
- 目的：在无硬件条件下验证现场验收入口的只读核对、写入回读、急停与 JSON 报告字段。

## 1. 只读核对

```powershell
$env:PYTHONIOENCODING = "utf-8"
python scripts/hardware_check.py --config config `
    --expect-raw energy_meter.power_total=0x404C,0xCCCD `
    --expect energy_meter.voltage_l_n=220.0 `
    --json > docs/field/evidence/hardware-check-mock-readonly.json
```

结果：**通过**，18 项检查全部 PASS，读取 13 个点，无写入、无急停。
报告见 [`evidence/hardware-check-mock-readonly.json`](evidence/hardware-check-mock-readonly.json)。

## 2. 写入 + 回读 + 急停

```powershell
python scripts/hardware_check.py --config config `
    --write relay_board_1.relay_8=on --estop `
    --json > docs/field/evidence/hardware-check-mock-write-estop.json
```

结果：**通过**。

| 项目 | 观察值 |
|---|---|
| 写入回执 | `relay_8`：`status=applied`，`verified=true`，`prev=false`，`final=true`，`audit_ok=true` |
| 急停回执 | 8 个可写回路，全部 `applied`、`final=false` |
| 检查项 | 18 项全部 PASS（含每个点 `quality=good`） |
| 退出码 | 0 |

报告见 [`evidence/hardware-check-mock-write-estop.json`](evidence/hardware-check-mock-write-estop.json)。

## 3. 这次演练确认了什么

- `--expect-raw` 能核对 32 位 float32 的两个原始字（`0x404C,0xCCCD` → 3.2 kW）。
- `--expect` 能核对缩放后的工程值（原始 2200 × 0.1 = 220.0 V）。
- `--write` 走 `CommandGateway`：策略判定、写后回读、审计一条不少；脚本没有跳过回读的开关。
- `--estop` 是确定性路径，跳过互锁与频率限制，但仍保留设备/点存在性与量程校验。
- `--json` 报告包含地址、kind、dtype、字序、原始字、工程值、质量、`read_at`、回执与审计状态，
  可直接归档为验收证据。

## 4. 与真机的差异

mock 只能证明**字段与流程**，不能替代现场验收：

- 真实总线可能超时、返回异常码、读数抖动；
- 真实设备的 `word_order`、地址基准、缩放必须用 `--expect-raw` 核对；
- 真机写入前必须确认安全测试点与现场配合人。

现场执行步骤见 [`docs/p1-runbook.md`](../p1-runbook.md)。
