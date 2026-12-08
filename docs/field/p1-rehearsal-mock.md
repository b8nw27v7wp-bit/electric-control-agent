# P1 流程 mock 演练记录

- 日期：2026-12-08
- 目的：在无硬件条件下把 P1 清单里的命令、字段与证据格式走一遍，
  确保现场执行时不会卡在工具或参数上。
- 配置：仓库自带 mock 档案；`state_refresh` 保持默认 poll，审计写入 `audit/audit.jsonl`。

## 1. 只读核对（对应 P1.1）

```powershell
$env:PYTHONIOENCODING = "utf-8"
python scripts/hardware_check.py --config config `
    --expect-raw energy_meter.power_total=0x404C,0xCCCD `
    --expect energy_meter.voltage_l_n=220.0 `
    --json > docs/field/evidence/hardware-check-mock-readonly.json
```

结果：18 项检查全部 PASS，13 个点 `quality=good`，无写入、无急停。

## 2. 写入 + 回读 + 急停（对应 P1.2）

```powershell
python scripts/hardware_check.py --config config `
    --write relay_board_1.relay_8=on --estop --json `
    > docs/field/evidence/hardware-check-mock-write-estop.json
```

结果：

| 项目 | 观察值 |
|---|---|
| 写入 | `relay_8`：`applied`、`verified=true`、`prev=false`、`final=true`、`audit_ok=true` |
| 急停 | 8 个回路全部 `applied`、`final=false` |
| 检查 | 18 项全部 PASS |

## 3. 字序核对（对应 P1.5）

```powershell
python scripts/word_order_probe.py --config config `
    --point energy_meter.power_total --expect 3.2 --json `
    > docs/field/evidence/word-order-probe-mock.json
```

结果：

| 项目 | 观察值 |
|---|---|
| 原始字 | `0x404C 0xCCCD` |
| big | 3.200000047683716 kW |
| little | -107610720.0 kW |
| 匹配 | big=true，little=false |
| 建议 | `big`（与档案一致） |

另外用临时 `word_order: little` 的 mock 档案验证了反向判定：
原始字为 `0xCCCD 0x404C`，建议 `little`，与档案一致（见 `tests/test_word_order_probe.py`）。

## 4. 这次演练确认了什么

- P1 清单里的命令可以直接执行，参数格式与输出字段可用。
- `--expect-raw` 能核对 32 位原始字，`word_order_probe` 能给出明确的 big/little 建议。
- 写入回执与审计字段（`verified`、`audit_ok`、`warning`）满足验收记录的要求。
- 证据文件命名与归档位置可用。

## 5. 不能证明什么

mock 没有真实串口时序、总线干扰、从站异常码与多主站并发。以下任务仍然**必须有现场证据**：

- P1.1 / P1.2：真实 TCP 设备的地址、字序、写入与回读。
- P1.3 / P1.4：真实串口参数、多从站、断线重连。
- P1.5：现场设备手册的已知寄存器。
- P1.6：PLC 实际改写同一批寄存器时的告警行为。

在硬件与参数到位之前，这些任务保持未关闭状态。
