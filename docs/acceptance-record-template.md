# 现场验收记录

> 复制本文件为 `docs/evidence/acceptance-YYYYMMDD-<设备>.md` 后填写。
> 每个现场任务必须有可复现证据；证据缺失的任务不得标记完成。
> 对照 `docs/advance-plan.md` §2 的 v1 完成定义逐条签字。

## 1. 基本信息

| 项目 | 内容 |
|---|---|
| 项目 / 地点 | |
| 日期 | |
| 记录人 | |
| 现场配合人 | |
| 软件版本 | git tag / commit： |
| 配置快照 | `config/` 的提交或归档路径： |
| 验收负责人 | |

## 2. 设备与连接参数

| 设备 id | 型号 / 序列号 | 传输层 | 参数 | 备注 |
|---|---|---|---|---|
| | | TCP `host:port` / RTU `COMx` | `unit_id`、波特率、校验、停止位、`timeout_s`、`retries` | |

同一 COM 口多从站时，确认串口参数完全一致，并列出每个从站的 `unit_id`。

## 3. 地址与字序

- 核对表：[`docs/field/address-checklist.md`](field/address-checklist.md) 的填写结果
- 地址基准：`address` 为 0-based 协议地址（手册 40001 → 0）
- `word_order`：big / little（用已知寄存器核对，记录原始字）
- 结论：PASS / FAIL

| 点 | 期望原始字 | 实测原始字 | 期望工程值 | 实测工程值 | 结果 |
|---|---|---|---|---|---|
| | | | | | |

## 4. 只读核对

| 项目 | 结果 | 证据 |
|---|---|---|
| `switchboard devices` | | 输出粘贴 |
| `read <device> <point> --raw` | | 地址、字序、`read_at` |
| `hardware_check.py --expect-raw` | | 报告路径 |
| `hardware_check.py --expect` | | 报告路径 |
| 全部点 `quality=good` | | |

归档：`docs/field/evidence/` 或现场目录下的 `hardware-check-*.json`。

## 5. 写入与回读

| 安全点 | 请求值 | 写入前 | 写入后 | `status` | `verified` | `audit_ok` | 审计可查 |
|---|---|---|---|---|---|---|---|
| | | | | | | | |

写入必须经过 `CommandGateway`：策略判定、写后回读、审计一条不少。
不允许为了“快”关闭 `verify_readback`。

## 6. 审计抽查

- 审计文件路径：
- 记录条数：
- 抽查 10 条与操作日志对照：

| # | 时间 | 操作 | 设备.点 | 请求 | 结果 | `rule_id` | `warning` | 对得上？ |
|---|---|---|---|---|---|---|---|---|
| 1 | | | | | | | | |
| 2 | | | | | | | | |
| 3 | | | | | | | | |
| 4 | | | | | | | | |
| 5 | | | | | | | | |
| 6 | | | | | | | | |
| 7 | | | | | | | | |
| 8 | | | | | | | | |
| 9 | | | | | | | | |
| 10 | | | | | | | | |

导出/查询：

```powershell
switchboard audit --file audit/audit.jsonl --tail 20 --json
switchboard audit --file audit/audit.jsonl --since 2026-12-08T00:00:00Z --export audit/export.jsonl
```

## 7. 急停三条路径

| 路径 | 操作 | 结果 | 备注 |
|---|---|---|---|
| 物理按钮 | | | |
| CLI | `switchboard stop --config config` | | 不调模型、不排队、不要求确认 |
| HTTP | `POST /api/estop` | | 服务启动且 token 配置正确 |

## 8. 异常与告警

| 时间 | 现象 | 回执 `status` / `rule_id` | 审计 `warning` | 处理 |
|---|---|---|---|---|
| | 超时 / 异常码 / `verify_mismatch` / 多主站告警 / 审计降级 | | | |

故障语义对照：[`docs/field/fault-drills.md`](field/fault-drills.md)。

## 9. 结论

- 对照 `docs/advance-plan.md` §2 的完成定义：PASS / FAIL
- 遗留项（进 v2 backlog）：

| # | 遗留项 | 影响 | 负责人 | 计划 |
|---|---|---|---|---|
| | | | | |

## 10. 附件清单

- [ ] `hardware_check --json` 报告（只读）
- [ ] `hardware_check --json` 报告（写入 + 急停）
- [ ] `switchboard read --raw` 输出
- [ ] 审计 JSONL 片段（至少一次 applied、一次 rejected、一次 verify_mismatch）
- [ ] 设备型号 / 串口或 TCP 参数 / `unit_id` / 接线与地址表
- [ ] 配置快照与软件版本
