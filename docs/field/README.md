# 现场接入包

> 对应 `docs/advance-plan.md` 的 P0.3。目标：把「现场第一天」压缩成**只读核对**，
> 让地址、字序、缩放、策略与场景在写入之前就有可复核的记录。

## 包里有什么

| 文件 | 用途 |
|---|---|
| `device-modbus-tcp.template.yaml` | Modbus TCP 设备档案模板，复制到 `config/devices/` 后填写 |
| `device-modbus-rtu.template.yaml` | Modbus RTU（串口）设备档案模板 |
| `signal-table.template.yaml` | 信号白名单模板：模型说的名字 → 设备/点 |
| `address-checklist.md` | 地址基准与字序核对表（含 4xxxx → 0-based 换算） |
| `policy-scene-checklist.md` | 策略规则与场景清单的现场确认表 |
| `mock-drill.md` | `hardware_check --json` 在 mock 上的演练记录与证据 |
| `fault-drills.md` | P0.4 故障演练：离线、异常码、回读不一致、审计不可写、确认重放 |
| `evidence/tcp-rehearsal.md` | C10 离线 TCP 演练：真实 pymodbus 从站上跑字序/写入/急停/soak |
| `evidence/` | 演练产出的 JSON 报告，原样归档，不手工改写 |

## 使用顺序

1. **填档案**：复制模板到 `config/devices/`，`id` 必须与注册键一致；保留一份 mock 档案用于回滚。
2. **填信号表**：只把现场真正允许模型操作的信号写进 `config/signals.yaml`；这是白名单，不写就不可达。
3. **填地址核对表**：从设备手册抄「展示编号」（如 40001），换算成 0-based 协议地址（0），
   写清 kind、dtype、scale、word_order。
4. **只读核对**：`hardware_check.py --expect-raw` / `--expect` 全部 PASS，报告存档。
   出发前先跑 `python scripts/field_rehearsal.py --config config --soak-duration 120`，
   在真实 Modbus TCP 模拟器上把同一套命令走一遍（证据 `evidence/tcp-rehearsal.*`）。
5. **确认策略与场景**：按 `policy-scene-checklist.md` 逐条过，特别是互锁条件与安全测试点。
6. **才允许写入**：只写安全点（建议备用回路），写后回读必须 `verified=True`，审计可查。

## 硬规则

**没有通过 `--expect-raw` 核对地址与字序之前，不进行任何现场写入。**

现场执行步骤、故障排查与回滚见 [`docs/p1-runbook.md`](../p1-runbook.md)；
验收记录模板见 [`docs/acceptance-record-template.md`](../acceptance-record-template.md)。

## 生成 JSON 报告时的编码

Windows 下把 `--json` 重定向到文件时，先设置 UTF-8，避免报告里的中文变成乱码：

```powershell
$env:PYTHONIOENCODING = "utf-8"
python scripts/hardware_check.py --config config --json > report.json
```
