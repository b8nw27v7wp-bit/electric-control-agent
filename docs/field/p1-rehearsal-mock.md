# P1 流程模拟演练记录

- 日期：2026-12-08
- 目的：在无硬件条件下把 P1 清单里的命令、字段与证据格式走一遍，
  确保现场执行时不会卡在工具或参数上。
- 两个层级：
  1. **MockTransport**：进程内假总线，验证回执/审计/策略语义（最快）。
  2. **真实 Modbus TCP 协议**：进程内 pymodbus 从站 + 真实客户端，验证地址、字序、
     异常码与离线行为（更接近现场，但没有真实串口时序）。

## 1. MockTransport：只读、写入、急停

```powershell
$env:PYTHONIOENCODING = "utf-8"
python scripts/hardware_check.py --config config `
    --expect-raw energy_meter.power_total=0x404C,0xCCCD `
    --expect energy_meter.voltage_l_n=220.0 `
    --json > docs/field/evidence/hardware-check-mock-readonly.json
```

结果：18 项检查全部 PASS，13 个点 `quality=good`，无写入、无急停。

```powershell
python scripts/hardware_check.py --config config `
    --write relay_board_1.relay_8=on --estop --json `
    > docs/field/evidence/hardware-check-mock-write-estop.json
```

结果：`relay_8` 写入 `applied`、`verified=true`、`audit_ok=true`；急停 8 个回路全部
`applied`、`final=false`；18 项检查全部 PASS。

> 注：这是 P2.2 之前的原始报告，按归档规则未重跑。当前急停已覆盖可写模拟量，
> 同一命令会产生 9 个回执（8 路继电器 + `dim_1` 归零）。

## 2. MockTransport：字序探针

```powershell
python scripts/word_order_probe.py --config config `
    --point energy_meter.power_total --expect 3.2 --json `
    > docs/field/evidence/word-order-probe-mock.json
```

结果：原始字 `0x404C 0xCCCD`，big → 3.2 kW，little → -107610720.0 kW，
建议 `big`（与档案一致）。反向的 `word_order: little` 档案在测试里验证。

## 3. 真实 Modbus TCP 协议模拟（P1.1 / P1.2 / P1.5）

`tests/test_p1_simulation.py` 启动进程内 pymodbus TCP 从站，再以子进程运行现场工具，
走的是真实客户端/服务端，而不是 MockTransport：

| 测试 | 覆盖 |
|---|---|
| `test_tcp_readonly_checks_address_and_values` | 只读核对：`--expect-raw` 命中 `0x404C,0xCCCD`，`--expect` 命中 220.0 V，全部 `quality=good` |
| `test_tcp_write_readback_estop_and_audit` | 写入 `relay_8=on` → `applied`/`verified=true`/`audit_ok=true`；急停 1 个可写位点；审计文件可查 |
| `test_tcp_word_order_big_and_little` | 同一从站上的 big / little 两个档案，探针分别建议 `big` / `little` |
| `test_tcp_slave_exception_marks_quality_error` | 地址超出从站数据区 → 异常码 2 → 读 `quality=error`，验收退出码 1 |
| `test_tcp_offline_marks_quality_error` | 从站停止 → 连接失败、全部读 `quality=error`，验收退出码 1 |
| `test_tcp_multi_master_mismatch_is_warning` | 另一主站同时写同一线圈 → `verify_mismatch` + `warning`，审计带同一告警 |

结果：6 项全部通过。

## 4. RTU 运行时模拟（P1.3 / P1.4）

`tests/test_p1_rtu_simulation.py` 用真实 `ModbusRtuTransport` + 假串口 client，
走完整 Runtime → DeviceRegistry → CommandGateway 链路：

| 测试 | 覆盖 |
|---|---|
| `test_rtu_two_units_share_one_client_and_route_unit_id` | 同一 COM 口两个从站共用一个 client；请求分别带 `unit_id` 1/2；写入回读通过 |
| `test_rtu_read_timeout_reconnects_and_sibling_uses_new_client` | 读超时后重建 client；兄弟从站不会继续用旧 client，下一次读落到新 client |
| `test_rtu_write_timeout_is_not_replayed` | 写超时返回 `failed`；即使配置了 `retries=2` 也只尝试一次 |

结果：3 项全部通过。

传输层另有 `tests/test_modbus_transport.py` 覆盖串口参数冲突、缺 pyserial 归一化、
位响应截断与寄存器掩码等协议细节。

这些测试证明了 RTU 的协议与生命周期逻辑，但**没有**真实串口时序、波特率/校验、
帧间隔与断线重连的现场证据。

## 5. 这次演练确认了什么

- P1 清单里的命令可以直接执行，参数格式与输出字段可用。
- `--expect-raw` 能核对 32 位原始字，`word_order_probe` 能给出明确的 big/little 建议。
- 写入回执与审计字段（`verified`、`audit_ok`、`warning`）满足验收记录的要求。
- 真实 Modbus TCP 路径上的异常码与离线会如实变成 `quality=error` / 验收失败，不会静默。
- 证据文件命名与归档位置可用。

## 6. 不能证明什么

模拟没有真实串口时序、总线干扰、设备固件差异与 PLC 并发。以下任务仍然**必须有现场证据**：

- P1.1 / P1.2：真实 TCP 设备的地址、字序、写入与回读。
- P1.3 / P1.4：真实串口参数、多从站、断线重连。
- P1.5：现场设备手册的已知寄存器。
- P1.6：PLC 实际改写同一批寄存器时的告警行为（目前由
  `tests/test_gateway.py::test_non_exclusive_mismatch_is_warning_not_fault` 在网关层覆盖）。

在硬件与参数到位之前，这些任务保持未关闭状态。
