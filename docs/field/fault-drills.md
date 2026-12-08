# 故障演练记录（P0.4）

- 日期：2026-12-08
- 方式：mock 传输层注入故障，`tests/test_fault_drills.py` 6 项
- 目的：把现场最常遇到的五类故障固化成可回归的回执/审计语义，避免只靠口头约定。

## 1. 场景与预期

| 场景 | 注入方式 | 回执 | 审计字段 | 测试 |
|---|---|---|---|---|
| 设备离线 | `MockTransport.offline = True` | 读：`quality=error`；写：`status=rejected`，`rule_id=device_state`，detail「设备 … 未连接」 | `status=rejected`、`rule_id=device_state` | `test_offline_device_reads_error_and_write_fails` |
| 从站异常码 | `MockTransport.exception_code = 2` | 先读后写：`rejected` / `device_state`（fail-closed）；未读直接写：`failed`，detail「写入失败: 从站返回异常码 2」 | 对应 `rejected` / `failed`；失败回执 `final=None` | `test_slave_exception_code_blocks_writes_fail_closed`、`test_write_transport_failure_returns_failed_receipt` |
| 写成功但值不变 | `MockTransport.fail_next_write = True` | `status=verify_mismatch`，`verified=false`，`final=false`，`warning=""`（独占设备按故障处理） | `status=verify_mismatch`、`verified=false` | `test_write_succeeds_but_value_unchanged_is_verify_mismatch` |
| 非独占设备回读不一致 | `exclusive_write: false` + `fail_next_write` | `verify_mismatch`，但 `warning` 非空，不判设备故障 | `warning` 与回执一致 | `tests/test_gateway.py::test_non_exclusive_mismatch_is_warning_not_fault` |
| 审计目录不可写 | 审计路径指向目录 | 写入仍 `applied`、`verified=true`，但 `audit_ok=false`，detail 含「审计降级」 | 内存记录仍保留；落盘端 `degraded=true` | `test_audit_unwritable_marks_receipt_but_hardware_still_applies` |
| 二次确认重放 | 同一 token 确认两次 | 第一次 `applied`；重放 `rejected`，`rule_id=confirm_token` | `status=rejected`、`rule_id=confirm_token` | `test_confirm_token_replay_is_rejected` |

## 2. 结果

```
pytest tests/test_fault_drills.py -q
6 passed
```

全量质量门（同日）：`pytest 156 passed`、ruff 通过、mypy 41 文件 0 错误、selftest 8/8。

## 3. 现场怎么用这张表

- 现场出现告警时，先对照「回执」列判断是**策略拒绝**、**传输失败**还是**回读不一致**：
  - `rejected` + `rule_id` → 策略层拦截，检查规则与影子状态（互锁 fail-closed 很常见）；
  - `failed` → 没走到回读，查连接/异常码/超时；
  - `verify_mismatch` → 命令发出去了但设备没照做，或另一主站改写（看 `warning`）。
- 审计里的 `warning` 是**非致命告警**，不改变 `status`；`audit_ok=false` 表示落盘失败，
  但已经发生的硬件动作不会回滚。
- 任何故障演练都不得通过关闭 `verify_readback` 来“通过”。

## 4. 真机故障注入

现场按 `docs/p1-runbook.md` 的故障排查表执行：拔插串口/断网、制造从站异常地址、
让 PLC 改写同一寄存器、临时改审计目录权限。记录回执字段与审计片段，写进验收记录。
