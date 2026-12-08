# P1 现场接入执行手册

> 适用：M6.3 / M6.4 / M6.5 / M6.6 的现场部分。
> 目标：把「代码里已经通过的链路」变成「现场有证据的链路」。
> 硬规则：**没有通过 `--expect-raw` 核对地址与字序之前，不进行任何写入。**

---

## 0. 前置条件

1. 安装带串口依赖的版本：

   ```powershell
   pip install -e ".[modbus]"
   ```

   `[modbus]` 同时装 `pymodbus` 与 `pyserial`。RTU 客户端在缺 `pyserial` 时
   会在连接期报 `RuntimeError`，现在会被归一化成 `TransportUnavailable`，
   但仍必须先装依赖。

2. 准备设备档案：复制 `config/devices/*.yaml`，把 `transport` 段改成现场地址。
   保留一份 mock 配置用于回滚。
3. 确认一个**安全测试点**（建议备用回路 `relay_8`）和现场陪同人。
4. 确认串口/网络没有被其他程序占用（组态软件、调试助手）。

---

## 1. 连接前只读检查

```powershell
# 1) 看配置解析出的传输层与点表
switchboard devices --config config

# 2) 逐点读原始字：地址、dtype、字序、read_at
switchboard read relay_board_1 relay_8 --raw --config config

# 3) 只读验收：不传 --write / --estop，绝不会写硬件
python scripts/hardware_check.py --config config --json
```

把第 3 步的 JSON 报告存档。此时如果读数 `quality` 不是 `good`，先解决连接/地址问题，
不要进入写入步骤。

---

## 2. Modbus TCP

设备档案示例：

```yaml
transport:
  kind: modbus_tcp
  host: 192.168.1.50
  port: 502
  unit_id: 1
  timeout_s: 1.0
  retries: 1          # 只影响读；写绝不重放
```

核对地址与字序：

```powershell
# 手册写 40001 时，档案 address 应为 0
python scripts/hardware_check.py --config config `
    --expect-raw energy_meter.power_total=0x404C,0xCCCD `
    --expect energy_meter.voltage_l_n=220.0
```

全部 PASS 后，才允许写安全点：

```powershell
python scripts/hardware_check.py --config config `
    --write relay_board_1.relay_8=on --json
switchboard read relay_board_1 relay_8 --raw --config config
```

写入回执必须 `status=applied`、`verified=True`；审计文件里应出现同一条记录。

---

## 3. Modbus RTU

设备档案示例：

```yaml
transport:
  kind: modbus_rtu
  port: COM3
  baudrate: 9600
  bytesize: 8
  parity: E
  stopbits: 1
  unit_id: 17
  timeout_s: 1.0
  retries: 1
```

同一 COM 口上的多个从站必须使用**完全一致**的串口参数，包括 `timeout_s`：
总线按 `(port, baudrate, bytesize, parity, stopbits, timeout_s)` 复用同一个 client，
参数不一致会在装载期报错。用 `unit_id` 区分从站。

```powershell
# 单从站只读
python scripts/hardware_check.py --config config --device energy_meter

# 多从站只读（同一 config 下多份档案指向同一 COM 口）
python scripts/hardware_check.py --config config --json

# 断线重连：拔掉串口 → 观察 quality=error → 插回 → 下一轮 poll 恢复
```

RTU 的写同样走 `CommandGateway`；读失败会重连并重试，写命令**不重放**。

---

## 4. 字序与地址基准

```powershell
switchboard read energy_meter power_total --raw --config config

# 已知工程值时，让脚本判定 big / little
python scripts/word_order_probe.py --config config `
    --point energy_meter.power_total --expect 3.2
```

- 原始字与手册一致、工程值不对 → 查 `scale` / `offset`。
- 原始字高低字颠倒 → 把档案改成 `word_order: little`，重新只读核对。
- 原始字整体偏移 → 查 `address` 是否按 0-based 协议地址填写（40001 → 0）。

不要用「改到读数看起来对」的方式猜字序；必须用**已知寄存器/已知工程值**核对。

---

## 5. 写入与急停

写入前确认：

- 只读核对全部 PASS；
- 选的是安全点；
- 现场有人可以断电/急停。

```powershell
# 单点写入（CLI 也走 gateway，强制回读）
switchboard set relay_board_1 relay_8 on --config config

# 急停：确定性路径，不调模型、不排队、不要求确认
switchboard stop --config config

# HTTP 急停（服务启动后）
curl -X POST http://127.0.0.1:8080/api/estop
```

急停仍然保留量程与设备存在性校验，只跳过互锁、频率与确认。

---

## 6. 多主站最小方案

若 PLC 也会写同一批寄存器，把设备档案设为：

```yaml
exclusive_write: false
```

预期行为：

- 回读不一致时回执仍是 `verify_mismatch`（本次写入没有得到确认）；
- `CommandReceipt.warning` 非空，审计记录带 `warning`，CLI 显示 `[告警]`；
- 不判定为设备故障，不做仲裁，也不重试写入。

现场记录一次真实现象（PLC 改写、总线干扰或本系统未生效），写进验收表。

---

## 7. 验收记录模板

完整模板见 [`docs/acceptance-record-template.md`](acceptance-record-template.md)，复制后逐项填写。
至少包含：

| 字段 | 内容 |
|---|---|
| 日期 / 记录人 | |
| 设备型号 / 序列号 | |
| 传输层 | TCP `host:port unit_id` 或 RTU `COMx baud/parity/stopbits` |
| 地址表 | 点名 → kind/address/dtype/scale/word_order |
| 只读核对 | `--expect-raw` / `--expect` 结果，原始字 |
| 写入 | 安全点、请求值、回读值、`verified` |
| 审计 | 文件路径、记录条数、抽查 10 条结果 |
| 急停 | 物理按钮 / CLI / HTTP 三条路径结果 |
| 异常 | 超时、异常码、`verify_mismatch`、多主站告警 |
| 结论 | PASS / FAIL，遗留项 |

---

## 8. 故障排查

| 现象 | 优先检查 |
|---|---|
| `TransportTimeout` | 接线、`unit_id`、波特率/校验、`timeout_s`、总线是否有其他主站 |
| `ProtocolError: 异常码 N` | 地址/数据区是否匹配手册；该点是否可读 |
| 读数差几个数量级 | `word_order`；用 `read --raw` 对比手册原始字 |
| 读数整体偏移 | `address` 是否 0-based；`scale` / `offset` |
| `串口客户端不可用（通常是缺 pyserial）` | `pip install -e ".[modbus]"` |
| 串口被占用 | 关闭组态软件/调试助手；确认没有第二个进程打开同一 COM 口 |
| `verify_mismatch` | 设备是否执行；是否多主站；`exclusive_write` 设置是否正确 |
| 审计降级 | 目录权限、磁盘空间；回执 `audit_ok=False` |

---

## 9. 回滚

1. 恢复 mock 配置（或把 `transport` 段改回 `kind: mock`）。
2. 停止 Web 服务，确认 `Runtime.stop()` 关闭 poller 与串口。
3. 保留现场 `hardware_check --json` 报告与审计文件，不要覆盖。
